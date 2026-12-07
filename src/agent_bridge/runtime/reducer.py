"""Apply a normalized event to a run snapshot."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from agent_bridge.runtime.event import RuntimeEvent
from agent_bridge.runtime.types import (
    TERMINAL_STATES,
    EventKind,
    FailureKind,
    SemanticState,
)

_OPEN_TOOL_KINDS = {
    EventKind.TOOL_STARTED,
    EventKind.TOOL_UPDATED,
}
_CLOSE_TOOL_KINDS = {
    EventKind.TOOL_FINISHED,
    EventKind.TOOL_FAILED,
}

STATE_LABELS = {
    SemanticState.STARTING: "Starting",
    SemanticState.ALIVE_QUIET: "Alive, quiet",
    SemanticState.THINKING: "Thinking",
    SemanticState.TOOL_RUNNING: "Tool running",
    SemanticState.WAITING_PERMISSION: "Waiting on permission",
    SemanticState.WAITING_TRUST: "Waiting on trust",
    SemanticState.WAITING_INPUT: "Waiting for input",
    SemanticState.RECONNECTING: "Reconnecting",
    SemanticState.COMPLETED: "Completed",
    SemanticState.FAILED: "Failed",
    SemanticState.CANCELLED: "Cancelled",
    SemanticState.STALLED_VERIFIED: "Stalled (verified)",
    SemanticState.INTERRUPTED: "Interrupted",
}


@dataclass
class RunSnapshot:
    run_id: str
    conversation_id: str
    generation: int
    kind: str = ""
    surface: str = ""
    mode: str = ""  # warm | headless | job
    session_id: str = ""
    pid: int | None = None
    pid_start: str = ""
    semantic_state: SemanticState = SemanticState.STARTING
    failure_kind: FailureKind = FailureKind.NONE
    summary: str = ""
    tool_name: str = ""
    tool_target: str = ""
    last_tool_name: str = ""
    last_tool_target: str = ""
    wait_kind: str = ""
    wait_detail: str = ""
    orphan_possible: bool = False
    started_at: str = ""
    updated_at: str = ""
    ended_at: str = ""
    last_evidence_at: str = ""
    last_seq: int = 0
    replay_truncated: bool = False
    client_disconnected: bool = False
    # C2: runtime-derived capability manifest for this surface × mode ×
    # session. Optional interactive controls default false; persisted on the
    # run row so a reconnecting client re-derives identical controls.
    capabilities: dict[str, Any] = field(default_factory=dict)
    extra: dict[str, Any] = field(default_factory=dict)
    # Normalized CLI telemetry for this run. Empty until a surface reports
    # usage or a plan limit. Unknown numbers stay null inside the dict.
    telemetry: dict[str, Any] = field(default_factory=dict)

    @property
    def open(self) -> bool:
        return self.semantic_state not in TERMINAL_STATES

    @property
    def state_label(self) -> str:
        return STATE_LABELS.get(self.semantic_state, self.semantic_state.value)

    def as_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "conversation_id": self.conversation_id,
            "generation": self.generation,
            "kind": self.kind,
            "surface": self.surface,
            "mode": self.mode,
            "session_id": self.session_id,
            "pid": self.pid,
            "pid_start": self.pid_start,
            "semantic_state": self.semantic_state.value,
            "state_label": self.state_label,
            "failure_kind": self.failure_kind.value,
            "summary": self.summary,
            "tool_name": self.tool_name,
            "tool_target": self.tool_target,
            "last_tool_name": self.last_tool_name,
            "last_tool_target": self.last_tool_target,
            "wait_kind": self.wait_kind,
            "wait_detail": self.wait_detail,
            "orphan_possible": self.orphan_possible,
            "started_at": self.started_at,
            "updated_at": self.updated_at,
            "ended_at": self.ended_at,
            "last_evidence_at": self.last_evidence_at,
            "last_seq": self.last_seq,
            "replay_truncated": self.replay_truncated,
            "client_disconnected": self.client_disconnected,
            "capabilities": dict(self.capabilities),
            "open": self.open,
        } | ({"telemetry": dict(self.telemetry)} if self.telemetry else {})


def _absorb_telemetry(snap: RunSnapshot, event: RuntimeEvent) -> None:
    payload = event.payload if isinstance(event.payload, dict) else {}
    incoming = payload.get("telemetry")
    if not isinstance(incoming, dict) or not incoming:
        return
    from agent_bridge.telemetry import merge_telemetry

    merged = merge_telemetry(snap.telemetry or None, incoming)
    snap.telemetry = merged or {}


def apply_event(snap: RunSnapshot, event: RuntimeEvent) -> RunSnapshot:
    """Pure reducer. Terminal states stay terminal except reconnect markers."""
    _absorb_telemetry(snap, event)
    snap.last_seq = max(snap.last_seq, event.seq)
    snap.updated_at = event.ts
    if event.kind != EventKind.RECONNECT:
        snap.last_evidence_at = event.ts

    if event.kind == EventKind.RECONNECT:
        snap.client_disconnected = False
        if snap.open:
            # Overlay only — worker state is unchanged.
            return snap
        return snap

    if event.kind == EventKind.REPLAY:
        snap.replay_truncated = bool(event.payload.get("truncated"))
        return snap

    if snap.semantic_state in TERMINAL_STATES:
        # Late events after completion cannot mutate the terminal classification.
        return snap

    if event.kind == EventKind.PROCESS_BORN:
        if event.payload.get("pid") is not None:
            try:
                snap.pid = int(event.payload["pid"])
            except (TypeError, ValueError):
                pass
        snap.pid_start = str(event.payload.get("pid_start") or snap.pid_start)
        if event.payload.get("session_id"):
            snap.session_id = str(event.payload["session_id"])
        snap.semantic_state = SemanticState.STARTING
        snap.summary = event.summary or "process started"
        return snap

    if event.kind == EventKind.PROCESS_ALIVE:
        if snap.semantic_state == SemanticState.STARTING:
            snap.semantic_state = SemanticState.ALIVE_QUIET
        snap.summary = event.summary or snap.summary or "process alive"
        return snap

    if event.kind == EventKind.THINKING:
        if snap.semantic_state not in (
            SemanticState.TOOL_RUNNING,
            SemanticState.WAITING_PERMISSION,
            SemanticState.WAITING_TRUST,
            SemanticState.WAITING_INPUT,
        ):
            snap.semantic_state = SemanticState.THINKING
        snap.summary = event.summary or "thinking"
        return snap

    if event.kind == EventKind.ASSISTANT_ACTIVITY:
        if snap.semantic_state in (
            SemanticState.STARTING,
            SemanticState.ALIVE_QUIET,
            SemanticState.THINKING,
        ):
            snap.semantic_state = SemanticState.THINKING
        snap.summary = event.summary or "assistant activity"
        return snap

    if event.kind in _OPEN_TOOL_KINDS:
        name = str(event.payload.get("tool") or event.payload.get("name") or "")
        target = _concise_target(event.payload)
        if name:
            snap.tool_name = name
            snap.last_tool_name = name
        if target:
            snap.tool_target = target
            snap.last_tool_target = target
        snap.semantic_state = SemanticState.TOOL_RUNNING
        snap.summary = event.summary or (name or "tool")
        return snap

    if event.kind in _CLOSE_TOOL_KINDS:
        if event.kind == EventKind.TOOL_FAILED:
            snap.failure_kind = FailureKind.TOOL_FAILED_CONTINUES
        snap.tool_name = ""
        snap.tool_target = ""
        name = str(event.payload.get("tool") or snap.last_tool_name or "tool")
        snap.semantic_state = SemanticState.THINKING
        snap.summary = event.summary or f"{name} finished"
        return snap

    if event.kind == EventKind.PERMISSION_REQUIRED:
        snap.semantic_state = SemanticState.WAITING_PERMISSION
        snap.wait_kind = "permission"
        snap.wait_detail = event.summary or "permission interaction"
        snap.summary = snap.wait_detail
        return snap

    if event.kind == EventKind.PERMISSION_RESOLVED:
        snap.wait_kind = ""
        snap.wait_detail = ""
        snap.semantic_state = (
            SemanticState.TOOL_RUNNING if snap.last_tool_name else SemanticState.THINKING
        )
        snap.summary = event.summary or "permission resolved"
        return snap

    if event.kind == EventKind.PERMISSION_DENIED:
        # Structured auto-deny — not a blocking phone wait.
        snap.failure_kind = FailureKind.PERMISSION_DENIED
        snap.wait_kind = ""
        snap.wait_detail = ""
        snap.semantic_state = SemanticState.THINKING
        snap.summary = event.summary or "permission denied (policy)"
        return snap

    if event.kind == EventKind.TRUST_REQUIRED:
        snap.semantic_state = SemanticState.WAITING_TRUST
        snap.wait_kind = "trust"
        snap.wait_detail = event.summary or "trust / setup"
        snap.summary = snap.wait_detail
        return snap

    if event.kind == EventKind.INPUT_REQUIRED:
        snap.semantic_state = SemanticState.WAITING_INPUT
        snap.wait_kind = "input"
        snap.wait_detail = event.summary or "waiting for input"
        snap.failure_kind = FailureKind.WAITING_INPUT
        snap.summary = snap.wait_detail
        return snap

    if event.kind == EventKind.INPUT_RESOLVED:
        snap.wait_kind = ""
        snap.wait_detail = ""
        snap.semantic_state = SemanticState.THINKING
        snap.summary = event.summary or "input resolved"
        return snap

    if event.kind == EventKind.SUBTASK_STARTED:
        snap.extra["subtask"] = event.payload.get("name") or "subtask"
        if snap.semantic_state in (
            SemanticState.STARTING,
            SemanticState.ALIVE_QUIET,
        ):
            snap.semantic_state = SemanticState.THINKING
        snap.summary = event.summary or "subtask active"
        return snap

    if event.kind == EventKind.SUBTASK_FINISHED:
        snap.extra.pop("subtask", None)
        snap.summary = event.summary or "subtask finished"
        return snap

    if event.kind == EventKind.AUTO_INTERACTION:
        # C1: the Bridge auto-policy resolved this interaction — an operator
        # annotation, never a wait state, and it must not clobber an active
        # tool context.
        if snap.semantic_state in (
            SemanticState.STARTING,
            SemanticState.ALIVE_QUIET,
        ):
            snap.semantic_state = SemanticState.THINKING
        snap.summary = event.summary or "interaction auto-resolved"
        return snap

    if event.kind == EventKind.NATIVE_OUTPUT:
        # Diagnostic only — never a state driver when structured truth exists.
        if snap.semantic_state == SemanticState.STARTING:
            snap.semantic_state = SemanticState.ALIVE_QUIET
        return snap

    if event.kind == EventKind.MALFORMED:
        snap.summary = event.summary or "malformed event ignored"
        return snap

    if event.kind == EventKind.PROCESS_EXITED:
        code = event.payload.get("exit_code")
        snap.ended_at = event.ts
        if snap.semantic_state in TERMINAL_STATES:
            return snap
        snap.semantic_state = SemanticState.FAILED
        snap.failure_kind = FailureKind.WORKER_EXIT
        snap.summary = event.summary or f"worker exited {code}"
        return snap

    if event.kind == EventKind.COMPLETED:
        snap.semantic_state = SemanticState.COMPLETED
        snap.ended_at = event.ts
        snap.summary = event.summary or "completed"
        return snap

    if event.kind == EventKind.FAILED:
        snap.semantic_state = SemanticState.FAILED
        snap.ended_at = event.ts
        kind = event.payload.get("failure_kind")
        if kind:
            try:
                snap.failure_kind = FailureKind(kind)
            except ValueError:
                snap.failure_kind = FailureKind.ADAPTER_FAILURE
        elif snap.failure_kind == FailureKind.NONE:
            snap.failure_kind = FailureKind.ADAPTER_FAILURE
        snap.summary = event.summary or "failed"
        return snap

    if event.kind == EventKind.CANCELLED:
        snap.semantic_state = SemanticState.CANCELLED
        snap.failure_kind = FailureKind.CANCELLED
        snap.ended_at = event.ts
        snap.summary = event.summary or "cancelled"
        if event.payload.get("orphan_possible"):
            snap.orphan_possible = True
        return snap

    if event.kind == EventKind.INTERRUPTED:
        snap.semantic_state = SemanticState.INTERRUPTED
        snap.failure_kind = FailureKind.BRIDGE_INTERRUPTION
        snap.orphan_possible = bool(event.payload.get("orphan_possible", True))
        snap.ended_at = event.ts
        snap.summary = event.summary or (
            "bridge lost authority; worker survival unknown"
        )
        return snap

    if event.kind == EventKind.STALLED_VERIFIED:
        snap.semantic_state = SemanticState.STALLED_VERIFIED
        snap.failure_kind = FailureKind.STALL_VERIFIED
        snap.ended_at = event.ts
        snap.summary = event.summary or "stalled (verified)"
        return snap

    return snap


def _concise_target(payload: dict[str, Any]) -> str:
    for key in ("target", "path", "command", "url", "query"):
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            text = " ".join(val.split())
            return text[:80]
    raw = payload.get("input")
    if isinstance(raw, dict):
        for key in ("command", "path", "file_path", "query", "pattern"):
            val = raw.get(key)
            if isinstance(val, str) and val.strip():
                return " ".join(val.split())[:80]
    if isinstance(raw, str) and raw.strip():
        return " ".join(raw.split())[:80]
    return ""
