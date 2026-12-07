"""Typed failure taxonomy (Track B C9 / universal handoff §10).

Runner/warm/service pass a typed ``failure_class`` (a ``FailureKind`` value)
end-to-end. No caller classifies a failure by substring-matching user-facing
English: operator wording can change without changing semantics.

No generic "timeout": a condition is only named ``hard_ceiling`` when the
configured wall actually caused the terminal state.
"""

from __future__ import annotations

from agent_bridge.runtime.types import FailureKind


class F:
    WORKER_EXIT = FailureKind.WORKER_EXIT.value
    ADAPTER_FAILURE = FailureKind.ADAPTER_FAILURE.value
    TOOL_FAILED_CONTINUES = FailureKind.TOOL_FAILED_CONTINUES.value
    PERMISSION_DENIED = FailureKind.PERMISSION_DENIED.value
    WAITING_INPUT = FailureKind.WAITING_INPUT.value
    CLIENT_DISCONNECT = FailureKind.CLIENT_DISCONNECT.value
    BRIDGE_INTERRUPTION = FailureKind.BRIDGE_INTERRUPTION.value
    STALL_VERIFIED = FailureKind.STALL_VERIFIED.value
    HARD_CEILING = FailureKind.HARD_CEILING.value
    CANCELLED = FailureKind.CANCELLED.value
    REPETITION = FailureKind.REPETITION.value
    SPAWN_FAILURE = FailureKind.SPAWN_FAILURE.value
    AGENT_ERROR = FailureKind.AGENT_ERROR.value
    NONE = FailureKind.NONE.value


ALL_CLASSES = frozenset(
    v.value for v in FailureKind
)


def as_failure_kind(value: str | FailureKind | None) -> FailureKind:
    """Coerce a typed class to FailureKind; unknown values degrade to
    ADAPTER_FAILURE rather than guessing."""
    if isinstance(value, FailureKind):
        return value
    if not value:
        return FailureKind.NONE
    try:
        return FailureKind(value)
    except ValueError:
        return FailureKind.ADAPTER_FAILURE


# Worker-survival wording after Bridge restart/crash (handoff §8): the OS may
# have kept the native process alive as an orphan; resume is a NEW process on
# the same CLI session, never process reattachment.
ORPHAN_POSSIBLE_NOTE = (
    "worker survival unknown — on this host native workers usually survive "
    "a bridge restart as orphaned processes; resume starts a new worker on "
    "the same CLI session"
)
