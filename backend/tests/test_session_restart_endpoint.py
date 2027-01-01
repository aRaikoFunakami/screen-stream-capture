"""POST /api/sessions/{serial}/restart の 200・404・502 のテスト(端末不要)."""

import asyncio

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.endpoints import sessions

URL = "/api/sessions/emulator-5554/restart"


class _Session:
    is_running = True

    def __init__(self, *, error: Exception | None = None, video: bool = True):
        self.error = error
        self.video = video
        self.restarted = 0

    async def restart(self) -> None:
        self.restarted += 1
        if self.error:
            raise self.error

    async def wait_for_data(self) -> None:
        if not self.video:
            await asyncio.Event().wait()


class _Manager:
    def __init__(self, session):
        self.session = session

    def get_session(self, serial):
        return self.session if serial == "emulator-5554" else None


def _client(session) -> TestClient:
    app = FastAPI()
    app.state.stream_manager = _Manager(session)
    app.include_router(sessions.router, prefix="/api")
    return TestClient(app)


def test_returns_200_after_new_video_arrives():
    session = _Session()
    res = _client(session).post(URL)
    assert res.status_code == 200
    assert res.json() == {"serial": "emulator-5554", "status": "restarted"}
    assert session.restarted == 1


def test_returns_404_when_device_has_no_stream():
    res = _client(_Session()).post("/api/sessions/other/restart")
    assert res.status_code == 404


def test_returns_404_when_stream_has_ended():
    session = _Session()
    session.is_running = False
    res = _client(session).post(URL)
    assert res.status_code == 404
    assert session.restarted == 0


def test_returns_502_with_reason_when_scrcpy_cannot_start():
    res = _client(_Session(error=ConnectionError("scrcpy-server did not respond within 8.0s"))).post(URL)
    assert res.status_code == 502
    assert "did not respond" in res.json()["detail"]


def test_returns_502_when_no_video_arrives_in_time(monkeypatch):
    monkeypatch.setattr(sessions, "RESTART_VIDEO_TIMEOUT_SEC", 0.05)
    res = _client(_Session(video=False)).post(URL)
    assert res.status_code == 502
    assert "No video" in res.json()["detail"]
