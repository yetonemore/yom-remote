"""Claude / Qoder stream-json → normalized events.

Phase-0: tool lifecycle is assistant ``tool_use`` / user ``tool_result``.
``system.permission_denied`` is structured auto-deny, not a blocking wait.
``control_request`` / ``can_use_tool`` was not observed on ``-p``.

Track B C7: adapter payloads never persist raw tool inputs — only concise
sanitized targets. Track B C9: a failed ``result`` envelope is a typed
``agent_error`` (the CLI reported the failure; the process did not crash).
"""

from __future__ import annotations

from typing import Any

from agent_bridge.runtime.sanitize import sanitize_line
from agent_bridge.runtime.types import EventKind


def ingest_stream_json_event(event: dict[str, Any]) -> list[dict[str, Any]]:
    if not isinstance(event, dict):
        return [{"kind": EventKind.MALFORMED, "summary": "non-object stream-json",
                 "payload": {}, "ephemeral": True}]

    etype = str(event.get("type") or "")
    subtype = str(event.get("subtype") or "")
    out: list[dict[str, Any]] = []

    if etype == "system" and subtype == "permission_denied":
        tool = sanitize_line(
            str(event.get("tool_name") or event.get("tool") or ""), max_len=80
        )
        out.append({
            "kind": EventKind.PERMISSION_DENIED,
            "summary": f"{tool} denied (dontAsk/policy)" if tool
            else "permission denied (policy)",
            "payload": {
                "tool": tool,
                "reason": str(event.get("decision_reason_type") or "mode")[:40],
            },
            "ephemeral": False,
        })
        return out

    if etype == "system" and subtype in ("thinking_tokens", "hook_started"):
        out.append({
            "kind": EventKind.THINKING if subtype == "thinking_tokens"
            else EventKind.SUBTASK_STARTED,
            "summary": subtype.replace("_", " "),
            "payload": {
                "name": sanitize_line(
                    str(event.get("hook_name") or subtype), max_len=80
                )
            },
            "ephemeral": subtype == "thinking_tokens",
        })
        return out

    if etype == "system" and subtype == "hook_finished":
        out.append({
            "kind": EventKind.SUBTASK_FINISHED,
            "summary": "hook finished",
            "payload": {
                "name": sanitize_line(
                    str(event.get("hook_name") or "hook"), max_len=80
                )
            },
            "ephemeral": False,
        })
        return out

    if etype == "system" and subtype == "init":
        out.append({
            "kind": EventKind.PROCESS_ALIVE,
            "summary": "stream-json init",
            "payload": {
                "session_id": str(event.get("session_id") or "")[:64],
                "permission_mode": str(event.get("permissionMode") or "")[:40],
                # Handshake-advertised capabilities feed the C2 manifest.
                "advertised_capabilities": [
                    str(x)[:40] for x in (event.get("capabilities") or [])
                    if isinstance(x, str)
                ][:16],
            },
            "ephemeral": False,
        })
        return out

    blocks = _content_blocks(event)
    if etype == "assistant":
        for block in blocks:
            if not isinstance(block, dict):
                continue
            btype = block.get("type")
            if btype == "tool_use":
                name = sanitize_line(str(block.get("name") or "tool"), max_len=80)
                target = _input_target(block.get("input"))
                out.append({
                    "kind": EventKind.TOOL_STARTED,
                    "summary": name if not target else f"{name} {target}",
                    "payload": {
                        "tool": name,
                        "tool_call_id": str(block.get("id") or "")[:64],
                        "target": target,
                        # No raw input dict persisted (C7).
                    },
                    "ephemeral": False,
                })
            elif btype == "thinking":
                out.append({
                    "kind": EventKind.THINKING,
                    "summary": "thinking",
                    "payload": {},
                    "ephemeral": True,
                })
            elif btype == "text":
                out.append({
                    "kind": EventKind.ASSISTANT_ACTIVITY,
                    "summary": "assistant text",
                    "payload": {},
                    "ephemeral": True,
                })
        if not out:
            out.append({
                "kind": EventKind.ASSISTANT_ACTIVITY,
                "summary": "assistant",
                "payload": {},
                "ephemeral": True,
            })
        return out

    if etype == "user":
        for block in blocks:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_result":
                err = bool(block.get("is_error"))
                out.append({
                    "kind": EventKind.TOOL_FAILED if err else EventKind.TOOL_FINISHED,
                    "summary": "tool error" if err else "tool done",
                    "payload": {
                        "tool_call_id": str(block.get("tool_use_id") or "")[:64],
                        "is_error": err,
                    },
                    "ephemeral": False,
                })
        return out

    if etype == "result":
        is_error = bool(event.get("is_error"))
        payload: dict[str, Any] = {
            "subtype": str(event.get("subtype") or "")[:40],
            # Typed: agent-reported error at exit 0 is agent_error, not
            # adapter or worker-exit (shared audit L1).
            "failure_kind": "agent_error" if is_error else "",
        }
        # The warm/headless caller overwrites this with the primary-model
        # object when it has one. This fallback still keeps the window.
        from agent_bridge.warm import extract_usage

        usage_fields = extract_usage(event)
        telem = usage_fields.get("telemetry") if isinstance(usage_fields, dict) else None
        if isinstance(telem, dict):
            payload["telemetry"] = telem
        out.append({
            "kind": EventKind.FAILED if is_error else EventKind.COMPLETED,
            "summary": "result error" if is_error else "result",
            "payload": payload,
            "ephemeral": False,
        })
        return out

    if etype == "rate_limit_event":
        from agent_bridge.telemetry import rate_limit_from_event

        rate = rate_limit_from_event(event)
        payload = {}
        if rate is not None:
            payload["telemetry"] = {
                "usage_source": "cli",
                "rate_limit": rate,
                "context_window": None,
                "context_used_tokens": None,
                "context_usage_ratio": None,
                "fill_pct": None,
            }
        out.append({
            "kind": EventKind.ASSISTANT_ACTIVITY,
            "summary": etype,
            "payload": payload,
            "ephemeral": True,
        })
        return out

    if etype == "stream_event":
        out.append({
            "kind": EventKind.ASSISTANT_ACTIVITY,
            "summary": etype,
            "payload": {},
            "ephemeral": True,
        })
        return out

    return out


def _content_blocks(event: dict[str, Any]) -> list:
    # Live wire uses message.content; Phase-0 fixtures also use top-level content.
    if isinstance(event.get("content"), list):
        return event["content"]
    msg = event.get("message")
    if isinstance(msg, dict) and isinstance(msg.get("content"), list):
        return msg["content"]
    return []


def _input_target(raw: Any) -> str:
    if isinstance(raw, dict):
        for key in ("command", "path", "file_path", "query", "pattern", "url"):
            val = raw.get(key)
            if isinstance(val, str) and val.strip():
                return sanitize_line(val, max_len=80)
    return ""
