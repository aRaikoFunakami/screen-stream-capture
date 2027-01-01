"""配信が止まった・作り直された後に、撮影が古い画像を返さないことのテスト(端末・ffmpeg 不要).

ScrcpyClient は、最初に SPS・PPS・IDR を送った後は何も送らず、接続も閉じない偽物に差し替える。
デコーダ(ffmpeg)は、書き込まれた H.264 をためるだけの偽物にする。
最後の 1 件だけは、実際の ffmpeg で、入れ替え前の画像がデコーダから出てこないことを確かめる。
"""

import asyncio
import shutil
import subprocess
import time
from datetime import datetime, timezone

import pytest

from android_screen_stream import StreamManager
from android_screen_stream import session as session_mod
from app.services.capture_manager import CaptureWorker, FrameBuffer

pytestmark = pytest.mark.anyio


def _nal(nal_type: int, payload: bytes) -> bytes:
    return b"\x00\x00\x00\x01" + bytes([(3 << 5) | nal_type]) + payload


def _idr(index: int) -> bytes:
    return _nal(5, bytes([index]))


class _Client:
    count = 0
    stop_gate: asyncio.Event | None = None  # あれば、停止(端末側の後始末)はこれを待つ

    def __init__(self, **_kwargs):
        self.index = _Client.count
        _Client.count += 1

    async def start(self) -> None:
        pass

    async def stream(self):
        yield _nal(7, b"S") + _nal(8, b"P") + _idr(self.index) + _nal(1, b"a") + _nal(1, b"b")
        await asyncio.Event().wait()

    async def stop(self) -> None:
        if _Client.stop_gate is not None:
            await _Client.stop_gate.wait()


class _Stdin:
    def __init__(self):
        self.written = bytearray()

    def write(self, data: bytes) -> None:
        self.written.extend(data)

    async def drain(self) -> None:
        pass

    def close(self) -> None:
        pass


class _Proc:
    def __init__(self):
        self.stdin = _Stdin()

    def terminate(self) -> None:
        pass

    async def wait(self) -> int:
        return 0


@pytest.fixture
async def capture(monkeypatch, tmp_path):
    """配信を購読中の CaptureWorker. 1 本目の映像がデコーダに届き、画像が 1 枚たまった状態にする."""
    _Client.count = 0
    monkeypatch.setattr(_Client, "stop_gate", None)
    monkeypatch.setattr(session_mod, "ScrcpyClient", _Client)
    manager = StreamManager(server_jar="unused")
    worker = CaptureWorker("dev", stream_manager=manager, output_dir=str(tmp_path))
    worker._proc = _Proc()
    worker.procs = [worker._proc]

    async def encode(frame, *, qscale):
        return b"\xff\xd8" + frame.data

    async def start_decoder_process_only():
        worker._proc = _Proc()
        worker.procs.append(worker._proc)

    monkeypatch.setattr(worker, "_encode_jpeg_with_ffmpeg", encode)
    monkeypatch.setattr(worker, "_start_decoder_process_only", start_decoder_process_only)
    feed = asyncio.create_task(worker._feed_h264_loop())
    await _fed(worker, 0)
    async with worker._cond:
        worker._latest_frame = FrameBuffer(
            width=10,
            height=10,
            pix_fmt="yuv420p",
            captured_at=datetime.now(timezone.utc).isoformat(),
            data=b"old",
        )
        worker._seq = 1
    yield manager, worker
    feed.cancel()
    await asyncio.gather(feed, return_exceptions=True)
    await manager.stop_all()


async def _fed(worker: CaptureWorker, index: int) -> None:
    """index 本目のクライアントの映像がデコーダに届くまで待つ."""
    for _ in range(200):
        if _idr(index) in worker._proc.stdin.written:
            return
        await asyncio.sleep(0.01)
    raise AssertionError(f"video from client {index} did not reach the decoder")


