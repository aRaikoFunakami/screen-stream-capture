"""映像が途切れた配信の入れ替え(StreamSession.restart)のテスト(端末不要).

ScrcpyClient を、最初に SPS・PPS・IDR を送った後は何も送らず、接続も閉じない偽物に差し替える。
IDR の中身に何本目のクライアントかを入れ、入れ替え後の映像かどうかを見分ける。
"""

import asyncio
import time

import pytest

from android_screen_stream import session as session_mod
from android_screen_stream.session import StreamManager, StreamSession


def _nal(nal_type: int, payload: bytes) -> bytes:
    return b"\x00\x00\x00\x01" + bytes([(3 << 5) | nal_type]) + payload


def _idr_of(nal: bytes) -> int | None:
    """IDR なら、それを送ったクライアントの番号を返す."""
    return nal[5] if nal[4] & 0x1F == 5 else None


class _Scrcpy:
    """偽の ScrcpyClient. 同時に動いている数の最大も数える."""

    def __init__(self):
        self.clients: list["_Scrcpy.Client"] = []
        self.max_running = 0
        self.fail_from: int | None = None  # この番号以降のクライアントは起動に失敗する
        self.gate: asyncio.Event | None = None  # あれば、2 本目以降の起動はこれを待つ
        self.stop_gate: asyncio.Event | None = None  # あれば、停止(端末側の後始末)はこれを待つ

    @property
    def running(self) -> int:
        return sum(1 for c in self.clients if c.started and not c.stopped)

    class Client:
        def __init__(self, owner: "_Scrcpy"):
            self.owner = owner
            self.index = len(owner.clients)
            self.started = False
            self.stopped = False
            owner.clients.append(self)

        async def start(self) -> None:
            if self.owner.fail_from is not None and self.index >= self.owner.fail_from:
                raise ConnectionError("scrcpy-server did not respond")
            if self.owner.gate is not None and self.index > 0:
                await self.owner.gate.wait()
            self.started = True
            self.owner.max_running = max(self.owner.max_running, self.owner.running)

        async def stream(self):
            # 最後の NAL は次の区切りが来るまで確定しないので、P を 1 つ余分に送る
            yield (
                _nal(7, b"S")
                + _nal(8, b"P")
                + _nal(5, bytes([self.index]))
                + _nal(1, b"a")
                + _nal(1, b"b")
            )
            await asyncio.Event().wait()  # 映像は止まるが、接続は閉じない

        async def stop(self) -> None:
            if self.owner.stop_gate is not None:
                await self.owner.stop_gate.wait()
            self.stopped = True

    def __call__(self, **_kwargs) -> "_Scrcpy.Client":
        return _Scrcpy.Client(self)


@pytest.fixture
def scrcpy(monkeypatch) -> _Scrcpy:
    fake = _Scrcpy()
    monkeypatch.setattr(session_mod, "ScrcpyClient", fake)
    return fake


def _stall(session: StreamSession, seconds: float) -> None:
    """最後に映像を受けてから seconds 秒たったことにする."""
    session._last_data_at = time.monotonic() - seconds


async def _next_idr(gen, tries: int = 10) -> int:
    for _ in range(tries):
        idr = _idr_of(await asyncio.wait_for(anext(gen), timeout=1))
        if idr is not None:
            return idr
    raise AssertionError("IDR did not arrive")


async def test_stalled_stream_is_replaced_when_a_new_subscriber_joins(scrcpy):
    """再現手順 1: 止まった配信に後からつなぐと、先の購読者にも後の購読者にも新しい映像が届く."""
    manager = StreamManager(server_jar="unused")
    session = await manager.get_or_create("dev")
    first = session.subscribe()
    assert await _next_idr(first) == 0
    _stall(session, 61)

    assert await manager.get_or_create("dev") is session
    late = session.subscribe()
    assert await _next_idr(late) == 1  # ためてあった古い GOP ではない
    assert await _next_idr(first) == 1  # 先にいた購読者は切断されていない
    assert scrcpy.clients[0].stopped
    assert scrcpy.running == 1

    await first.aclose()
    await late.aclose()
    await manager.stop_all()
    assert scrcpy.running == 0


async def test_stream_stalled_for_less_than_the_limit_is_not_replaced(scrcpy):
    manager = StreamManager(server_jar="unused")
    session = await manager.get_or_create("dev")
    first = session.subscribe()
    assert await _next_idr(first) == 0
    _stall(session, 59)

    late = session.subscribe()
    assert await _next_idr(late) == 0  # late join の GOP
    assert len(scrcpy.clients) == 1

    await first.aclose()
    await late.aclose()
    await manager.stop_all()


async def test_only_one_scrcpy_runs_when_two_subscribers_join_an_idle_session(scrcpy):
    """再現手順 2: 購読者 0 人からの再起動の途中に、もう 1 人がつないでも 2 本にならない."""
    manager = StreamManager(server_jar="unused")
    session = await manager.get_or_create("dev")
    first = session.subscribe()
    assert await _next_idr(first) == 0
    await first.aclose()  # 購読者 0 人。配信は動いたまま

    scrcpy.gate = asyncio.Event()
    a = session.subscribe()
    a_first = asyncio.create_task(_next_idr(a))
    while len(scrcpy.clients) < 2:  # 再起動が始まり、新しいクライアントの起動待ちに入る
        await asyncio.sleep(0.01)
    b_session = asyncio.create_task(manager.get_or_create("dev"))
    await asyncio.sleep(0.05)
    scrcpy.gate.set()

    assert await asyncio.wait_for(b_session, timeout=1) is session
    assert await a_first == 1
    assert len(scrcpy.clients) == 2
    assert scrcpy.max_running == 1

    await a.aclose()
    await manager.stop_all()
    assert scrcpy.running == 0


