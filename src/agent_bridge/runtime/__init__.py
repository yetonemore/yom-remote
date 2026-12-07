"""Normalized P0 runtime: identity, events, state, adapters, tails.

Surface adapters emit provider-agnostic events. This package owns semantic
state, persistence hooks, replay, liveness policy, and failure classification.
Phone lifecycle never owns worker lifetime.
"""

from agent_bridge.runtime import capabilities, descendants, failures
from agent_bridge.runtime.event import RuntimeEvent
from agent_bridge.runtime.identity import new_run_id, pid_start_identity
from agent_bridge.runtime.liveness import StallDecision, evaluate_liveness
from agent_bridge.runtime.reducer import RunSnapshot, apply_event
from agent_bridge.runtime.registry import RuntimeRegistry, RuntimeSink
from agent_bridge.runtime.sanitize import (
    redact_credentials,
    sanitize_line,
    sanitize_native_text,
)
from agent_bridge.runtime.tail import BoundedNativeTail
from agent_bridge.runtime.types import (
    EventKind,
    FailureKind,
    SemanticState,
    TERMINAL_STATES,
    WAIT_STATES,
)

__all__ = [
    "BoundedNativeTail",
    "EventKind",
    "FailureKind",
    "RuntimeEvent",
    "RuntimeRegistry",
    "RuntimeSink",
    "RunSnapshot",
    "SemanticState",
    "StallDecision",
    "TERMINAL_STATES",
    "WAIT_STATES",
    "apply_event",
    "capabilities",
    "descendants",
    "evaluate_liveness",
    "failures",
    "new_run_id",
    "pid_start_identity",
    "redact_credentials",
    "sanitize_line",
    "sanitize_native_text",
]
