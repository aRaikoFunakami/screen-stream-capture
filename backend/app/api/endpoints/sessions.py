"""Stream session endpoints.

- GET /api/sessions: 配信セッションの一覧
- POST /api/sessions/{serial}/restart: 購読者を切断せずに、配信の scrcpy-server だけを入れ替える
"""

from __future__ import annotations

import asyncio
import logging

from fastapi import APIRouter, HTTPException, Request

from app.api.schemas.session import SessionInfo, SessionRestartResponse, SessionsResponse

logger = logging.getLogger(__name__)

router = APIRouter()

# 入れ替えた後、新しい映像を待つ上限
RESTART_VIDEO_TIMEOUT_SEC = 10.0


@router.get("/sessions", response_model=SessionsResponse, summary="List active stream sessions")
async def list_sessions(request: Request) -> SessionsResponse:
    stream_manager = getattr(request.app.state, "stream_manager", None)
    if not stream_manager:
        return SessionsResponse(sessions=[])

    worker_registry = getattr(request.app.state, "worker_registry", None)
    capture_manager = getattr(request.app.state, "capture_manager", None)

    capture_running_by_serial: dict[str, bool] = {}
    if capture_manager is not None:
        capture_running_by_serial = await capture_manager.snapshot_running()

    states = []
    if worker_registry:
        states = await worker_registry.snapshot()

    states_by_serial = {s.serial: s for s in states}

    # include sessions that are running even if registry has no entry yet
    serials = set(stream_manager.active_sessions) | set(states_by_serial.keys())

    sessions: list[SessionInfo] = []
    for serial in sorted(serials):
        st = states_by_serial.get(serial)

        session = stream_manager.get_session(serial)
        stream_running = bool(session and session.is_running)
        stream_subscribers = int(session.subscriber_count) if session else 0

        capture_running = bool(capture_running_by_serial.get(serial, False))

        sessions.append(
            SessionInfo(
                serial=serial,
                stream_running=stream_running,
                stream_subscribers=stream_subscribers,
                stream_clients=int(st.stream_clients) if st else 0,
                capture_clients=int(st.capture_clients) if st else 0,
                capture_running=capture_running,
            )
        )

    return SessionsResponse(sessions=sessions)


@router.post(
    "/sessions/{serial}/restart",
    response_model=SessionRestartResponse,
    summary="Restart scrcpy-server of a stream session without disconnecting subscribers",
    responses={
        404: {"description": "No stream session for the device"},
        502: {"description": "scrcpy-server could not start, or no video arrived in time"},
    },
)
async def restart_session(request: Request, serial: str) -> SessionRestartResponse:
    """映像が止まった配信を、手動でつなぎ直す。

    /api/ws/stream/{serial} の購読者は切断されず、入れ替え後の映像をそのまま受け取る。
    映像が止まってからの時間によらず入れ替える。認証は /api/ws/stream/{serial} と同じ(無し)。
    """

    stream_manager = getattr(request.app.state, "stream_manager", None)
    session = stream_manager.get_session(serial) if stream_manager else None
    if session is None or not session.is_running:
        raise HTTPException(status_code=404, detail=f"No stream session for {serial}")

    try:
        await session.restart()
    except Exception as e:
        logger.error(f"Failed to restart stream session for {serial}: {e}")
        raise HTTPException(status_code=502, detail=f"Failed to restart scrcpy-server: {e}")

    try:
        await asyncio.wait_for(session.wait_for_data(), timeout=RESTART_VIDEO_TIMEOUT_SEC)
    except asyncio.TimeoutError:
        raise HTTPException(
            status_code=502,
            detail=f"No video arrived within {RESTART_VIDEO_TIMEOUT_SEC:g}s after restart",
        )

    return SessionRestartResponse(serial=serial, status="restarted")
