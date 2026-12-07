"""Grok / Goose ACP → normalized events.

Phase-0 wire (Grok 1.0.4): ``tool_call``, ``tool_call_update``,
``tool_call_delta_chunk``, ``pending_interaction``, ``interaction_resolved``.
Never ``agent_tool_call``.

Goose default ``auto`` path is PARTIAL STRUCTURED: chunks + usage + run id.
Do not invent tool activity that was not observed.

Track B C1 — truthful interactivity: ``--always-approve`` suppresses
``session/request_permission`` but still emits ``pending_interaction`` /
``interaction_resolved``, and the Bridge auto-answers any real request it
does receive (AB-D7). Neither may ever place the run into a wait state or
advertise an approval control the operator cannot exercise: they are
AUTO_INTERACTION annotations. ``waiting_permission`` is reserved for a real
unresolved interaction the active Bridge/session can service — which no
current surface offers (capability ``can_answer_permission`` default false).
"""

from __future__ import annotations

from typing import Any

from agent_bridge.runtime.loop_detector import action_signature
from agent_bridge.runtime.sanitize import sanitize_line
from agent_bridge.runtime.types import EventKind

# Real Grok names. The historical listener for agent_tool_call is a live bug.
_TOOL_START = frozenset({"tool_call"})
# Accept the misspelled historical name only as a synonym if a fixture/CLI
# ever emits it — still prefer tool_call. We do NOT treat it as the only name.
_TOOL_START_ALIASES = frozenset({"tool_call", "agent_tool_call"})
_TOOL_UPDATE = frozenset({"tool_call_update"})
_TOOL_DELTA = frozenset({"tool_call_delta_chunk"})


def ingest_acp_message(
    msg: dict[str, Any], *, operator_answers: bool = False
) -> list[dict[str, Any]]:
    """Return zero or more normalized event dicts ``{kind, summary, payload, ephemeral}``.

    ``operator_answers`` is True only when the active Bridge/session can
    actually hand the interaction to the operator and accept a decision.
    The current Bridge auto-answers every request (AB-D7), so callers pass
    False and real requests render as auto-resolution annotations, never as
    ``waiting_permission``.
    """
    if not isinstance(msg, dict):
        return [{"kind": EventKind.MALFORMED, "summary": "non-object ACP message",
                 "payload": {}, "ephemeral": True}]

    method = msg.get("method") or ""
    params = msg.get("params") if isinstance(msg.get("params"), dict) else {}

    if method == "session/request_permission":
        tool = params.get("toolCall") or {}
        title = ""
        if isinstance(tool, dict):
            title = str(tool.get("title") or tool.get("toolCallId") or "")
        title = sanitize_line(title, max_len=80)
        if operator_answers:
            return [{
                "kind": EventKind.PERMISSION_REQUIRED,
                "summary": f"permission: {title}" if title else "permission request",
                "payload": {"tool": title, "source": "session/request_permission"},
                "ephemeral": False,
            }]
        # Bridge auto-policy resolves it — annotate, do not wait (C1).
        return [{
            "kind": EventKind.AUTO_INTERACTION,
            "summary": (
                f"permission auto-approved: {title}" if title
                else "permission auto-approved"
            ),
            "payload": {
                "tool": title,
                "wait_kind": "permission",
                "source": "session/request_permission",
                "auto": True,
            },
            "ephemeral": False,
        }]

    if method == "session/update":
        update = params.get("update") if isinstance(params.get("update"), dict) else {}
        return _ingest_update(update)

    if method == "_x.ai/session_notification":
        # Some Grok builds nest pending_interaction here; also appears as sessionUpdate.
        update = params.get("update") if isinstance(params.get("update"), dict) else params
        return _ingest_update(update)

    return []