@pytest.mark.parametrize("wait_for_new_frame", [False, True])
async def test_capture_does_not_return_old_frame_after_stream_is_recreated(capture, wait_for_new_frame):
    """再現手順 3: 購読している間に stop_session() されても、つなぎ直し、古い画像は返さない."""
    manager, worker = capture

    await manager.stop_session("dev")

    await _fed(worker, 1)  # 作り直された配信を購読し直している
    assert _idr(1) not in worker.procs[0].stdin.written  # 古い画像が残るデコーダには渡していない
    with pytest.raises(TimeoutError):  # 偽のデコーダは画像を出さないので、新しい画像は届かない
        await worker.capture_jpeg(
            quality=None, save=False, wait_for_new_frame=wait_for_new_frame, wait_timeout_sec=0.05
        )


async def test_capture_restarts_stalled_stream_and_drops_old_frame(capture):
    manager, worker = capture
    session = manager.get_session("dev")
    session._last_data_at = time.monotonic() - 61

    with pytest.raises(TimeoutError):
        await worker.capture_jpeg(quality=None, save=False, wait_timeout_sec=0.05)

    assert _Client.count == 2
    assert manager.get_session("dev") is session
    await _fed(worker, 1)  # 購読は切れずに、入れ替え後の映像を受けている
    assert _idr(1) not in worker.procs[0].stdin.written


async def test_capture_drops_old_frame_when_someone_else_restarted_the_stream(capture):
    manager, worker = capture

    await manager.get_session("dev").restart()  # ほかの購読者の接続や、手動のつなぎ直し

    with pytest.raises(TimeoutError):
        await worker.capture_jpeg(quality=None, save=False, wait_timeout_sec=0.05)


async def test_capture_returns_current_frame_when_stream_is_not_stalled(capture):
    manager, worker = capture
    manager.get_session("dev")._last_data_at = time.monotonic() - 59

    _result, jpeg = await worker.capture_jpeg(quality=None, save=False, wait_timeout_sec=0.05)

    assert jpeg == b"\xff\xd8old"
    assert _Client.count == 1


async def test_capture_does_not_return_old_frame_while_a_restart_is_in_progress(capture):
    manager, worker = capture
    _Client.stop_gate = asyncio.Event()
    restarting = asyncio.create_task(manager.get_session("dev").restart())
    await asyncio.sleep(0.05)  # 古いクライアントの後始末を待っている

    try:
        with pytest.raises(TimeoutError):
            await worker.capture_jpeg(quality=None, save=False, wait_timeout_sec=0.05)
    finally:
        _Client.stop_gate.set()
        await restarting


def _solid_h264(color: str) -> bytes:
    return subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", f"color=c={color}:s=64x64:r=30",
         "-frames:v", "30", "-c:v", "libx264", "-bf", "0", "-pix_fmt", "yuv420p", "-f", "h264", "pipe:1"],
        capture_output=True, check=True, timeout=30,
    ).stdout


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg が無い")
async def test_first_frame_after_restart_is_not_one_left_in_the_decoder(monkeypatch, tmp_path):
    """ffmpeg は最後の数フレームを中に持つ。入れ替えた後に、それが新しい画像として出てこない."""
    videos = [_solid_h264("black"), _solid_h264("white")]

    class Client(_Client):
        async def stream(self):
            yield videos[self.index]
            await asyncio.Event().wait()

    _Client.count = 0
    monkeypatch.setattr(session_mod, "ScrcpyClient", Client)
    manager = StreamManager(server_jar="unused")
    worker = CaptureWorker("dev", stream_manager=manager, output_dir=str(tmp_path))
    await worker.acquire()
    try:
        before = await worker._get_latest_frame(timeout_sec=5, wait_for_new_frame=False)
        assert before.data[0] < 50  # 黒

        await manager.get_session("dev").restart()
        await worker._restart_stream_if_stalled()
        after = await worker._get_latest_frame(timeout_sec=5, wait_for_new_frame=False)

        assert after.data[0] > 200  # 白。デコーダに残っていた黒ではない
    finally:
        await worker.release()
        await manager.stop_all()
