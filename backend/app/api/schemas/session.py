"""API schemas for stream sessions."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel


class SessionInfo(BaseModel):
    serial: str
    stream_running: bool
    stream_subscribers: int
    stream_clients: int
    capture_clients: int
    capture_running: bool


class SessionsResponse(BaseModel):
    sessions: list[SessionInfo]


class SessionRestartResponse(BaseModel):
    serial: str
    status: Literal["restarted"]
