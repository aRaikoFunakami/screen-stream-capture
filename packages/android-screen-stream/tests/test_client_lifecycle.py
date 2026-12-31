"""ScrcpyClient / StreamSession の起動と後始末のテスト.

adb は偽物のスクリプトに置き換え、adb forward の受け口は手元の TCP サーバーで代わりをする。
ANDROID_SERIAL と SCRCPY_SERVER_JAR があるときだけ、実機・エミュレータでも確かめる。
"""

import asyncio
import os
import re
import subprocess

import pytest

from android_screen_stream import client as client_mod
from android_screen_stream.client import ScrcpyClient
from android_screen_stream import session as session_mod
from android_screen_stream.session import StreamSession

FAKE_ADB = """#!/bin/sh
echo "$*" >> "$ADB_LOG"
case "$*" in
  *app_process*) {server} ;;
esac
"""


@pytest.fixture
def fake_adb(tmp_path, monkeypatch):
    log = tmp_path / "adb.log"
    log.touch()
    monkeypatch.setenv("ADB_LOG", str(log))
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")

    def install(server="exec sleep 30"):
        (tmp_path / "adb").write_text(FAKE_ADB.replace("{server}", server))
        (tmp_path / "adb").chmod(0o755)
        return log

    return install


@pytest.fixture
def jar(tmp_path):
    p = tmp_path / "server.jar"
    p.touch()
    return str(p)


async def _forward(payload: bytes, not_ready: int = 0):
    """adb forward の代わり. 最初の not_ready 回は、端末側の準備前と同じく受け付けてすぐ閉じる."""
    seen = 0

    async def on_connect(_reader, writer):
        nonlocal seen
        seen += 1
        if seen > not_ready:
            writer.write(payload)
            await writer.drain()
        writer.close()

    server = await asyncio.start_server(on_connect, "127.0.0.1", 0)
    return server, server.sockets[0].getsockname()[1]


def _client(jar, port, serial="dev"):
    return ScrcpyClient(serial, jar, local_port=port, connect_host="127.0.0.1")


async def test_waits_until_server_is_ready_and_strips_dummy_byte(fake_adb, jar):
    fake_adb()
    server, port = await _forward(b"\x00" + b"\x00\x00\x00\x01video", not_ready=3)
    async with server, _client(jar, port) as c:
        assert b"".join([x async for x in c.stream()]) == b"\x00\x00\x00\x01video"


async def test_each_client_uses_its_own_socket_and_cleans_only_its_own(fake_adb, jar):
    log = fake_adb()
    server, port = await _forward(b"\x00v")
    async with server:
        for _ in range(2):
            async with _client(jar, port) as c:
                while not re.search(f"app_process .*{c.scid}", log.read_text()):
                    await asyncio.sleep(0.02)
    text = log.read_text()
    scids = re.findall(r"localabstract:scrcpy_([0-9a-f]{8})", text)
    assert len(set(scids)) == 2
    for scid in scids:
        assert re.search(rf"app_process .* scid={scid} ", text)
        assert re.search(rf"pkill -f \[s\]cid={scid}", text)


async def test_start_failure_reports_reason_and_removes_forward(fake_adb, jar):
    log = fake_adb("echo 'ERROR: Address already in use'; exit 1")
    server, port = await _forward(b"", not_ready=99)
    async with server:
        with pytest.raises(ConnectionError, match="Address already in use"):
            await _client(jar, port).start()
    assert log.read_text().splitlines()[-1] == f"-s dev forward --remove tcp:{port}"


async def test_start_times_out_when_server_never_responds(fake_adb, jar, monkeypatch):
    log = fake_adb()
    monkeypatch.setattr(client_mod, "CONNECT_TIMEOUT", 0.5, raising=False)
    server, port = await _forward(b"", not_ready=10**6)
    async with server:
        with pytest.raises(ConnectionError, match="did not respond"):
            await asyncio.wait_for(_client(jar, port).start(), timeout=5)
    assert log.read_text().splitlines()[-1] == f"-s dev forward --remove tcp:{port}"


async def test_cancelled_start_cleans_up(fake_adb, jar):
    log = fake_adb()
    server, port = await _forward(b"", not_ready=10**6)
    async with server:
        task = asyncio.create_task(_client(jar, port).start())
        while "app_process" not in log.read_text():
            await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert log.read_text().splitlines()[-1] == f"-s dev forward --remove tcp:{port}"


async def test_session_stop_cleans_client_after_stream_ended(jar):
    class EndedClient:
        stopped = 0

        async def stream(self):
            return
            yield

        async def stop(self):
            self.stopped += 1

    session = StreamSession("dev", jar)
    session._client = c = EndedClient()
    session._running = True
    session._broadcast_task = asyncio.create_task(session._run_broadcast())
    await session._broadcast_task  # 端末側が先に閉じた
    assert not session.is_running
    await session.stop()
    await session.stop()
    assert c.stopped == 1


async def test_session_stop_during_start_does_not_break_starting_client(jar, monkeypatch):
    gate = asyncio.Event()

    class SlowClient:
        stopped = 0

        def __init__(self, **_):
            clients.append(self)

        async def start(self):
            await gate.wait()

        async def stream(self):
            await asyncio.sleep(30)
            yield b""

        async def stop(self):
            self.stopped += 1

    clients: list[SlowClient] = []
    monkeypatch.setattr(session_mod, "ScrcpyClient", SlowClient)
    session = StreamSession("dev", jar)
    starting = asyncio.create_task(session.start())
    await asyncio.sleep(0)
    await session.stop()  # 起動中に別の視聴者が get_or_create を呼んだとき
    gate.set()
    await starting
    assert clients[0].stopped == 0
    await session.stop()
    assert clients[0].stopped == 1


SERIAL = os.environ.get("ANDROID_SERIAL")
JAR = os.environ.get("SCRCPY_SERVER_JAR")


def _adb(*a):
    return subprocess.run(["adb", "-s", SERIAL, *a], capture_output=True, text=True, timeout=20).stdout


@pytest.mark.skipif(not (SERIAL and JAR), reason="ANDROID_SERIAL / SCRCPY_SERVER_JAR not set")
async def test_streams_with_leftover_server_and_leaves_nothing_on_device():
    _adb("push", JAR, "/data/local/tmp/scrcpy-server-leftover.jar")
    leftover = await asyncio.create_subprocess_exec(  # 以前の版が残した、固定名で待ち続けるサーバー
        "adb", "-s", SERIAL, "shell", "CLASSPATH=/data/local/tmp/scrcpy-server-leftover.jar",
        "app_process", "/", "com.genymobile.scrcpy.Server", ScrcpyClient.SERVER_VERSION,
        "tunnel_forward=true", "audio=false", "control=false", "cleanup=false", "raw_stream=true", "max_size=641",
    )
    try:
        for _ in range(50):
            if re.search(r"@scrcpy$", _adb("shell", "cat", "/proc/net/unix"), re.M):
                break
            await asyncio.sleep(0.2)
        else:
            pytest.fail("leftover server did not start")
        c = ScrcpyClient(SERIAL, JAR)
        async with c:
            async for chunk in c.stream():
                assert chunk.startswith(b"\x00\x00\x00\x01")
                break
        await asyncio.sleep(1)
        assert f"scid={c.scid}" not in _adb("shell", "ps", "-A", "-o", "ARGS")
        assert c.scid not in _adb("forward", "--list")
    finally:
        _adb("shell", "pkill", "-f", "[m]ax_size=641")
        await asyncio.wait_for(leftover.wait(), 10)
        _adb("shell", "rm", "/data/local/tmp/scrcpy-server-leftover.jar")
