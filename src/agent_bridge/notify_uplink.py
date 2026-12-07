"""Phone notify events on the existing gateway uplink (contract v1).

Phase 1 sends one kind: ``turn_finished``. The wire frame is the uplink's
usual object, type ``notify.event``, with the event as ``payload``.

The payload is an allowlist. It has no reply text, no prompt text, no
filesystem path and no token. ``path`` is the in-app chat path ``/c/<id>``.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any

FRAME_TYPE = "notify.event"
KIND_TURN_FINISHED = "turn_finished"
HQ_ROOM_PATH = "/hq/room"
HQ_ROOM_CONVERSATION = "hq-room"
HQ_ROOM_TITLE = "HQ room"

_EVENT_KEYS = (
    "id",
    "kind",
    "machine_id",
    "conversation_id",
    "run_id",
    "chat_title",
    "ts",
    "path",
)
_ID_PART = re.compile(r"^[A-Za-z0-9_-]{1,80}$")
_SLUG = re.compile(r"[^a-z0-9]+")


def machine_id_for(config) -> str:
    """Gateway machine id. Explicit config wins, else a slug of the label."""
    explicit = str(getattr(config, "notify_machine_id", "") or "").strip().lower()
    if explicit:
        return explicit
    label = ""
    display = getattr(config, "display_name", None)
    if callable(display):
        label = str(display() or "")
    elif isinstance(display, str):
        label = display
    if not label:
        label = str(getattr(config, "machine_name", "") or "")
    slug = _SLUG.sub("-", label.strip().lower()).strip("-")
    return slug or "unknown"


def chat_title_for_lock_screen(title: str, first_user_text: str) -> str:
    """A renamed label may ride along. The automatic first-message title is the prompt."""
    label = " ".join((title or "").split())[:80]
    if label in ("", "New chat"):
        return ""
    opening = " ".join((first_user_text or "").split())[:80]
    if opening and label == opening:
        return ""
    return label


def turn_finished_event(
    *,
    machine_id: str,
    conversation_id: str,
    run_id: str,
    chat_title: str,
    now: datetime | None = None,
) -> dict[str, str] | None:
    """Build one allowlisted event, or None when an id part is unsafe."""
    machine = (machine_id or "").strip().lower()
    conv = (conversation_id or "").strip()
    run = (run_id or "").strip()
    if not (_ID_PART.fullmatch(machine) and _ID_PART.fullmatch(conv) and _ID_PART.fullmatch(run)):
        return None
    moment = now or datetime.now(timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    stamp = moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    label = " ".join((chat_title or "").split())[:80]
    event = {
        "id": f"{machine}:{run}:{KIND_TURN_FINISHED}",
        "kind": KIND_TURN_FINISHED,
        "machine_id": machine,
        "conversation_id": conv,
        "run_id": run,
        "chat_title": label,
        "ts": stamp,
        "path": f"/c/{conv}",
    }
    return project_event(event)


def hq_room_finished_event(
    *,
    machine_id: str,
    round_id: str,
    now: datetime | None = None,
) -> dict[str, str] | None:
    """One turn_finished for the HQ room. The path is ``/hq/room``, not a chat id.

    The stable id is ``<machine>:<round_id>:turn_finished``. On Server that is
    ``server:<round_id>:turn_finished``.
    """
    machine = (machine_id or "").strip().lower()
    run = (round_id or "").strip()
    if not (_ID_PART.fullmatch(machine) and _ID_PART.fullmatch(run)):
        return None
    moment = now or datetime.now(timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    stamp = moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    event = {
        "id": f"{machine}:{run}:{KIND_TURN_FINISHED}",
        "kind": KIND_TURN_FINISHED,
        "machine_id": machine,
        "conversation_id": HQ_ROOM_CONVERSATION,
        "run_id": run,
        "chat_title": HQ_ROOM_TITLE,
        "ts": stamp,
        "path": HQ_ROOM_PATH,
    }
    return project_event(event)


def project_event(raw: Any) -> dict[str, str] | None:
    """Copy only the allowlisted fields. Anything else, including a reply, is dropped."""
    if not isinstance(raw, dict):
        return None
    if raw.get("kind") != KIND_TURN_FINISHED:
        return None
    event: dict[str, str] = {}
    for key in _EVENT_KEYS:
        value = raw.get(key, "")
        if not isinstance(value, str):
            return None
        event[key] = value
    if event["id"] != f"{event['machine_id']}:{event['run_id']}:{KIND_TURN_FINISHED}":
        return None
    chat_path = f"/c/{event['conversation_id']}"
    hq_path = (
        event["path"] == HQ_ROOM_PATH and event["conversation_id"] == HQ_ROOM_CONVERSATION
    )
    if event["path"] != chat_path and not hq_path:
        return None
    if not (
        _ID_PART.fullmatch(event["machine_id"])
        and _ID_PART.fullmatch(event["conversation_id"])
        and _ID_PART.fullmatch(event["run_id"])
    ):
        return None
    return event


def frame_for(event: dict[str, str]) -> dict[str, Any]:
    """Uplink envelope. Same shape as the other typed frames: a type plus a payload."""
    return {"type": FRAME_TYPE, "payload": event}
