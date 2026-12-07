"""Frozen P0 semantic vocabulary."""

from __future__ import annotations

from enum import Enum


class SemanticState(str, Enum):
    STARTING = "starting"
    ALIVE_QUIET = "alive_quiet"
    THINKING = "thinking"
    TOOL_RUNNING = "tool_running"
    WAITING_PERMISSION = "waiting_permission"
    WAITING_TRUST = "waiting_trust"
    WAITING_INPUT = "waiting_input"
    RECONNECTING = "reconnecting"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    STALLED_VERIFIED = "stalled_verified"
    INTERRUPTED = "interrupted"


TERMINAL_STATES = frozenset({
    SemanticState.COMPLETED,
    SemanticState.FAILED,
    SemanticState.CANCELLED,
    SemanticState.STALLED_VERIFIED,
    SemanticState.INTERRUPTED,
})

WAIT_STATES = frozenset({
    SemanticState.WAITING_PERMISSION,
    SemanticState.WAITING_TRUST,
    SemanticState.WAITING_INPUT,
})


class EventKind(str, Enum):
    PROCESS_BORN = "process_born"
    PROCESS_ALIVE = "process_alive"
    PROCESS_EXITED = "process_exited"
    ASSISTANT_ACTIVITY = "assistant_activity"
    THINKING = "thinking"
    TOOL_STARTED = "tool_started"
    TOOL_UPDATED = "tool_updated"
    TOOL_FINISHED = "tool_finished"
    TOOL_FAILED = "tool_failed"
    PERMISSION_REQUIRED = "permission_required"
    PERMISSION_RESOLVED = "permission_resolved"
    PERMISSION_DENIED = "permission_denied"
    TRUST_REQUIRED = "trust_required"
    INPUT_REQUIRED = "input_required"
    INPUT_RESOLVED = "input_resolved"
    SUBTASK_STARTED = "subtask_started"
    SUBTASK_FINISHED = "subtask_finished"
    # Provider interaction the Bridge auto-resolved (auto-approve policy).
    # An annotation — never an operator wait state (Track B C1).
    AUTO_INTERACTION = "auto_interaction"
    RECONNECT = "reconnect"
    REPLAY = "replay"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    INTERRUPTED = "interrupted"
    STALLED_VERIFIED = "stalled_verified"
    NATIVE_OUTPUT = "native_output"
    MALFORMED = "malformed"


# Persisted milestones. Streaming text/thoughts stay ephemeral.
MILESTONE_KINDS = frozenset({
    EventKind.PROCESS_BORN,
    EventKind.PROCESS_ALIVE,
    EventKind.PROCESS_EXITED,
    EventKind.TOOL_STARTED,
    EventKind.TOOL_UPDATED,
    EventKind.TOOL_FINISHED,
    EventKind.TOOL_FAILED,
    EventKind.PERMISSION_REQUIRED,
    EventKind.PERMISSION_RESOLVED,
    EventKind.PERMISSION_DENIED,
    EventKind.TRUST_REQUIRED,
    EventKind.INPUT_REQUIRED,
    EventKind.INPUT_RESOLVED,
    EventKind.SUBTASK_STARTED,
    EventKind.SUBTASK_FINISHED,
    EventKind.AUTO_INTERACTION,
    EventKind.RECONNECT,
    EventKind.REPLAY,
    EventKind.COMPLETED,
    EventKind.FAILED,
    EventKind.CANCELLED,
    EventKind.INTERRUPTED,
    EventKind.STALLED_VERIFIED,
    EventKind.NATIVE_OUTPUT,
    EventKind.MALFORMED,
})


class FailureKind(str, Enum):
    NONE = ""
    WORKER_EXIT = "worker_exit"
    ADAPTER_FAILURE = "adapter_failure"
    TOOL_FAILED_CONTINUES = "tool_failed_continues"
    PERMISSION_DENIED = "permission_denied"
    WAITING_INPUT = "waiting_input"
    CLIENT_DISCONNECT = "client_disconnect"
    BRIDGE_INTERRUPTION = "bridge_interruption"
    STALL_VERIFIED = "stall_verified"
    HARD_CEILING = "hard_ceiling"
    CANCELLED = "cancelled"
    REPETITION = "repetition"
    SPAWN_FAILURE = "spawn_failure"
    AGENT_ERROR = "agent_error"
