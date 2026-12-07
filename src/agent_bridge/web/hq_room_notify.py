"""Loopback hook: YomBot tells the bridge that one HQ room round finished.

Only 127.0.0.1 (or ::1) is accepted, and only with the shared secret file.
The bridge then queues one ``notify.event``. It does not ring the phone.
The gateway does that when it accepts the event. A path of ``/hq/room`` is
not a ``/c/<id>`` chat. See the job report if the gateway still rejects it.

This file is mounted from ``web/app.py``. It is not part of ``web/routes.py``.
"""
from __future__ import annotations

import hmac
import os
from datetime import datetime, timezone
from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from agent_bridge.notify_uplink import hq_room_finished_event, machine_id_for

router = APIRouter()

ROUND_ID_LIMIT = 80
DEFAULT_SECRET_FILE = Path.home() / ".yombot" / "hq-room-notify.secret"


def secret_path() -> Path:
    configured = os.environ.get("BRIDGE_HQ_ROOM_NOTIFY_SECRET_FILE", "").strip()
    if not configured:
        configured = os.environ.get("YOMBOT_HQ_ROOM_NOTIFY_SECRET_FILE", "").strip()
    return Path(configured).expanduser() if configured else DEFAULT_SECRET_FILE


def read_secret(path: Path | None = None) -> str:
    target = path or secret_path()
    try:
        info = target.stat()
    except OSError:
        return ""
    if not target.is_file() or info.st_mode & 0o077:
        return ""
    try:
        text = target.read_text(encoding="utf-8").strip()
    except OSError:
        return ""
    if not text or len(text) > 256 or any(char.isspace() for char in text):
        return ""
    return text


def client_is_loopback(request: Request) -> bool:
    """The socket peer, not X-Forwarded-For. A proxied phone is not this hook."""
    if request.headers.get("x-forwarded-for"):
        return False
    client = request.client
    host = client.host if client is not None else ""
    return host in ("127.0.0.1", "::1")


@router.post("/internal/hq/round-finished")
async def round_finished(request: Request):
    if not client_is_loopback(request):
        return JSONResponse({"ok": False, "error": "loopback only"}, status_code=403)
    secret = read_secret()
    supplied = _bearer(request)
    if not secret or not supplied or not hmac.compare_digest(supplied, secret):
        return JSONResponse({"ok": False, "error": "unauthorized"}, status_code=401)
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "invalid json"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"ok": False, "error": "invalid json"}, status_code=400)
    round_id = body.get("round_id")
    if not isinstance(round_id, str) or not _round_ok(round_id):
        return JSONResponse({"ok": False, "error": "invalid round_id"}, status_code=400)
    event = hq_room_finished_event(
        machine_id=machine_id_for(request.app.state.config),
        round_id=round_id,
        now=datetime.now(timezone.utc),
    )
    if event is None:
        return JSONResponse({"ok": False, "error": "invalid event"}, status_code=400)
    uplink = getattr(request.app.state, "uplink", None)
    send = getattr(uplink, "send_notify_event", None)
    if send is None:
        return JSONResponse({"ok": False, "error": "uplink unavailable"}, status_code=503)
    try:
        queued = await send(event)
    except Exception:
        return JSONResponse({"ok": False, "error": "uplink unavailable"}, status_code=503)
    if not queued:
        return JSONResponse({"ok": False, "error": "not queued"}, status_code=503)
    return {"ok": True, "id": event["id"]}


def _bearer(request: Request) -> str:
    header = request.headers.get("authorization", "")
    if not header.lower().startswith("bearer "):
        return ""
    return header[7:].strip()


def _round_ok(value: str) -> bool:
    if not value or len(value) > ROUND_ID_LIMIT:
        return False
    return all(char.isalnum() or char in "-_" for char in value)
