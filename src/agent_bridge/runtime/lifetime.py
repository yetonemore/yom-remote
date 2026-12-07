"""Agent-turn lifetime clocks.

Issue #25 (reopened): native **interactive** turns must not be killed by
elapsed wall-clock or elapsed silence. Silence is operator visibility
(``alive_quiet`` / quiet-for), not proof of failure. A healthy Codex/Claude
turn can reason or wait on a tool for minutes without emitting a line.

Policies:

- ``interactive`` (default, phone/web/telegram chat): no generic Bridge wall,
  no silence/idle kill. Terminate only on explicit Stop, provider/runtime
  error, process/session exit, or the repetition breaker.
- ``unattended`` (jobs / background when no operator can Stop): idle kill if
  armed, else a non-legacy positive wall as ``hard_ceiling``. Legacy 1800s
  and 3600s values are never ordinary walls.
- ``handshake``: bounded startup/RPC wait. Not a user-turn lifetime.

Protocol handshake/startup callers pass ``policy="handshake"`` (or a
positive literal through :func:`wall_seconds`) and never go through the
interactive path.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass


# Standing product defaults that used to masquerade as "the" turn limit.
# They are not catastrophe ceilings; issue #25 forbids keeping them as
# ordinary kill clocks.
LEGACY_ORDINARY_WALLS = frozenset({1800.0, 3600.0})

POLICY_INTERACTIVE = "interactive"
POLICY_UNATTENDED = "unattended"
POLICY_HANDSHAKE = "handshake"


class TurnIdleTimeout(Exception):
    """No protocol/stdout progress for ``idle_s`` seconds (unattended only)."""

    def __init__(self, idle_s: float):
        self.idle_s = float(idle_s)
        super().__init__(stall_message(self.idle_s))


def stall_message(idle_s: float) -> str:
    return (
        f"Unattended turn stopped after {int(idle_s)}s with no output "
        f"(idle_timeout). Interactive native turns are not killed for "
        f"silence; this path is only for unattended/background work."
    )


def wall_seconds(timeout: float | int | None) -> float | None:
    """Return a positive wall in seconds, or None to disable the wall.

    Handshake/startup callers use this directly. Agent chat turns should use
    :func:`turn_clocks` so interactive sessions cannot be killed by elapsed
    time, and leftover 1800/3600 values cannot masquerade as ceilings.
    """
    try:
        t = float(timeout) if timeout is not None else 0.0
    except (TypeError, ValueError):
        t = 0.0
    if t <= 0:
        return None
    return t


@dataclass(frozen=True)
class TurnClocks:
    """Resolved kill clocks for one agent turn.

    ``wall`` / ``idle`` are durations in seconds, or None when that clock
    is not armed.
    """

    wall: float | None
    idle: float | None


def _as_seconds(value: float | int | None) -> float:
    try:
        return float(value) if value is not None else 0.0
    except (TypeError, ValueError):
        return 0.0


def turn_clocks(
    timeout: float | int | None,
    idle_timeout: float | int | None = 0.0,
    *,
    policy: str = POLICY_INTERACTIVE,
) -> TurnClocks:
    """Resolve kill clocks for one agent turn.

    ``idle_timeout`` on an interactive profile is diagnostic only (quiet-for
    UI). It is never a kill clock unless ``policy="unattended"``.
    """
    idle = _as_seconds(idle_timeout)
    wall = _as_seconds(timeout)
    if policy == POLICY_HANDSHAKE:
        return TurnClocks(wall=wall_seconds(timeout), idle=None)
    if policy == POLICY_UNATTENDED:
        idle_armed = idle > 0
        wall_armed = wall > 0 and wall not in LEGACY_ORDINARY_WALLS
        if idle_armed:
            return TurnClocks(wall=None, idle=idle)
        if wall_armed:
            return TurnClocks(wall=wall, idle=None)
        return TurnClocks(wall=None, idle=None)
    # interactive (default): no generic wall, no silence kill.
    return TurnClocks(wall=None, idle=None)


def wait_timeout(deadline: float | None, now: float) -> float | None:
    """Timeout arg for ``asyncio.wait`` / ``wait_for``.

    ``None`` waits until the awaited work finishes (no wall). Raises
    ``asyncio.TimeoutError`` if a wall has already elapsed.
    """
    if deadline is None:
        return None
    remaining = deadline - now
    if remaining <= 0:
        raise asyncio.TimeoutError()
    return max(0.05, remaining)


def next_turn_wait(
    now: float,
    last_activity: float,
    clocks: TurnClocks,
    wall_deadline: float | None,
) -> float | None:
    """Timeout for the next readline / wait slice.

    Raises ``TurnIdleTimeout`` or ``asyncio.TimeoutError`` when a clock
    has already expired. ``None`` means wait without a Bridge deadline.
    """
    if clocks.idle is not None and (now - last_activity) >= clocks.idle:
        raise TurnIdleTimeout(clocks.idle)
    if wall_deadline is not None and now >= wall_deadline:
        raise asyncio.TimeoutError()
    candidates: list[float] = []
    if clocks.idle is not None:
        candidates.append(clocks.idle - (now - last_activity))
    if wall_deadline is not None:
        candidates.append(wall_deadline - now)
    if not candidates:
        return None
    return max(0.05, min(candidates))