async def test_restart_keeps_subscribers_and_drops_the_old_gop(scrcpy):
    session = StreamSession("dev", "unused")
    await session.start()
    first = session.subscribe()
    assert await _next_idr(first) == 0

    await session.restart()

    assert session.subscriber_count == 1
    assert await _next_idr(first) == 1
    late = session.subscribe()
    assert await _next_idr(late) == 1  # 入れ替え前の GOP は残っていない
    assert scrcpy.running == 1

    await first.aclose()
    await late.aclose()
    await session.stop()


async def test_failed_restart_ends_subscribers_and_leaves_no_scrcpy(scrcpy):
    session = StreamSession("dev", "unused")
    await session.start()
    first = session.subscribe()
    assert await _next_idr(first) == 0

    scrcpy.fail_from = 1
    with pytest.raises(ConnectionError, match="did not respond"):
        await session.restart()

    async def drain() -> list[int | None]:
        return [_idr_of(x) async for x in first]

    # 終了が届く。その前に届くのは、ためてあった古い映像の残りだけ
    assert 1 not in await asyncio.wait_for(drain(), timeout=1)
    assert not session.is_running
    assert session.subscriber_count == 0
    assert scrcpy.clients[0].stopped
    assert scrcpy.running == 0


async def test_cancelling_the_caller_of_restart_does_not_end_other_subscribers(scrcpy):
    session = StreamSession("dev", "unused")
    await session.start()
    first = session.subscribe()
    assert await _next_idr(first) == 0
    _stall(session, 61)

    scrcpy.gate = asyncio.Event()
    late = session.subscribe()
    joining = asyncio.create_task(_next_idr(late))  # 後からつないだ人が入れ替えを始める
    while len(scrcpy.clients) < 2:
        await asyncio.sleep(0.01)
    joining.cancel()  # 入れ替えの途中で切断した
    await asyncio.gather(joining, return_exceptions=True)
    scrcpy.gate.set()

    assert await _next_idr(first) == 1
    assert session.is_running
    assert scrcpy.running == 1
    await first.aclose()
    await session.stop()


async def test_subscriber_joining_while_old_client_is_stopping_gets_no_old_video(scrcpy):
    session = StreamSession("dev", "unused")
    await session.start()
    first = session.subscribe()
    assert await _next_idr(first) == 0

    scrcpy.stop_gate = asyncio.Event()
    generation = session.generation
    restarting = asyncio.create_task(session.restart())
    await asyncio.sleep(0.05)  # 古いクライアントの後始末を待っている
    assert session.generation != generation  # 購読者は、もう入れ替わったと分かる
    late = session.subscribe()
    late_idr = asyncio.create_task(_next_idr(late))
    await asyncio.sleep(0.05)
    scrcpy.stop_gate.set()
    await restarting

    assert await late_idr == 1
    await first.aclose()
    await late.aclose()
    await session.stop()


async def test_cancelled_first_subscriber_still_leaves_a_stop_scheduled(scrcpy):
    """購読者 0 人からの再起動の途中で取り消されても、誰もいない配信が動き続けない."""
    session = StreamSession("dev", "unused")
    await session.start()
    first = session.subscribe()
    assert await _next_idr(first) == 0
    await first.aclose()

    scrcpy.gate = asyncio.Event()
    joining = asyncio.create_task(_next_idr(session.subscribe()))
    while len(scrcpy.clients) < 2:
        await asyncio.sleep(0.01)
    joining.cancel()
    await asyncio.gather(joining, return_exceptions=True)
    scrcpy.gate.set()

    assert session._delayed_stop_task is not None
    await asyncio.wait_for(session._delayed_stop_task, timeout=8)  # 5 秒後に止まる
    assert not session.is_running
    assert scrcpy.running == 0


async def test_restart_does_not_revive_a_stopped_session(scrcpy):
    """入れ替えの順番を待つ間に stop() されたセッションは、起動し直さない."""
    session = StreamSession("dev", "unused")
    await session.start()
    scrcpy.gate = asyncio.Event()
    restarting = asyncio.create_task(session.restart())
    while len(scrcpy.clients) < 2:
        await asyncio.sleep(0.01)
    stopping = asyncio.create_task(session.stop())
    late_restart = asyncio.create_task(session.restart())
    await asyncio.sleep(0.05)
    scrcpy.gate.set()

    await restarting
    await stopping
    with pytest.raises(RuntimeError, match="stopped"):
        await late_restart
    assert len(scrcpy.clients) == 2
    assert scrcpy.running == 0


async def test_concurrent_restarts_run_one_after_another(scrcpy):
    session = StreamSession("dev", "unused")
    await session.start()

    await asyncio.gather(session.restart(), session.restart())

    assert len(scrcpy.clients) == 3
    assert scrcpy.max_running == 1
    assert scrcpy.running == 1
    await session.stop()
    assert scrcpy.running == 0


async def test_session_counts_as_running_while_restarting(scrcpy):
    session = StreamSession("dev", "unused")
    await session.start()
    scrcpy.gate = asyncio.Event()

    restarting = asyncio.create_task(session.restart())
    while len(scrcpy.clients) < 2:
        await asyncio.sleep(0.01)
    assert session.is_running  # get_or_create が別のセッションを作らない
    scrcpy.gate.set()
    await restarting
    await session.stop()


async def test_wait_for_data_returns_after_new_video_arrives(scrcpy):
    session = StreamSession("dev", "unused")
    await session.start()
    await session.restart()
    await asyncio.wait_for(session.wait_for_data(), timeout=1)
    await session.stop()
