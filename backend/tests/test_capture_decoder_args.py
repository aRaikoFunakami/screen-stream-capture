"""capture のデコーダの ffmpeg 引数が、実際の ffmpeg で H.264 を rawvideo にデコードできるかを確かめる。

ffmpeg 9 で -vsync が削除され、引数の誤りだけでデコーダが起動しなくなった(capture が CAPTURE_TIMEOUT)。
ホストに ffmpeg が無い環境ではスキップする。
"""

from __future__ import annotations

import shutil
import subprocess

import pytest

from app.services.capture_manager import _DECODER_ARGS, _yuv420p_frame_size

pytestmark = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg が無い")


def test_decoder_args_decode_h264_with_installed_ffmpeg() -> None:
    h264 = subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc=size=64x64:rate=5",
         "-frames:v", "3", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-f", "h264", "pipe:1"],
        capture_output=True, check=True, timeout=30,
    ).stdout

    result = subprocess.run(list(_DECODER_ARGS), input=h264, capture_output=True, timeout=30)

    assert result.returncode == 0, result.stderr.decode(errors="replace")[-500:]
    assert len(result.stdout) == 3 * _yuv420p_frame_size(64, 64)
