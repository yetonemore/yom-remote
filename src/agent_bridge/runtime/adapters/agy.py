"""AGY stream-json → normalized events.

Production JSON envelope is one final object (OPAQUE-BUT-LIVE).
``--output-format stream-json`` emits ``init``, ``step_update`` tool
ACTIVE/DONE, ``text_delta``, ``result``.
"""

from __future__ import annotations

from typing import Any

from agent_bridge.runtime.sanitize import sanitize_line
from agent_bridge.runtime.types import EventKind


def ingest_agy_event(event: dict[str, Any]) -> list[dict[str, Any]]:
    if not isinstance(event, dict):
        return [{"kind": EventKind.MALFORMED, "summary": "non-object AGY event",
                 "payload": {}, "ephemeral": True}]

    name = str(event.get("event") or event.get("type") or "")
    if name == "init":
        init = event.get("init") if isinstance(event.get("init"), dict) else {}
        return [{
            "kind": EventKind.PROCESS_ALIVE,
            "summary": "agy init",
            "payload": {
                "session_id": event.get("conversation_id") or "",
                "permission_mode": init.get("permission_mode") or "",
            },
            "ephemeral": False,
        }]

    if name == "step_update":
        step = event.get("step_update") if isinstance(event.get("step_update"), dict) else event
        stype = str(step.get("step_type") or "")
        state = str(step.get("state") or "").upper()
        if stype == "tool":
            tool = sanitize_line(str(step.get("tool_name") or "tool"), max_len=80)
            info = step.get("tool_info") if isinstance(step.get("tool_info"), dict) else {}
            params = info.get("parameters") if isinstance(info.get("parameters"), dict) else {}
            target = ""
            for key in ("command", "path", "file_path", "query"):
                val = params.get(key)
                if isinstance(val, str) and val.strip():
                    target = sanitize_line(val, max_len=80)
                    break
            # Intermediate states are updates — only DONE-ish states close the
            # tool (CLD audit dim 4: state != ACTIVE is not always finished).
            if state in ("FAILED", "ERROR"):
                kind = EventKind.TOOL_FAILED
            elif state in ("DONE", "COMPLETED", "SUCCESS", "FINISHED"):
                kind = EventKind.TOOL_FINISHED
            elif state == "ACTIVE":
                kind = EventKind.TOOL_STARTED
            else:
                kind = EventKind.TOOL_UPDATED
            return [{
                "kind": kind,
                "summary": f"{tool} {state.lower() or 'update'}",
                "payload": {
                    "tool": tool,
                    "target": target,
                    "state": state[:40],
                    "step_index": step.get("step_index"),
                },
                "ephemeral": False,
            }]
        if stype == "agent_response":
            return [{
                "kind": EventKind.THINKING if state == "ACTIVE" else EventKind.ASSISTANT_ACTIVITY,
                "summary": "agent response",
                "payload": {},
                "ephemeral": True,
            }]
        return [{
            "kind": EventKind.ASSISTANT_ACTIVITY,
            "summary": stype or "step",
            "payload": {"state": state},
            "ephemeral": True,
        }]

    if name in ("text_delta", "delta"):
        return [{
            "kind": EventKind.ASSISTANT_ACTIVITY,
            "summary": "text",
            "payload": {},
            "ephemeral": True,
        }]

    if name == "result":
        nest = event.get("result") if isinstance(event.get("result"), dict) else {}
        status = str(
            event.get("status")
            or nest.get("status")
            or ""
        ).upper()
        failed = status not in ("", "SUCCESS", "OK")
        reply = nest.get("response") or event.get("response") or ""
        payload: dict[str, Any] = {
            "session_id": event.get("conversation_id")
            or nest.get("conversation_id")
            or "",
            "reply": str(reply) if reply else "",
        }
        from agent_bridge.telemetry import from_agy_envelope

        telem = from_agy_envelope(event)
        if telem is not None:
            payload["telemetry"] = telem
        return [{
            "kind": EventKind.FAILED if failed else EventKind.COMPLETED,
            "summary": f"agy {status or 'result'}",
            "payload": payload,
            "ephemeral": False,
        }]

    return []
