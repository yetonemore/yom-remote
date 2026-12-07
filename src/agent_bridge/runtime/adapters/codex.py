"""Codex ``exec --json`` JSONL → normalized events.

Phase-0: line-streamed ``thread.started``, ``turn.started``,
``item.started/completed`` (``command_execution``), ``turn.completed``.

Track B C10: ``turn.completed`` is a provider milestone, NOT process-terminal
truth (Phase-0 wire shows it ~0.1 s before exit). It maps to a non-terminal
PROCESS_ALIVE milestone; the process exit / result authority decides the run.
A later nonzero worker exit must not be hidden by a terminal-sticky marker.
"""

from __future__ import annotations

from typing import Any

from agent_bridge.runtime.sanitize import sanitize_line
from agent_bridge.runtime.types import EventKind


def ingest_codex_event(event: dict[str, Any]) -> list[dict[str, Any]]:
    if not isinstance(event, dict):
        return [{"kind": EventKind.MALFORMED, "summary": "non-object Codex line",
                 "payload": {}, "ephemeral": True}]

    etype = str(event.get("type") or "")
    item = event.get("item") if isinstance(event.get("item"), dict) else {}

    if etype == "thread.started":
        tid = event.get("thread_id") or event.get("session_id") or ""
        return [{
            "kind": EventKind.PROCESS_BORN,
            "summary": "codex thread",
            "payload": {"session_id": str(tid)[:64]},
            "ephemeral": False,
        }]

    if etype == "turn.started":
        return [{
            "kind": EventKind.PROCESS_ALIVE,
            "summary": "codex turn started",
            "payload": {},
            "ephemeral": False,
        }]

    if etype == "item.started":
        itype = str(item.get("type") or "")
        if itype == "command_execution":
            cmd = sanitize_line(str(item.get("command") or ""), max_len=80)
            return [{
                "kind": EventKind.TOOL_STARTED,
                "summary": f"exec {cmd}" if cmd else "command",
                "payload": {
                    "tool": "command_execution",
                    "tool_call_id": str(item.get("id") or "")[:64],
                    "target": cmd,
                    "status": item.get("status") or "in_progress",
                },
                "ephemeral": False,
            }]
        return [{
            "kind": EventKind.ASSISTANT_ACTIVITY,
            "summary": itype or "item started",
            "payload": {"item_type": itype[:40]},
            "ephemeral": True,
        }]

    if etype == "item.completed":
        itype = str(item.get("type") or "")
        if itype == "command_execution":
            code = item.get("exit_code")
            status = str(item.get("status") or "")
            failed = status in ("failed", "error") or (
                isinstance(code, int) and code != 0
            )
            cmd = sanitize_line(str(item.get("command") or ""), max_len=80)
            return [{
                "kind": EventKind.TOOL_FAILED if failed else EventKind.TOOL_FINISHED,
                "summary": f"exec exit {code}" if code is not None else "exec done",
                "payload": {
                    "tool": "command_execution",
                    "tool_call_id": str(item.get("id") or "")[:64],
                    "target": cmd,
                    "exit_code": code,
                    "status": status,
                },
                "ephemeral": False,
            }]
        if itype == "agent_message":
            return [{
                "kind": EventKind.ASSISTANT_ACTIVITY,
                "summary": "agent message",
                "payload": {},
                "ephemeral": True,
            }]
        return []

    if etype == "turn.completed":
        # Milestone only — process exit remains the terminal authority (C10).
        # Usage is kept. It does not make this event terminal.
        payload: dict[str, Any] = {"milestone": "turn.completed"}
        usage = event.get("usage")
        if isinstance(usage, dict):
            from agent_bridge.telemetry import from_codex_usage

            telem = from_codex_usage(usage)
            if telem is not None:
                payload["telemetry"] = telem
        return [{
            "kind": EventKind.PROCESS_ALIVE,
            "summary": "codex turn completed (exit authority pending)",
            "payload": payload,
            "ephemeral": False,
        }]

    if etype == "turn.failed" or etype == "error":
        return [{
            "kind": EventKind.FAILED,
            "summary": sanitize_line(
                str(event.get("message") or "codex error"), max_len=200
            ),
            "payload": {"failure_kind": "adapter_failure"},
            "ephemeral": False,
        }]

    return []
