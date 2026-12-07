"""Chat operations shared by the hosted UI and /api/v1.

Attachment limits are read from ``agent_bridge.web.routes`` on each call so
tests that monkeypatch those module globals still apply to both callers.
The SSE heartbeat is ``SSE_HEARTBEAT_S`` (15s, same as the hosted stream).
"""

from __future__ import annotations

import asyncio
import json
import re
import uuid
from pathlib import Path

SSE_HEARTBEAT_S = 15.0
SSE_HEADERS = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}

_BTW_BLOCKED = (
    "error: this session cannot queue BTW messages while a turn"
    " is running"
)


def _routes():
    from agent_bridge.web import routes

    return routes


def safe_filename(name: str) -> str:
    """Basename only, hostile characters flattened, length-capped."""
    base = re.sub(r"[^\w.\- ]", "_", Path(name or "file").name).strip()
    return (base or "file")[-80:]


def attachment_rejection(files) -> str | None:
    """Hosted send's count and type checks. None when the files may be saved."""
    routes = _routes()
    if len(files) > routes.MAX_ATTACH_COUNT:
        return f"error: at most {routes.MAX_ATTACH_COUNT} attachments"
    for item in files:
        ext = Path(item.filename).suffix.lower()
        if ext not in routes.ATTACH_EXTS:
            return f"error: attachment type {ext or '(none)'} not allowed"
    return None


async def save_uploads(dest_dir: Path, files) -> tuple[list[Path], str | None]:
    """Write attachments under ``dest_dir``. On failure, delete what was written.

    The error string matches the hosted send route.
    """
    routes = _routes()
    dest_dir.mkdir(parents=True, exist_ok=True)
    saved: list[Path] = []
    for item in files:
        dest = dest_dir / f"{uuid.uuid4().hex[:8]}_{safe_filename(item.filename)}"
        size = 0
        too_big = False
        with dest.open("wb") as out:
            while chunk := await item.read(1 << 20):
                size += len(chunk)
                if size > routes.MAX_ATTACH_BYTES:
                    too_big = True
                    break
                out.write(chunk)
        if too_big:
            dest.unlink(missing_ok=True)
            for path in saved:
                path.unlink(missing_ok=True)
            return [], (
                f"error: {item.filename} is over "
                f"{routes.MAX_ATTACH_BYTES // (1024 * 1024)} MB"
            )
        saved.append(dest)
    return saved, None


def with_attachment_note(text: str, paths: list[Path]) -> str:
    """Append saved paths to the prompt. The prompt stays one text value."""
    note = "Attached files (local paths on the bridge host):\n" + "\n".join(
        str(path) for path in paths
    )
    return f"{text}\n\n{note}" if text else note


async def btw_block_reason(app, conv_id: str) -> str | None:
    """Why a BTW send must be refused, or None when it may queue.

    Called only when a turn is already running, matching the hosted route.
    """
    service = app.state.service
    if not service.turn_running(conv_id):
        return None
    conv = await app.state.store.get_conversation(conv_id)
    profile = app.state.config.agent(conv.agent_id) if conv else None
    caps = service.capabilities_for(conv_id, profile)
    if not caps.get("can_btw"):
        return _BTW_BLOCKED
    return None


async def iter_turn_sse(service, conv_id: str):
    """SSE bytes for one conversation. Same events the hosted UI consumes.

    ``event: chunk`` data is JSON (a string). ``event: done`` ends the stream.
    A comment line ``: heartbeat`` is sent when the turn is still running and
    no event arrived within ``SSE_HEARTBEAT_S``.
    """
    bus = service.events
    queue = bus.subscribe(conv_id)
    if queue is None:
        yield "event: done\ndata: \n\n"
        return
    try:
        if not service.turn_running(conv_id):
            yield "event: done\ndata: \n\n"
            return
        while True:
            try:
                event = await asyncio.wait_for(queue.get(), timeout=SSE_HEARTBEAT_S)
            except asyncio.TimeoutError:
                if not service.turn_running(conv_id):
                    yield "event: done\ndata: \n\n"
                    return
                yield ": heartbeat\n\n"
                continue
            etype = event.get("type", "")
            data = event.get("data", "")
            if etype == "chunk":
                yield f"event: chunk\ndata: {json.dumps(data)}\n\n"
            elif etype == "done":
                yield "event: done\ndata: \n\n"
                return
    finally:
        bus.unsubscribe(conv_id, queue)
