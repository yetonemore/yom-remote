"""In-memory run registry + optional SQLite persistence hooks.

Track B integration changes vs the GRK candidate:
- generation survives restarts: ``begin()`` seeds from the durable max
  generation supplied by the caller (C8 / CLD H1);
- late events after a terminal milestone are dropped at the registry, not
  persisted (QDR parity, DSVP M5);
- per-chunk write amplification gone: ephemeral activity updates the RAM
  snapshot + evidence clock only; the durable row is refreshed on a bounded
  cadence and always on milestones/terminal/attach (B7);
- every payload string is sanitized at construction and raw tool input dicts
  are never persisted (C7 / CLD B3);
- per-session capability manifest is owned by the run snapshot (C2).
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from dataclasses import dataclass, field, replace as _replace
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Protocol

from agent_bridge.runtime.capabilities import capabilities_for_run
from agent_bridge.runtime.event import RuntimeEvent
from agent_bridge.runtime.reducer import RunSnapshot, apply_event
from agent_bridge.runtime.sanitize import sanitize_line
from agent_bridge.runtime.tail import BoundedNativeTail
from agent_bridge.runtime.types import (
    MILESTONE_KINDS,
    TERMINAL_STATES,
    EventKind,
    SemanticState,
)

log = logging.getLogger("agent_bridge.runtime")

RING_SIZE = 64
# Keep this many milestones per run in RAM for reconnect replay.
PERSIST_EVENT_CAP = 200
# Bounded durable-row refresh cadence for ephemeral-only updates (B7).
UPSERT_CADENCE_S = 2.0
# Native-output milestone persistence cadence (rare, bounded snippets).
NATIVE_PERSIST_CADENCE_S = 5.0
# Payload keys that carry raw provider input — never persisted (C7).
_RAW_INPUT_KEYS = frozenset({"input", "rawInput", "raw_input", "arguments"})


def _latest_progress(live: "_LiveRun") -> str:
    """Collapsed working-instrument line: native tail, else last summary.

    Latest useful progress must be visible without opening Events.
    """
    lines = live.tail.lines()
    if lines:
        return str(lines[-1])[:240]
    summary = (live.snap.summary or "").strip()
    return summary[:240]


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class PersistHooks(Protocol):
    async def upsert_run(self, snap: RunSnapshot) -> None: ...
    async def append_event(self, event: RuntimeEvent) -> None: ...
    async def load_open_runs(self) -> list[RunSnapshot]: ...
    async def load_events(
        self, run_id: str, after_seq: int = 0, limit: int = RING_SIZE
    ) -> list[RuntimeEvent]: ...


PersistFn = Callable[[RunSnapshot, RuntimeEvent | None], Awaitable[None]]


@dataclass
class _LiveRun:
    snap: RunSnapshot
    events: deque[RuntimeEvent] = field(default_factory=lambda: deque(maxlen=RING_SIZE))
    tail: BoundedNativeTail = field(default_factory=BoundedNativeTail)
    dropped_before_seq: int = 0
    last_evidence_mono: float = 0.0
    last_upsert_mono: float = 0.0
    last_native_persist_mono: float = 0.0


class RuntimeSink:
    """Per-turn adapter callback. Generation-fenced; never raises to adapters."""

    def __init__(self, registry: RuntimeRegistry, conversation_id: str, generation: int):
        self.registry = registry
        self.conversation_id = conversation_id
        self.generation = generation

    def emit(
        self,
        kind: EventKind | str,
        summary: str = "",
        payload: dict[str, Any] | None = None,
        *,
        ephemeral: bool = False,
    ) -> RuntimeEvent | None:
        try:
            return self.registry.emit(
                self.conversation_id,
                kind,
                summary,
                payload or {},
                generation=self.generation,
                ephemeral=ephemeral,
            )
        except Exception:  # noqa: BLE001 — adapters must never die on telemetry
            log.exception("runtime emit failed")
            return None

    def note_output(self, text: str, stream: str = "stdout") -> None:
        try:
            self.registry.note_output(
                self.conversation_id, text, stream, generation=self.generation
            )
        except Exception:  # noqa: BLE001
            log.debug("runtime tail append failed", exc_info=True)

    def note_activity(self) -> None:
        try:
            self.registry.note_activity(
                self.conversation_id, generation=self.generation
            )
        except Exception:  # noqa: BLE001
            log.debug("runtime activity failed", exc_info=True)

    def note_handshake(self, handshake: dict[str, Any]) -> None:
        """C2: fold session-advertised capabilities into the manifest."""
        try:
            self.registry.update_handshake(
                self.conversation_id, handshake, generation=self.generation
            )
        except Exception:  # noqa: BLE001
            log.debug("runtime handshake update failed", exc_info=True)

    def set_execution_mode(self, kind: str, mode: str) -> None:
        """Move capability truth when the active transport changes."""
        try:
            self.registry.set_execution_mode(
                self.conversation_id, kind, mode, generation=self.generation
            )
        except Exception:  # noqa: BLE001
            log.debug("runtime execution-mode update failed", exc_info=True)


class RuntimeRegistry:
    """Host-owned execution identity. One open run per conversation."""

    def __init__(self, persist: PersistHooks | None = None) -> None:
        self._runs: dict[str, _LiveRun] = {}  # conversation_id -> live
        self._by_run: dict[str, str] = {}  # run_id -> conversation_id
        self._generations: dict[str, int] = {}
        self._persist = persist
        self._persist_tasks: set[asyncio.Task] = set()

    def current_generation(self, conversation_id: str) -> int:
        return self._generations.get(conversation_id, 0)

    def seed_generation(self, conversation_id: str, durable_max: int) -> None:
        """C8: never let a restart reset the generation counter. Callers
        supply the durable max generation before ``begin`` mints a new one."""
        try:
            durable_max = int(durable_max or 0)
        except (TypeError, ValueError):
            return
        if durable_max > self._generations.get(conversation_id, 0):
            self._generations[conversation_id] = durable_max

    def begin(
        self,
        conversation_id: str,
        *,
        run_id: str,
        kind: str = "",
        surface: str = "",
        mode: str = "",
        session_id: str = "",
        pid: int | None = None,
        pid_start: str = "",
        started_mono: float = 0.0,
        seed_generation: int = 0,
        identity: dict | None = None,
    ) -> tuple[RunSnapshot, RuntimeSink]:
        self.seed_generation(conversation_id, seed_generation)
        gen = self._generations.get(conversation_id, 0) + 1
        self._generations[conversation_id] = gen
        now = _now()
        snap = RunSnapshot(
            run_id=run_id,
            conversation_id=conversation_id,
            generation=gen,
            kind=kind,
            surface=surface or kind,
            mode=mode,
            session_id=session_id,
            pid=pid,
            pid_start=pid_start,
            semantic_state=SemanticState.STARTING,
            started_at=now,
            updated_at=now,
            last_evidence_at=now,
            # C2: verified mode table first; handshake upgrades later.
            capabilities=capabilities_for_run(kind, mode),
        )
        if isinstance(identity, dict):
            snap.extra["identity"] = dict(identity)
        live = _LiveRun(snap=snap, last_evidence_mono=started_mono)
        self._runs[conversation_id] = live
        self._by_run[run_id] = conversation_id
        born = self.emit(
            conversation_id,
            EventKind.PROCESS_BORN,
            "process starting",
            {
                "pid": pid,
                "pid_start": pid_start,
                "session_id": session_id,
                "mode": mode,
                "kind": kind,
            },
            generation=gen,
        )
        del born
        return snap, RuntimeSink(self, conversation_id, gen)

    def attach_pid(
        self,
        conversation_id: str,
        pid: int | None,
        pid_start: str = "",
        *,
        generation: int | None = None,
    ) -> None:
        live = self._runs.get(conversation_id)
        if live is None:
            return
        if generation is not None and live.snap.generation != generation:
            return
        if pid is not None:
            live.snap.pid = int(pid)
        if pid_start:
            live.snap.pid_start = pid_start
        self._schedule_persist(live.snap, None, force=True)

    def update_handshake(
        self,
        conversation_id: str,
        handshake: dict[str, Any],
        *,
        generation: int | None = None,
    ) -> None:
        from agent_bridge.runtime.capabilities import apply_handshake

        live = self._runs.get(conversation_id)
        if live is None:
            return
        if generation is not None and live.snap.generation != generation:
            return
        live.snap.capabilities = apply_handshake(
            live.snap.capabilities, handshake
        )
        advertised = handshake.get("capabilities")
        if isinstance(advertised, list):
            live.snap.extra["advertised_capabilities"] = [
                str(x)[:40] for x in advertised if isinstance(x, str)
            ][:16]
        sid = handshake.get("session_id")
        if isinstance(sid, str) and sid:
            live.snap.session_id = sid[:64]
        self._schedule_persist(live.snap, None, force=True)

    def set_execution_mode(
        self,
        conversation_id: str,
        kind: str,
        mode: str,
        *,
        generation: int | None = None,
    ) -> None:
        """Recompute capabilities for the path that is actually executing.

        A warm start can fail and fall back to headless.  Keeping the warm
        manifest in that case would promise structured progress the active
        path cannot deliver.
        """
        live = self._runs.get(conversation_id)
        if live is None:
            return
        if generation is not None and live.snap.generation != generation:
            return
        live.snap.kind = kind
        live.snap.mode = mode
        live.snap.capabilities = capabilities_for_run(kind, mode)
        live.snap.updated_at = _now()
        self._schedule_persist(live.snap, None, force=True)

    def emit(
        self,
        conversation_id: str,
        kind: EventKind | str,
        summary: str = "",
        payload: dict[str, Any] | None = None,
        *,
        generation: int | None = None,
        ephemeral: bool = False,
    ) -> RuntimeEvent | None:
        live = self._runs.get(conversation_id)
        if live is None:
            return None
        if generation is not None and live.snap.generation != generation:
            return None  # stale-generation fence
        original = kind
        if isinstance(kind, str):
            try:
                kind = EventKind(kind)
            except ValueError:
                # L4 fix: report the ORIGINAL unknown name, not MALFORMED.
                summary = summary or f"unknown event {original!r}"
                kind = EventKind.MALFORMED
        # Terminal stickiness enforced at the registry (DSVP M5 / QDR parity):
        # late events after a terminal milestone are dropped, never persisted.
        # Reconnect/replay markers are client overlays and remain allowed.
        if (
            live.snap.semantic_state in TERMINAL_STATES
            and kind not in (EventKind.RECONNECT, EventKind.REPLAY)
        ):
            return None
        live.snap.last_seq += 1
        event = RuntimeEvent(
            run_id=live.snap.run_id,
            generation=live.snap.generation,
            seq=live.snap.last_seq,
            ts=_now(),
            kind=kind,
            summary=sanitize_line(summary, max_len=240),
            payload=_bound_payload(payload or {}),
            ephemeral=ephemeral,
        )
        prev_open = live.snap.open
        live.snap = apply_event(live.snap, event)
        persist_event = (not ephemeral) and kind in MILESTONE_KINDS
        if persist_event:
            if len(live.events) == live.events.maxlen:
                dropped = live.events[0]
                live.dropped_before_seq = max(
                    live.dropped_before_seq, dropped.seq
                )
                live.snap.replay_truncated = True
            live.events.append(event)
            self._schedule_persist(live.snap, event, force=True)
            return event
        if kind in (EventKind.ASSISTANT_ACTIVITY, EventKind.THINKING):
            # B7: ephemeral chunks refresh the durable row on a bounded
            # cadence only — never one upsert+commit per text delta. The
            # transition into terminal always forces (checked via prev_open).
            force = not live.snap.open and prev_open
            self._schedule_persist(live.snap, None, force=force)
        return event

    def note_activity(
        self, conversation_id: str, *, generation: int | None = None, mono: float = 0.0
    ) -> None:
        live = self._runs.get(conversation_id)
        if live is None:
            return
        if generation is not None and live.snap.generation != generation:
            return
        live.last_evidence_mono = mono or live.last_evidence_mono
        live.snap.last_evidence_at = _now()

    def note_output(
        self,
        conversation_id: str,
        text: str,
        stream: str = "stdout",
        *,
        generation: int | None = None,
    ) -> None:
        live = self._runs.get(conversation_id)
        if live is None:
            return
        if generation is not None and live.snap.generation != generation:
            return
        stored = live.tail.append(text, stream)
        if stored:
            # Persist a rare, bounded native snippet — not every line (and
            # without reaching into tail internals, DSVP L3).
            now = time.monotonic()
            if now - live.last_native_persist_mono >= NATIVE_PERSIST_CADENCE_S:
                live.last_native_persist_mono = now
                self.emit(
                    conversation_id,
                    EventKind.NATIVE_OUTPUT,
                    stored[:160],
                    {"stream": stream},
                    generation=live.snap.generation,
                )

    def snapshot(self, conversation_id: str) -> RunSnapshot | None:
        live = self._runs.get(conversation_id)
        return live.snap if live else None

    def tail(self, conversation_id: str) -> BoundedNativeTail | None:
        live = self._runs.get(conversation_id)
        return live.tail if live else None

    def last_evidence_mono(self, conversation_id: str) -> float:
        live = self._runs.get(conversation_id)
        return live.last_evidence_mono if live else 0.0

    def has_open_run(self, conversation_id: str) -> bool:
        live = self._runs.get(conversation_id)
        return bool(live and live.snap.open)

    def get(self, conversation_id: str) -> _LiveRun | None:
        return self._runs.get(conversation_id)

    def current_run_identity(self, conversation_id: str) -> dict[str, Any]:
        """C3: explicit identity for Stop refusal responses."""
        live = self._runs.get(conversation_id)
        if live is None:
            return {"run_id": "", "generation": 0, "open": False}
        return {
            "run_id": live.snap.run_id,
            "generation": live.snap.generation,
            "open": live.snap.open,
        }

    def generation_matches(self, conversation_id: str, generation: int | None) -> bool:
        if generation is None:
            return True
        live = self._runs.get(conversation_id)
        if live is None:
            return False
        return live.snap.generation == int(generation)

    def replay(
        self,
        conversation_id: str,
        *,
        after_seq: int = 0,
        generation: int | None = None,
    ) -> dict[str, Any]:
        live = self._runs.get(conversation_id)
        if live is None:
            return {
                "run": None,
                "events": [],
                "truncated": False,
                "after_seq": after_seq,
            }
        if generation is not None and live.snap.generation != generation:
            # Stale fence: refuse with the CURRENT identity so the client can
            # re-fence (C3 acknowledgement semantics), never silent emptiness.
            return {
                "run": live.snap.as_dict(),
                "events": [],
                "truncated": True,
                "stale_generation": True,
                "current_generation": live.snap.generation,
                "current_run_id": live.snap.run_id,
                "after_seq": after_seq,
            }
        events = [e for e in live.events if e.seq > after_seq]
        truncated = live.dropped_before_seq > after_seq
        return {
            "run": live.snap.as_dict(),
            "events": [e.as_dict() for e in events],
            "tail": live.tail.as_dict(),
            "truncated": truncated,
            "after_seq": after_seq,
            "next_seq": live.snap.last_seq,
        }

    def view(
        self,
        conversation_id: str,
        *,
        elapsed_s: float | None = None,
        quiet_s: float | None = None,
    ) -> dict[str, Any] | None:
        live = self._runs.get(conversation_id)
        if live is None:
            return None
        data = live.snap.as_dict()
        data["elapsed_s"] = elapsed_s
        data["quiet_s"] = quiet_s
        data["events"] = [e.as_dict() for e in live.events][-12:]
        data["tail"] = live.tail.as_dict()
        data["progress"] = _latest_progress(live)
        return data

    def finish_if_open(
        self,
        conversation_id: str,
        kind: EventKind,
        summary: str,
        payload: dict[str, Any] | None = None,
        *,
        generation: int | None = None,
    ) -> None:
        live = self._runs.get(conversation_id)
        if live is None or not live.snap.open:
            return
        if generation is not None and live.snap.generation != generation:
            return
        self.emit(conversation_id, kind, summary, payload or {}, generation=generation)

    def interrupt_open_runs(self, *, orphan_possible: bool = True) -> list[RunSnapshot]:
        """Mark every in-memory open run interrupted (process shutdown)."""
        out: list[RunSnapshot] = []
        for cid, live in list(self._runs.items()):
            if not live.snap.open:
                continue
            self.emit(
                cid,
                EventKind.INTERRUPTED,
                "bridge lost authority; worker survival unknown",
                {"orphan_possible": orphan_possible},
                generation=live.snap.generation,
            )
            out.append(live.snap)
        return out

    async def drain_persists(self, timeout: float = 3.0) -> None:
        """Wait for outstanding persist tasks (shutdown hygiene)."""
        tasks = list(self._persist_tasks)
        if not tasks:
            return
        try:
            await asyncio.wait_for(
                asyncio.gather(*tasks, return_exceptions=True),
                timeout=timeout,
            )
        except asyncio.TimeoutError:
            pass

    def restore(self, snap: RunSnapshot, events: list[RuntimeEvent] | None = None) -> None:
        live = _LiveRun(snap=snap)
        if events:
            for ev in events[-RING_SIZE:]:
                live.events.append(ev)
            if events and events[0].seq > 1:
                live.dropped_before_seq = events[0].seq - 1
                snap.replay_truncated = True
        self._runs[snap.conversation_id] = live
        self._by_run[snap.run_id] = snap.conversation_id
        self._generations[snap.conversation_id] = max(
            self._generations.get(snap.conversation_id, 0), snap.generation
        )

    def _schedule_persist(
        self, snap: RunSnapshot, event: RuntimeEvent | None,
        *, force: bool = False,
    ) -> None:
        if self._persist is None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return

        live = self._runs.get(snap.conversation_id)
        now = time.monotonic()
        if (
            not force
            and event is None
            and live is not None
            and (now - live.last_upsert_mono) < UPSERT_CADENCE_S
        ):
            return  # B7 cadence: skip this ephemeral refresh
        if live is not None:
            live.last_upsert_mono = now

        # Snapshot the row state now so a later mutation cannot change what
        # this task writes (CLD M5 hygiene; terminal rows are also guarded on
        # the SQL side).
        frozen = _replace(snap)

        async def _go() -> None:
            try:
                await self._persist.upsert_run(frozen)
                if event is not None:
                    await self._persist.append_event(event)
            except Exception:  # noqa: BLE001
                log.debug("runtime persist failed", exc_info=True)

        task = loop.create_task(_go())
        self._persist_tasks.add(task)
        task.add_done_callback(self._persist_tasks.discard)


def _bound_payload(payload: dict[str, Any], *, limit: int = 16) -> dict[str, Any]:
    """Sanitize + bound a payload at construction time (C7).

    Raw provider input dicts (commands/headers/prompts) are dropped; strings
    are secret-redacted; sizes capped. A normalized ``telemetry`` object is
    allowed 24 keys so plan limits and the context window are not the keys
    that fall off the end. It still cannot carry a raw tool input.
    """
    out: dict[str, Any] = {}
    for key, val in list(payload.items())[:limit]:
        name = str(key)[:40]
        if key in _RAW_INPUT_KEYS and isinstance(val, dict):
            continue  # never persist raw tool inputs
        if isinstance(val, str):
            out[name] = sanitize_line(val, max_len=240)
        elif isinstance(val, (int, float, bool)) or val is None:
            out[name] = val
        elif isinstance(val, dict):
            nested = 24 if key == "telemetry" else 16
            out[name] = _bound_payload(val, limit=nested)
        elif isinstance(val, list):
            out[name] = [sanitize_line(str(x), max_len=80) for x in val[:8]]
        else:
            out[name] = sanitize_line(str(val), max_len=120)
    return out
