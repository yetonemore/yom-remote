"""Evidence-based liveness. Silence alone never classifies or kills."""

from __future__ import annotations

from dataclasses import dataclass

from agent_bridge.runtime.reducer import RunSnapshot
from agent_bridge.runtime.types import TERMINAL_STATES, SemanticState


@dataclass(frozen=True)
class StallDecision:
    stalled: bool
    reason: str = ""
    quiet_for_s: float = 0.0
    process_alive: bool | None = None


def evaluate_liveness(
    snap: RunSnapshot | None,
    *,
    quiet_for_s: float = 0.0,
    process_alive: bool | None = None,
    wall_exceeded: bool = False,
    cpu_busy: bool | None = None,
    io_busy: bool | None = None,
) -> StallDecision:
    """Return whether a worker is ``stalled_verified``.

    Rules (frozen P0 contract):
    - no stdout/text for N seconds is never sufficient to stall or kill;
    - CPU / I/O / transcript growth are supporting diagnostics only;
    - zero CPU is never proof of stall; CPU activity is never proof of progress;
    - wall exceeded is a hard ceiling (caller classifies ``hard_ceiling``),
      not a verified stall;
    - a verified stall requires explicit evidence that the process is gone
      without a completion event (caller still decides termination).
    """
    del cpu_busy, io_busy  # supporting only — intentionally unused
    if snap is None or snap.semantic_state in TERMINAL_STATES:
        return StallDecision(
            stalled=False,
            reason="terminal_or_missing",
            quiet_for_s=quiet_for_s,
            process_alive=process_alive,
        )
    if wall_exceeded:
        return StallDecision(
            stalled=False,
            reason="hard_ceiling",
            quiet_for_s=quiet_for_s,
            process_alive=process_alive,
        )
    # Silence, even very long silence, is alive_quiet — never stalled.
    if process_alive is False and snap.semantic_state not in TERMINAL_STATES:
        # Process gone without a terminal event: evidence of death, not stall.
        return StallDecision(
            stalled=False,
            reason="process_gone",
            quiet_for_s=quiet_for_s,
            process_alive=False,
        )
    return StallDecision(
        stalled=False,
        reason="alive_or_unknown",
        quiet_for_s=quiet_for_s,
        process_alive=process_alive,
    )


def suggested_state_for_quiet(snap: RunSnapshot) -> SemanticState:
    """Silence may flip thinking → alive_quiet; it never terminates."""
    if snap.semantic_state in (
        SemanticState.THINKING,
        SemanticState.STARTING,
    ) and not snap.tool_name:
        return SemanticState.ALIVE_QUIET
    return snap.semantic_state
