"""配信が止まった・作り直された後に、撮影が古い画像を返さないことのテスト(端末・ffmpeg 不要).

ScrcpyClient は、最初に SPS・PPS・IDR を送った後は何も送らず、接続も閉じない偽物に差し替える。
デコーダ(ffmpeg)は、書き込まれた H.264 をためるだけの偽物にする。
"""

import asyncio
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

    def __init__(self, **_kwargs):
        self.index = _Client.count
        _Client.count += 1

    async def start(self) -> None:
        pass

    async def stream(self):
        yield _nal(7, b"S") + _nal(8, b"P") + _idr(self.index) + _nal(1, b"a") + _nal(1, b"b")
        await asyncio.Event().wait()

    async def stop(self) -> None:
        pass


class _Stdin:
    def __init__(self):
        self.written = bytearray()

    def write(self, data: bytes) -> None:
        self.written.extend(data)

    async def drain(self) -> None:
        pass


class _Proc:
    def __init__(self):
        self.stdin = _Stdin()


@pytest.fixture
async def capture(monkeypatch, tmp_path):
    """配信を購読中の CaptureWorker. 1 本目の映像がデコーダに届き、画像が 1 枚たまった状態にする."""
    _Client.count = 0
    monkeypatch.setattr(session_mod, "ScrcpyClient", _Client)
    manager = StreamManager(server_jar="unused")
    worker = CaptureWorker("dev", stream_manager=manager, output_dir=str(tmp_path))
    worker._proc = _Proc()

    async def encode(frame, *, qscale):
        return b"\xff\xd8" + frame.data

    monkeypatch.setattr(worker, "_encode_jpeg_with_ffmpeg", encode)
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


async def test_capture_returns_current_frame_when_stream_is_not_stalled(capture):
    manager, worker = capture
    manager.get_session("dev")._last_data_at = time.monotonic() - 59

    _result, jpeg = await worker.capture_jpeg(quality=None, save=False, wait_timeout_sec=0.05)

    assert jpeg == b"\xff\xd8old"
    assert _Client.count == 1