def _ingest_update(update: dict[str, Any]) -> list[dict[str, Any]]:
    kind = str(update.get("sessionUpdate") or update.get("kind") or "")
    if not kind:
        return []

    if kind in _TOOL_START_ALIASES:
        title = sanitize_line(
            str(update.get("title") or update.get("toolCallId") or "tool"),
            max_len=80,
        )
        target = _tool_target(update)
        return [{
            "kind": EventKind.TOOL_STARTED,
            "summary": title if not target else f"{title} {target}",
            "payload": {
                "tool": title,
                "tool_call_id": str(update.get("toolCallId") or "")[:64],
                "target": target,
                # No raw input dict (C7): the concise sanitized target is
                # what the operator truthfully needs.
                "status": update.get("status") or "pending",
            },
            "ephemeral": False,
        }]

    if kind in _TOOL_UPDATE:
        title = sanitize_line(
            str(update.get("title") or update.get("toolCallId") or "tool"),
            max_len=80,
        )
        status = str(update.get("status") or "").lower()
        target = _tool_target(update)
        payload = {
            "tool": title,
            "tool_call_id": str(update.get("toolCallId") or "")[:64],
            "target": target,
            "status": status,
        }
        if status in ("failed", "error"):
            return [{
                "kind": EventKind.TOOL_FAILED,
                "summary": f"{title} failed",
                "payload": payload,
                "ephemeral": False,
            }]
        if status in ("completed", "complete", "done", "success"):
            return [{
                "kind": EventKind.TOOL_FINISHED,
                "summary": f"{title} done",
                "payload": payload,
                "ephemeral": False,
            }]
        return [{
            "kind": EventKind.TOOL_UPDATED,
            "summary": title,
            "payload": payload,
            "ephemeral": False,
        }]

    if kind in _TOOL_DELTA:
        title = sanitize_line(
            str(update.get("title") or update.get("toolCallId") or "tool"),
            max_len=80,
        )
        return [{
            "kind": EventKind.TOOL_UPDATED,
            "summary": title,
            "payload": {"tool": title, "delta": True},
            "ephemeral": True,
        }]

    if kind == "pending_interaction":
        # C1: emitted even under --always-approve; the auto-policy resolves
        # it. An annotation — never WAITING_PERMISSION/TRUST/INPUT.
        ikind = str(update.get("kind") or update.get("interactionKind") or "permission")
        return [{
            "kind": EventKind.AUTO_INTERACTION,
            "summary": f"{ikind} interaction (auto-policy)",
            "payload": {
                "wait_kind": ikind,
                "source": "pending_interaction",
                "auto": True,
            },
            "ephemeral": False,
        }]

    if kind == "interaction_resolved":
        return [{
            "kind": EventKind.AUTO_INTERACTION,
            "summary": "interaction resolved",
            "payload": {"source": "interaction_resolved", "auto": True},
            "ephemeral": False,
        }]

    if kind == "agent_thought_chunk":
        return [{
            "kind": EventKind.THINKING,
            "summary": "thinking",
            "payload": {},
            "ephemeral": True,
        }]

    if kind == "agent_message_chunk":
        return [{
            "kind": EventKind.ASSISTANT_ACTIVITY,
            "summary": "assistant text",
            "payload": {},
            "ephemeral": True,
        }]

    if kind == "hook_execution":
        name = sanitize_line(
            str(update.get("hook") or update.get("title") or "hook"), max_len=80
        )
        status = str(update.get("status") or "").lower()
        if status in ("completed", "complete", "done"):
            ek = EventKind.SUBTASK_FINISHED
        else:
            ek = EventKind.SUBTASK_STARTED
        return [{
            "kind": ek,
            "summary": f"hook {name}",
            "payload": {"name": name, "status": status},
            "ephemeral": False,
        }]

    if kind == "usage_update":
        from agent_bridge.telemetry import from_acp_update

        payload: dict[str, Any] = {"sessionUpdate": kind}
        telem = from_acp_update(update)
        if telem is not None:
            payload["telemetry"] = telem
        return [{
            "kind": EventKind.ASSISTANT_ACTIVITY,
            "summary": "usage update",
            "payload": payload,
            "ephemeral": True,
        }]

    if kind in ("session_info_update", "available_commands_update",
                "model_changed", "user_message_chunk", "session_summary_generated",
                "response_completed", "turn_completed"):
        return [{
            "kind": EventKind.ASSISTANT_ACTIVITY,
            "summary": kind.replace("_", " "),
            "payload": {"sessionUpdate": kind},
            "ephemeral": True,
        }]

    return []


def _tool_target(update: dict[str, Any]) -> str:
    raw = update.get("rawInput") or update.get("input") or {}
    if isinstance(raw, dict):
        for key in (
            "command", "path", "file_path", "target_file", "query", "pattern", "url",
        ):
            val = raw.get(key)
            if isinstance(val, str) and val.strip():
                return sanitize_line(val, max_len=80)
    title = str(update.get("title") or "")
    if ":" in title:
        return sanitize_line(title.split(":", 1)[1].strip(), max_len=80)
    return ""


def tool_identity(update: dict[str, Any]) -> str:
    """Meaningful BL-087 identity (tool + normalized argument digest).

    Display titles and call ids are presentation/wire identity, not action
    identity: six different ``read_file`` targets commonly share one title,
    while six retries commonly have six different call ids.
    """
    return action_signature(update)
