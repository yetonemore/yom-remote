"""Chat service — glue between store and runner, shared by web + Telegram.

Serializes turns per conversation so two channels can't run the same CLI
session concurrently. Routes warm-enabled profiles through the warm session
manager (persistent CLI process) and falls back to a headless turn on the
same CLI session when warm is unavailable, so context always carries.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import inspect
import json
import logging
import shutil
import threading
import time
import uuid
from collections import OrderedDict, defaultdict
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from agent_bridge.admissions import (
    AdmissionBusy,
    AdmissionLedger,
    drop_live_owner,
    note_live_owner,
)
from agent_bridge.config import BridgeConfig
from agent_bridge.instance_lock import acquire_data_dir_lock
from agent_bridge.events import TurnEventBus
from agent_bridge.models import (
    AgentProfile, Conversation, Message, Role, SessionReopen, TurnResult,
)
from agent_bridge.procs import (
    kill_process_tree,
    with_child_constraint,
    with_goose_model_pin,
)
from agent_bridge.room import (
    RoomTurnRefused,
    apply_room,
    prepend_room_card,
    refuse_if_room,
    room_card_text,
)
from agent_bridge.runner import (
    AgentRunner,
    user_visible_error,
    with_profile_instructions,
)
from agent_bridge.runtime import RuntimeRegistry, new_run_id
from agent_bridge.runtime.failures import as_failure_kind
from agent_bridge.runtime.types import EventKind, FailureKind
from agent_bridge.store import ConversationStore
from agent_bridge.surface_roster import build_run_identity
from agent_bridge.warm import WarmSessionManager, WarmUnavailable

log = logging.getLogger("agent_bridge.service")

# Task-local initial identity: admission reserves it before execution.
# Retries get their own run and a membership row on the same turn.
_ADMITTED_RUN_ID: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "agent_bridge_admitted_run_id", default=None
)
# Gateway message.post binds its scoped request key for the admit call only.
# A monkeypatched start_turn(cid, text) still sees it. Not used for /api/v1.
_GATEWAY_REQUEST: contextvars.ContextVar[tuple[str, str] | None] = (
    contextvars.ContextVar("agent_bridge_gateway_request", default=None)
)


def push_gateway_request(request_key: str, fingerprint: str):
    """Bind one gateway message.post to the next admission on this task."""
    return _GATEWAY_REQUEST.set((request_key, fingerprint))


def pop_gateway_request(token) -> None:
    _GATEWAY_REQUEST.reset(token)


class TurnBusyError(ValueError):
    """An ordinary asynchronous post cannot replace an admitted turn."""


TREE_STOP_DEGRADED_REASON = (
    "descendant cleanup could not be confirmed"
)


@dataclass
class StopOutcome:
    """Explicit C3 Stop response — refusal is visible and re-armable."""

    cancelled: bool
    reason: str = ""
    run_id: str = ""
    generation: int = 0
    degraded: bool = False

    def as_dict(self) -> dict:
        return {
            "cancelled": self.cancelled,
            "accepted": self.cancelled,
            "reason": self.reason,
            "run_id": self.run_id,
            "generation": self.generation,
            "degraded": self.degraded,
        }

# A failed CLI exit whose stderr mentions one of these usually means the CLI's
# own session store lost/corrupted the session — retry once with a fresh one.
_RESUME_ERROR_HINTS = ("session", "resume", "conversation")

# Lock map is pruned once it exceeds this many entries (C14).
_LOCK_PRUNE_THRESHOLD = 256
# BL-162: reopen must not hang a wedged aiosqlite handle forever.
_REOPEN_STORE_TIMEOUT_S = 2.0


def _accepted_kwargs(fn, **kwargs):
    """Drop kwargs a test-double / older callable does not accept."""
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return {}
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()):
        return kwargs
    return {k: v for k, v in kwargs.items() if k in sig.parameters}


class ChatService:
    def __init__(self, config: BridgeConfig, store: ConversationStore,
                 runner: AgentRunner):
        self.config = config
        self.store = store
        self.runner = runner
        # One owner id per service instance. Registered while this object
        # is alive so a startup sweep in the same process will not seal
        # its open receipts. A replacement process has an empty registry
        # and seals those rows as interrupted instead of adopting them.
        # The ledger uses the store's file, which tests sometimes open at a
        # path other than config.db_path.
        self.admissions = AdmissionLedger(
            store.db_path, uuid.uuid4().hex, lock=store._op_lock,
        )
        note_live_owner(self.admissions.owner_id)
        self.warm = WarmSessionManager(config)
        self.events = TurnEventBus()
        self.runtime = RuntimeRegistry(persist=store)
        self.warm.protect_check = self.runtime.has_open_run
        self._locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._headless_procs: dict[str, asyncio.subprocess.Process] = {}
        self._cancel_requested: set[str] = set()
        self.warm.cancel_check = (
            lambda conversation_id: conversation_id in self._cancel_requested
        )
        # C3 spawn-window Stops: conv_id -> watcher task retrying the kill
        # until the starting run exposes a handle (see _arm_pending_stop).
        self._pending_stops: dict[str, asyncio.Task] = {}
        # Background web turns (BL-025): conv_id -> running asyncio.Task.
        self._active_turns: dict[str, asyncio.Task] = {}
        # Admission only: never hold this lock while a worker turn runs.
        # The runtime lock separately serializes explicit BTW continuations.
        self._admission_lock = asyncio.Lock()
        # In-process mirror of the initial run id. Durable truth is
        # AdmissionLedger; this map dies with the process.
        self._admitted_runs: OrderedDict[int, str] = OrderedDict()
        # BL-065: monotonic start of the in-flight turn per conversation, so
        # the UI can say HOW LONG a silent turn has run (and when to stop it).
        self._turn_started: dict[str, float] = {}
        # Last meaningful/native evidence (any progress line) per in-flight turn.
        self._turn_activity: dict[str, float] = {}
        # Issue #26: loop/db snapshot readable from a threadpool /health.
        # Loop liveness is a callback on the serving asyncio loop, never a
        # beat recorded by the /health worker thread itself.
        self._avail_lock = threading.Lock()
        now = time.monotonic()
        self._last_loop_beat = now
        self._last_db_ok = True
        self._last_db_check = now
        self._serving_loop: asyncio.AbstractEventLoop | None = None
        # I-18: daemon thread, not the serving loop and not the anyio pool.
        self._loop_lag_stop: threading.Event | None = None
        self._loop_lag_thread: threading.Thread | None = None
        self._loop_lag_seq = 0
        # Gateway uplink, set when the uplink starts. None in tests and standalone.
        self.uplink = None
        self._notify_tasks: set[asyncio.Task] = set()

    def attach_uplink(self, uplink) -> None:
        """Called by GatewayUplink so a finished turn can emit one event."""
        self.uplink = uplink

    async def start(self) -> int:
        """Take the data-dir lock, then seal receipts left by a dead process.

        Call once before any admission. ``interrupted`` is not rerun and
        does not block a new post. A second call in this process keeps the
        same lock and seals nothing new. A second process raises
        ``BridgeAlreadyRunning`` before it can sweep.
        """
        acquire_data_dir_lock(self.config.data_dir)
        sealed = await self.admissions.interrupt_dead_owners()
        if sealed:
            log.warning(
                "sealed %d open receipt(s) interrupted (owner_restarted)",
                sealed,
            )
        return sealed

    def allowlisted_cwd(self, cwd: str) -> str:
        """BL-103: return a normalized absolute cwd if it is allowlisted.

        Allowed when (a) equal to any enabled agent profile.cwd, or (b) equal
        to / under any config workspace_root. Empty input → empty (profile
        default). Raises ValueError on anything else — never free-text paths.
        """
        raw = (cwd or "").strip()
        if not raw:
            return ""
        try:
            target = Path(raw).expanduser().resolve()
        except OSError as exc:
            raise ValueError(f"Invalid folder: {exc}") from exc
        if not target.is_dir():
            raise ValueError(f"Folder does not exist: {raw}")
        target_s = str(target)
        allowed: list[Path] = []
        for a in self.config.enabled_agents():
            if a.cwd:
                try:
                    allowed.append(Path(a.cwd).expanduser().resolve())
                except OSError:
                    continue
        for root in self.config.workspace_roots or []:
            try:
                allowed.append(Path(root).expanduser().resolve())
            except OSError:
                continue
        for base in allowed:
            if target == base or base in target.parents:
                return target_s
        raise ValueError(
            "Folder is outside the allowlisted workspace roots — "
            "refusing free-text path (Red Lines v2)."
        )

    def profile_for_conversation(
        self, profile: AgentProfile, conv: Conversation
    ) -> AgentProfile:
        """Apply optional per-conversation cwd override (BL-103)."""
        override = (conv.cwd or "").strip()
        if not override or override == (profile.cwd or "").strip():
            return profile
        return replace(profile, cwd=override)

    async def start_conversation(
        self, agent_id: str, channel: str, title: str = "", cwd: str = ""
    ) -> Conversation:
        if self.config.agent(agent_id) is None:
            raise ValueError(f"Unknown agent: {agent_id!r}")
        safe_cwd = self.allowlisted_cwd(cwd) if (cwd or "").strip() else ""
        profile = self.config.agent(agent_id)
        if safe_cwd and profile and profile.cwd:
            try:
                if Path(safe_cwd).resolve() == Path(profile.cwd).expanduser().resolve():
                    safe_cwd = ""
            except OSError:
                pass
        return await self.store.create_conversation(
            agent_id, channel, title, cwd=safe_cwd
        )

    async def attach_session(
        self, agent_id: str, session_id: str, channel: str, title: str = ""
    ) -> Conversation:
        """Bind a bridge conversation to a CLI session started outside the
        bridge (BL-027). Idempotent: re-attaching the same sid opens the
        existing conversation — two conversations on one sid would race
        concurrent `--resume` turns on separate locks.

        Runtime needs nothing else: the next send() resumes via warm
        `session/load` (grok ACP) / `--resume` (stream-json / headless).
        """
        if self.config.agent(agent_id) is None:
            raise ValueError(f"Unknown agent: {agent_id!r}")
        if not session_id.strip():
            raise ValueError("session_id is required")
        session_id = session_id.strip()

        existing = await self.store.find_by_agent_session(agent_id, session_id)
        if existing is not None:
            return existing

        conv = await self.store.create_conversation(
            agent_id, channel,
            title=title or f"Machine session {session_id[:8]}…",
            agent_session_id=session_id,
        )
        await self.store.add_message(
            conv.id, Role.SYSTEM.value,
            f"Attached to existing {agent_id} session {session_id[:8]}… — "
            "earlier turns live in the CLI's own store.",
        )
        return conv

    async def _check_rate_limit(self, conversation_id: str) -> str | None:
        """BL-011: return an error message if the conversation is rate-limited."""
        max_turns = self.config.rate_limit_max_turns
        if max_turns <= 0:
            return None
        window = self.config.rate_limit_window_s
        since = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        # Subtract window seconds from now
        from datetime import timedelta
        cutoff = (datetime.now(timezone.utc) - timedelta(seconds=window)).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        count = await self.store.count_recent_turns(conversation_id, cutoff)
        if count >= max_turns:
            return f"Rate limit: {max_turns} turns per {window:.0f}s exceeded"
        return None

    async def send(self, conversation_id: str, text: str) -> TurnResult:
        """One user turn: persist message, run the CLI, persist the reply."""
        conv = await self.store.get_conversation(conversation_id)
        if conv is None:
            return TurnResult(ok=False, reply="", error="Conversation not found")
        profile = self.config.agent(conv.agent_id)
        if profile is None:
            return TurnResult(
                ok=False, reply="", error=f"Agent {conv.agent_id!r} not configured"
            )

        self._prune_locks()
        async with self._locks[conversation_id]:
            # Re-read under the lock: a concurrent turn on this conversation may
            # have advanced the CLI session id / title since the pre-check read
            # (audit AB-2). Using the stale snapshot would start a fresh CLI
            # session and fragment continuity — exactly what the lock prevents.
            conv = await self.store.get_conversation(conversation_id)
            if conv is None:
                return TurnResult(ok=False, reply="", error="Conversation not found")
            profile = self.config.agent(conv.agent_id)
            if profile is None:
                return TurnResult(
                    ok=False, reply="",
                    error=f"Agent {conv.agent_id!r} not configured",
                )
            profile = self.profile_for_conversation(profile, conv)

            # BL-011 / GOOSE audit M-2: the authoritative rate-limit check
            # runs INSIDE the lock — a pre-lock check lets two concurrent
            # sends both pass, then serialize here (TOCTOU).
            rate_err = await self._check_rate_limit(conversation_id)
            if rate_err:
                return TurnResult(ok=False, reply="", error=rate_err)

            # Same receipt path as an async post. The conv lock keeps
            # Telegram / synchronous sends sequential for this owner.
            turn_id = new_run_id()
            try:
                await self.admissions.reserve(
                    conversation_id, text, turn_id=turn_id
                )
            except AdmissionBusy as exc:
                return TurnResult(ok=False, reply="", error=str(exc))
            token = _ADMITTED_RUN_ID.set(turn_id)
            try:
                result = await self._finish_turn(
                    conversation_id, profile, text, conv
                )
            finally:
                _ADMITTED_RUN_ID.reset(token)
        return result

    async def start_turn(
        self, conversation_id: str, text: str, *, allow_queue: bool = False,
        room: bool = False,
    ) -> Optional[Message]:
        """Async turn (BL-025): persist the user message NOW, run the agent
        turn in a background task, return immediately.

        The web channel must never hold an HTTP request open for a whole CLI
        turn — a phone locking its screen mid-turn would lose the reply even
        though SQLite has it. Returns the stored user message, or None when
        the conversation/agent is unknown (caller redirects home).
        """
        async with self._admission_lock:
            # Same gateway key replays the stored message and does not start
            # another task, even when this conversation already has a turn.
            replay = await self._replay_gateway_admission(conversation_id)
            if replay is not None:
                return replay
            if self.turn_running(conversation_id) and not allow_queue:
                raise TurnBusyError("conversation already has an active turn")
            return await self._admit_turn(
                conversation_id, text, allow_queue=allow_queue, room=room
            )

    async def _replay_gateway_admission(
        self, conversation_id: str
    ) -> Optional[Message]:
        """Return the stored message for a repeated gateway key, or None.

        Fingerprint mismatches raise ReceiptConflict. No task is started.
        """
        from agent_bridge.admissions import ReceiptConflict

        bound = _GATEWAY_REQUEST.get()
        if not bound:
            return None
        request_key, fingerprint = bound
        existing = await self.admissions.get_by_request_key(request_key)
        if existing is None:
            return None
        if (
            existing["fingerprint"] != fingerprint
            or existing["conversation_id"] != conversation_id
        ):
            raise ReceiptConflict("request_id reused with different payload")
        msg = await self.store.get_message(existing["message_id"])
        if msg is None:
            return None
        self._remember_admitted(msg.id, existing["turn_id"])
        return msg

    async def _admit_turn(
        self, conversation_id: str, text: str, *, allow_queue: bool = False,
        room: bool = False,
    ) -> Optional[Message]:
        """Caller holds the short admission lock until task registration."""
        conv = await self.store.get_conversation(conversation_id)
        if conv is None:
            return None
        profile = self.config.agent(conv.agent_id)
        if profile is None:
            return None
        profile = self.profile_for_conversation(profile, conv)
        if room:
            # Before any message or task. A refused room turn starts nothing.
            await refuse_if_room(self, conversation_id)
            profile = apply_room(profile, self.config.room)
        # BL-011: fast-path rate limit check for instant UI feedback. On
        # failure, store the user message plus a system error so the UI shows
        # what happened, but skip the agent turn. The authoritative re-check
        # happens inside the lock in _background_turn (GOOSE audit M-2).
        # No receipt: a rate-limited post is not an admitted run.
        rate_err = await self._check_rate_limit(conversation_id)
        if rate_err:
            msg = await self.store.add_message(conversation_id, Role.USER.value, text)
            await self.store.add_message(conversation_id, Role.SYSTEM.value, rate_err)
            return msg

        bound = _GATEWAY_REQUEST.get()
        request_key = fingerprint = None
        if bound:
            request_key, fingerprint = bound
        turn_id = new_run_id()
        receipt, created = await self.admissions.reserve(
            conversation_id,
            text,
            turn_id=turn_id,
            request_key=request_key,
            fingerprint=fingerprint or "",
            allow_queue=allow_queue,
        )
        msg = await self.store.get_message(receipt["message_id"])
        if msg is None:
            return None
        self._remember_admitted(msg.id, receipt["turn_id"])
        if not created:
            return msg
        context = contextvars.copy_context()
        context.run(_ADMITTED_RUN_ID.set, receipt["turn_id"])
        task = asyncio.create_task(
            self._background_turn(conversation_id, profile, text), context=context
        )
        self._active_turns[conversation_id] = task
        task.add_done_callback(
            lambda t, cid=conversation_id: self._on_turn_done(cid, t)
        )
        return msg

    def _remember_admitted(self, message_id: int, run_id: str) -> None:
        self._admitted_runs[message_id] = run_id
        self._admitted_runs.move_to_end(message_id)
        if len(self._admitted_runs) > 256:
            self._admitted_runs.popitem(last=False)

    def admitted_run_id(self, message_id: int) -> str | None:
        """Exact initial run reserved for a recent asynchronous admission."""
        return self._admitted_runs.get(message_id)

    def turn_running(self, conversation_id: str) -> bool:
        """True while a turn is in flight for this conversation — covers both
        web background tasks and Telegram turns (which hold the conv lock)."""
        task = self._active_turns.get(conversation_id)
        if task is not None and not task.done():
            return True
        lock = self._locks.get(conversation_id)
        return bool(lock is not None and lock.locked())

    def note_loop_beat(self) -> None:
        """Record that the serving event loop still scheduled work."""
        with self._avail_lock:
            self._last_loop_beat = time.monotonic()

    def note_db_ok(self, ok: bool) -> None:
        with self._avail_lock:
            self._last_db_ok = bool(ok)
            self._last_db_check = time.monotonic()

    def bind_serving_loop(
        self, loop: asyncio.AbstractEventLoop | None
    ) -> None:
        """Remember the FastAPI event loop so /health can ping it from a thread."""
        self._stop_loop_lag_watch()
        self._serving_loop = loop
        if loop is not None:
            self.note_loop_beat()
            if self._loop_lag_enabled():
                self._start_loop_lag_watch(loop)

    def _loop_lag_enabled(self) -> bool:
        return bool(getattr(self.config, "loop_lag_dump", True))

    def _loop_lag_threshold_s(self) -> float:
        try:
            value = float(getattr(self.config, "loop_lag_threshold_s", 3.0))
        except (TypeError, ValueError):
            value = 3.0
        return value if value > 0 else 3.0

    def _loop_lag_dir(self) -> Path:
        data = Path(getattr(self.config, "data_dir", "data"))
        return data.resolve().parent / "logs"

    def _start_loop_lag_watch(self, loop) -> None:
        stop = threading.Event()
        thread = threading.Thread(
            target=self._loop_lag_watch,
            args=(loop, stop),
            name="loop-lag-watch",
            daemon=True,
        )
        self._loop_lag_stop = stop
        self._loop_lag_thread = thread
        thread.start()

    def _stop_loop_lag_watch(self) -> None:
        stop = self._loop_lag_stop
        thread = self._loop_lag_thread
        if stop is not None:
            stop.set()
        if (
            thread is not None
            and thread.is_alive()
            and thread is not threading.current_thread()
        ):
            thread.join(timeout=2.0)
        self._loop_lag_thread = None
        self._loop_lag_stop = None

    def _loop_lag_watch(self, loop, stop: threading.Event) -> None:
        """Every 1s, ask the serving loop to beat. Dump stacks if it is late.

        The beat callback only records arrival. ``faulthandler`` runs on
        this daemon thread so a stuck serving loop can still be snapped.
        One file per stall; a beat that arrives within the threshold arms
        the next stall.
        """
        threshold = self._loop_lag_threshold_s()
        pending: list[float] = []
        lock = threading.Lock()
        dumped = False

        def _beat(scheduled: float) -> None:
            nonlocal dumped
            with lock:
                try:
                    pending.remove(scheduled)
                except ValueError:
                    pass
                now = time.monotonic()
                if not pending or (now - min(pending)) <= threshold:
                    dumped = False

        while not stop.is_set():
            closed = getattr(loop, "is_closed", None)
            try:
                if callable(closed) and closed():
                    return
            except Exception:
                log.exception("loop-lag is_closed failed")
                return
            scheduled = time.monotonic()
            arm = False
            with lock:
                if len(pending) < 30:
                    pending.append(scheduled)
                    arm = True
            if arm:
                try:
                    loop.call_soon_threadsafe(lambda s=scheduled: _beat(s))
                except RuntimeError:
                    return
                except Exception:
                    log.exception("loop-lag beat schedule failed")
                    return
            if stop.wait(1.0):
                return
            late = 0.0
            should_dump = False
            with lock:
                if pending:
                    late = time.monotonic() - min(pending)
                    if late > threshold and not dumped:
                        should_dump = True
            if should_dump:
                try:
                    self._dump_loop_lag(late)
                except Exception:
                    log.exception("loop-lag dump failed")
                with lock:
                    dumped = True

    def _dump_loop_lag(self, late_s: float) -> Path:
        import faulthandler

        log_dir = self._loop_lag_dir()
        log_dir.mkdir(parents=True, exist_ok=True)
        self._loop_lag_seq += 1
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        path = log_dir / f"loop-lag-{stamp}.log"
        if path.exists():
            path = log_dir / f"loop-lag-{stamp}-{self._loop_lag_seq}.log"
        with path.open("w", encoding="utf-8") as handle:
            handle.write(
                f"loop lag {float(late_s):.3f}s "
                f"threshold {self._loop_lag_threshold_s():.3f}s\n"
            )
            faulthandler.dump_traceback(handle, all_threads=True)
        self._prune_loop_lag_files(log_dir)
        return path

    def _prune_loop_lag_files(self, log_dir: Path, keep: int = 50) -> None:
        files = list(log_dir.glob("loop-lag-*.log"))
        files.sort(key=lambda item: (item.stat().st_mtime, item.name))
        extra = files[:-keep] if len(files) > keep else []
        for old in extra:
            try:
                old.unlink()
            except OSError:
                log.debug("loop-lag prune failed for %s", old, exc_info=True)

    def probe_loop_alive_sync(self, timeout_s: float = 0.5) -> bool:
        """True when the serving asyncio loop can still run a callback.

        ``/health`` is a sync Starlette handler and runs in a worker thread.
        Recording a beat on that thread would manufacture main-loop health
        while the event loop is hung. This asks the loop to beat itself.
        """
        loop = self._serving_loop
        if loop is None or loop.is_closed():
            # Unit tests / pre-lifespan: no loop to hang. Idle is not offline.
            return True
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is loop:
            # Already on the serving loop — it is alive by definition.
            self.note_loop_beat()
            return True
        done = threading.Event()

        def _on_loop() -> None:
            self.note_loop_beat()
            done.set()

        try:
            loop.call_soon_threadsafe(_on_loop)
        except RuntimeError:
            return False
        return done.wait(timeout=max(0.05, float(timeout_s)))

    def availability_snapshot(
        self, *, now: float | None = None, loop_stale_s: float = 60.0
    ) -> dict:
        """HOST_ONLINE vs BRIDGE_DEGRADED without implying the laptop is down.

        The process producing this snapshot is the host; ``host_online`` is
        therefore True. ``bridge`` is ``degraded`` when SQLite last failed.
        Loop liveness is a live probe in ``probe_health_sync``, not inferred
        from idle quiet. Callers must not map either to "machine offline".
        Turn errors stay on the conversation, not in this snapshot.
        """
        t = time.monotonic() if now is None else now
        with self._avail_lock:
            beat = self._last_loop_beat
            db_ok = self._last_db_ok
        loop_fresh = (t - beat) <= loop_stale_s
        bridge = "ok" if db_ok else "degraded"
        return {
            "host_online": True,
            "db_ok": db_ok,
            "loop_fresh": loop_fresh,
            "bridge": bridge,
            "ok": db_ok,
        }

    def probe_health_sync(self, timeout_s: float = 1.0) -> dict:
        """Isolated health: separate SQLite connection, no asyncio await.

        Does not call ``note_loop_beat`` on the caller thread.
        """
        db_ok = self.store.probe_db_sync(timeout_s=timeout_s)
        self.note_db_ok(db_ok)
        loop_ok = self.probe_loop_alive_sync(
            timeout_s=min(float(timeout_s), 0.5)
        )
        snap = self.availability_snapshot()
        snap["db_ok"] = db_ok
        snap["loop_ok"] = loop_ok
        snap["loop_fresh"] = loop_ok
        snap["host_online"] = True
        if db_ok and loop_ok:
            snap["bridge"] = "ok"
            snap["ok"] = True
        else:
            snap["bridge"] = "degraded"
            snap["ok"] = False
        return snap

    async def reopen_session(
        self,
        conversation_id: str,
        *,
        timeout_s: float | None = None,
    ) -> SessionReopen:
        """Load an existing conversation without starting or retrying a turn.

        BL-162: reopen/resume must not replay the last prompt. Missing chat
        is Back; a wedged store is Retry+Back with host still online.
        """
        snap = self.availability_snapshot()
        if not snap["db_ok"]:
            return SessionReopen(
                ok=False, reason="unavailable", retry=True, back=True,
                replayed=False,
            )
        limit = (
            _REOPEN_STORE_TIMEOUT_S if timeout_s is None else float(timeout_s)
        )
        try:
            conv = await asyncio.wait_for(
                self.store.get_conversation(conversation_id),
                timeout=max(0.05, limit),
            )
        except asyncio.TimeoutError:
            # This request could not finish; do not stamp db_ok False — a
            # slow lock is not proof the isolated health ping would fail.
            return SessionReopen(
                ok=False, reason="unavailable", retry=True, back=True,
                replayed=False,
            )
        except Exception:  # noqa: BLE001 — reopen must stay truthful
            self.note_db_ok(False)
            return SessionReopen(
                ok=False, reason="unavailable", retry=True, back=True,
                replayed=False,
            )
        if conv is None:
            return SessionReopen(
                ok=False, reason="not_found", retry=False, back=True,
                replayed=False,
            )
        self.note_db_ok(True)
        self.note_loop_beat()
        return SessionReopen(
            ok=True, conversation=conv, replayed=False,
        )

    def busy_count(self) -> int:
        """Number of conversations with a turn in flight (health probe)."""
        running = {
            cid for cid, t in self._active_turns.items() if not t.done()
        }
        running.update(
            cid for cid, lock in self._locks.items() if lock.locked()
        )
        return len(running)

    def turn_elapsed(self, conversation_id: str) -> float | None:
        """Seconds the current turn has been running, or None when idle.

        BL-065: a silent turn must not look identical to a working one
        forever — the poll shows elapsed time and, past a threshold, an
        honest "taking longer than usual" with a pointer at Stop.
        """
        started = self._turn_started.get(conversation_id)
        if started is None:
            return None
        return time.monotonic() - started

    def turn_quiet_for(self, conversation_id: str) -> float | None:
        """Seconds since last CLI progress on this turn, or None when idle.

        BL-138 / issue #25: the phone can show "quiet for Ns" / alive_quiet
        while a healthy native turn is silent. Silence is visibility, not a
        kill.
        """
        if conversation_id not in self._turn_started:
            return None
        last = self._turn_activity.get(conversation_id)
        if last is None:
            # Turn started but no stdout yet — quiet since start.
            started = self._turn_started[conversation_id]
            return time.monotonic() - started
        return time.monotonic() - last

    def _mark_turn_activity(self, conversation_id: str) -> None:
        now = time.monotonic()
        self._turn_activity[conversation_id] = now
        self.runtime.note_activity(conversation_id, mono=now)
        self.note_loop_beat()

    def turn_view(self, conversation_id: str) -> dict | None:
        """Collapsed + expanded working-instrument payload."""
        if not self.turn_running(conversation_id):
            return None
        view = self.runtime.view(
            conversation_id,
            elapsed_s=self.turn_elapsed(conversation_id),
            quiet_s=self.turn_quiet_for(conversation_id),
        )
        if view is not None:
            return view
        return {
            "semantic_state": "starting",
            "state_label": "Starting",
            "generation": self.runtime.current_generation(conversation_id),
            "elapsed_s": self.turn_elapsed(conversation_id),
            "quiet_s": self.turn_quiet_for(conversation_id),
            "tool_name": "",
            "tool_target": "",
            "wait_kind": "",
            "wait_detail": "",
            "events": [],
            "tail": {"lines": [], "dropped": 0, "truncated": False},
            "progress": "",
            "capabilities": self.capabilities_for(conversation_id),
            "open": True,
        }

    def current_generation(self, conversation_id: str) -> int:
        return self.runtime.current_generation(conversation_id)

    def capabilities_for(
        self, conversation_id: str, profile: AgentProfile | None = None
    ) -> dict:
        """C2: capability truth for this conversation right now.

        Live run manifest wins; otherwise the verified mode table for the
        profile; otherwise everything stays false.
        """
        from agent_bridge.runtime.capabilities import (
            capabilities_for_run,
            default_capabilities,
            project,
        )

        snap = self.runtime.snapshot(conversation_id)
        if snap is not None and snap.open and snap.capabilities:
            return project(snap.capabilities)
        if profile is None:
            return default_capabilities()
        mode = (
            "warm"
            if (profile.warm and self.warm.supports(profile))
            else "headless"
        )
        return capabilities_for_run(profile.kind, mode)

    async def durable_run_view(
        self,
        conversation_id: str,
        *,
        after_seq: int = 0,
        generation: int | None = None,
        limit: int = 64,
    ) -> dict | None:
        """B6: replay the LAST DURABLE run from SQLite.

        This is the reconnect-after-restart path: the RAM ring is gone, but
        the milestone journal reconstructs the terminal truth (interrupted /
        completed / failed) with after_seq paging and truncation signals.
        """
        snap = await self.store.get_latest_runtime_run(conversation_id)
        if snap is None:
            return None
        if generation is not None and snap.generation != int(generation):
            return {
                "run": snap.as_dict(),
                "events": [],
                "truncated": True,
                "stale_generation": True,
                "current_generation": snap.generation,
                "current_run_id": snap.run_id,
                "after_seq": after_seq,
                "durable": True,
            }
        events = await self.store.load_runtime_events(
            snap.run_id, after_seq, limit
        )
        truncated = False
        if after_seq > 0:
            truncated = await self.store.has_runtime_events_before(
                snap.run_id, after_seq
            )
        return {
            "run": snap.as_dict(),
            "events": [e.as_dict() for e in events],
            "truncated": truncated,
            "after_seq": after_seq,
            "next_seq": events[-1].seq if events else after_seq,
            "durable": True,
        }

    async def _background_turn(
        self, conversation_id: str, profile, text: str
    ) -> TurnResult:
        self._prune_locks()
        async with self._locks[conversation_id]:
            conv = await self.store.get_conversation(conversation_id)
            if conv is None:
                return TurnResult(ok=False, reply="", error="Conversation not found")
            # GOOSE audit M-2: authoritative rate-limit check under the lock —
            # two racing sends must not both slip past the start_turn pre-check.
            rate_err = await self._check_rate_limit(conversation_id)
            if rate_err:
                await self.store.add_message(
                    conversation_id, Role.SYSTEM.value, f"error: {rate_err}"
                )
                return TurnResult(ok=False, reply="", error=rate_err)
            try:
                return await self._finish_turn(conversation_id, profile, text, conv)
            except Exception as exc:  # noqa: BLE001 — nothing above us to render it
                # An unexpected crash must still leave a visible bubble, or the
                # phone poller would just stop with no explanation.
                log.exception("background turn crashed for %s", conversation_id)
                shown = user_visible_error(f"internal failure — {exc}")
                crash_run = (
                    self.runtime.current_run_identity(conversation_id).get(
                        "run_id"
                    )
                    or ""
                )
                await self.store.add_message(
                    conversation_id, Role.SYSTEM.value,
                    f"error: {shown}",
                    run_id=crash_run,
                )
                # Terminal receipt follows the durable error bubble.
                await self._seal_receipt("failed", crash_run)
                return TurnResult(ok=False, reply="", error=shown)

    def _on_turn_done(self, conversation_id: str, task: asyncio.Task) -> None:
        if self._active_turns.get(conversation_id) is task:
            del self._active_turns[conversation_id]
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:  # _background_turn swallows its own errors
            log.error("turn task for %s died: %s", conversation_id, exc)

    async def _finish_turn(
        self, conversation_id: str, profile, text: str, conv: Conversation
    ) -> TurnResult:
        """Run the CLI turn and persist its outcome. Caller holds the conv lock
        and has already stored the user message."""
        self._cancel_requested.discard(conversation_id)
        started = time.monotonic()
        started_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        # BL-065: expose elapsed while ANY part of the turn runs — including
        # the resume-recovery retry below.
        self._turn_started[conversation_id] = started
        self._turn_activity[conversation_id] = started
        try:
            return await self._run_and_persist(
                conversation_id, profile, text, conv, started, started_at
            )
        finally:
            self._turn_started.pop(conversation_id, None)
            self._turn_activity.pop(conversation_id, None)

    async def _run_and_persist(
        self,
        conversation_id: str,
        profile,
        text: str,
        conv: Conversation,
        started: float,
        started_at: str,
    ) -> TurnResult:
        result = await self._run_turn(conversation_id, profile, text, conv)

        # Resume recovery (C7): a dead/corrupt CLI session would otherwise
        # brick the conversation until /new. Retry once from scratch.
        # Warm turns never reach here with exit_code set unless the CLI
        # itself reported the failure, so the same narrow rule applies.
        if (
            not result.ok
            and conv.agent_session_id
            and result.exit_code is not None
            and conversation_id not in self._cancel_requested
            and any(h in result.error.lower() for h in _RESUME_ERROR_HINTS)
        ):
            await self.store.add_message(
                conversation_id, Role.SYSTEM.value,
                "CLI session could not be resumed — starting a fresh one.",
            )
            # The retry must stay cancellable too (audit AB-29): register its
            # process like the primary headless path, or /stop is a no-op.
            # CLD M3: it also gets its OWN run record — a live worker with no
            # identity has no reaper protection and no visible truth.
            def _register_retry(proc) -> None:
                self._headless_procs[conversation_id] = proc

            def _on_retry_activity() -> None:
                self._mark_turn_activity(conversation_id)
                retry_sink.note_activity()

            # Membership commits before this run exists. A crash here leaves
            # the receipt open (reported unknown to any other instance).
            retry_run_id = new_run_id()
            await self._record_retry_membership(conversation_id, retry_run_id)
            _rsnap, retry_sink = self.runtime.begin(
                conversation_id,
                run_id=retry_run_id,
                kind=profile.kind,
                surface=profile.id,
                mode="headless",
                session_id="",
                started_mono=time.monotonic(),
                seed_generation=await self.store.max_runtime_generation(
                    conversation_id
                ),
                identity=build_run_identity(profile),
            )
            del _rsnap
            try:
                result = await self.runner.run_turn(
                    profile, text, "", on_proc=_register_retry,
                    **_accepted_kwargs(
                        self.runner.run_turn,
                        on_activity=_on_retry_activity,
                        sink=retry_sink,
                    ),
                )
            finally:
                self._headless_procs.pop(conversation_id, None)
            if conversation_id in self._cancel_requested and not result.ok:
                result.error = "Turn cancelled."
                if not result.failure_class:
                    from agent_bridge.runtime.failures import F
                    result.failure_class = F.CANCELLED
            self._finish_runtime(conversation_id, result, retry_sink)

        # A room CLI session must not become this conversation's resume id.
        if (
            not bool(getattr(profile, "room_turn", False))
            and result.agent_session_id
            and result.agent_session_id != conv.agent_session_id
        ):
            await self.store.set_agent_session(
                conversation_id, result.agent_session_id
            )

        # Link this exact run to the terminal bubble. Do not reconstruct
        # later via "latest run for conversation".
        run_id = (
            self.runtime.current_run_identity(conversation_id).get("run_id")
            or ""
        )
        if result.ok:
            # BL-068: persist the CLI-reported usage with the reply so the
            # bubble meta can show context fullness / output tokens.
            # Skip only when persist_then_reap already wrote this exact bubble
            # (incident #3 / issue #28). BTW can queue another user message
            # while a turn is in flight — do not use trailing-user as the
            # uniqueness check.
            payload = result.usage_payload()
            usage = json.dumps(payload) if payload else ""
            if not await self._already_persisted_terminal(
                conversation_id, Role.AGENT.value, result.reply, run_id=run_id
            ):
                await self.store.add_message(
                    conversation_id, Role.AGENT.value, result.reply,
                    usage_json=usage,
                    run_id=run_id,
                )
        else:
            # CANCELLED is an intentional operator action, not an error.
            # Persist a neutral note (no "error:" prefix) so the phone
            # renders it without error styling and without Retry (BL-029
            # keys off the "error:" prefix).  Genuine failures keep the
            # error: prefix → red bubble + Retry affordance.
            if as_failure_kind(result.failure_class) == FailureKind.CANCELLED:
                stopped = "Turn stopped."
                if not await self._already_persisted_terminal(
                    conversation_id, Role.SYSTEM.value, stopped, run_id=run_id
                ):
                    await self.store.add_message(
                        conversation_id, Role.SYSTEM.value, stopped,
                        run_id=run_id,
                    )
            else:
                if result.error:
                    result.error = user_visible_error(result.error)
                err_text = f"error: {result.error}"
                if not await self._already_persisted_terminal(
                    conversation_id, Role.SYSTEM.value, err_text, run_id=run_id
                ):
                    await self.store.add_message(
                        conversation_id, Role.SYSTEM.value, err_text,
                        run_id=run_id,
                    )
        # Receipt terminal state is written only after the bubble above is
        # durable. Do not infer it from the newest conversation row.
        if result.ok:
            terminal_state = "completed"
        elif as_failure_kind(result.failure_class) == FailureKind.CANCELLED:
            terminal_state = "cancelled"
        else:
            terminal_state = "failed"
        await self._seal_receipt(terminal_state, run_id)
        # SSE (BL-032): signal connected listeners that the turn is over.
        # The final rendered bubble arrives via the poll; this event tells
        # the client to close its EventSource and remove the live bubble.
        self.events.publish(conversation_id, "done", "")
        # BL-011: audit log — who/when/agent/duration for each turn.
        duration = time.monotonic() - started
        await self.store.log_turn(
            conversation_id, profile.id, conv.channel,
            started_at, duration, result.ok, result.error or "",
        )
        return result

    async def _already_persisted_terminal(
        self,
        conversation_id: str,
        role: str,
        content: str,
        run_id: str = "",
    ) -> bool:
        """True when this run already has its terminal bubble (#28).

        Dedupes by authoritative run identity so two successive turns with
        the same final text each keep one row, and persist-then-reap plus
        finish of the same run still write only once. A queued BTW user
        row after the first persist must not hide that run's terminal.
        """
        run_id = (run_id or "").strip()
        if run_id:
            return await self.store.has_terminal_for_run(
                conversation_id, run_id, role=role
            )
        recent = await self.store.list_messages(conversation_id, limit=1)
        last = recent[-1] if recent else None
        return (
            last is not None
            and last.role == role
            and last.content == content
        )

    async def _record_retry_membership(
        self, conversation_id: str, run_id: str
    ) -> None:
        turn_id = _ADMITTED_RUN_ID.get()
        if not turn_id:
            return
        await self.admissions.record_run(turn_id, run_id, conversation_id)

    async def _seal_receipt(self, state: str, run_id: str) -> None:
        turn_id = _ADMITTED_RUN_ID.get()
        if not turn_id:
            return
        await self.admissions.mark_terminal(turn_id, state, run_id or turn_id)

    async def _run_turn(
        self, conversation_id: str, profile, text: str, conv: Conversation
    ) -> TurnResult:
        """Warm turn when enabled/supported, else (or on warm failure) headless."""
        # BL-059: inject self-kill ban into the CLI prompt only — the stored
        # user bubble stays clean (user text already committed by start_turn).
        # Skip mock so hermetic tests keep exact reply text. getattr: some
        # test doubles only implement run_turn.
        mock_mode = bool(getattr(self.runner, "mock_mode", False))
        room_turn = bool(getattr(profile, "room_turn", False))
        agent_text = (
            with_child_constraint(text)
            if (not mock_mode and profile.kind != "mock")
            else text
        )
        # Standing card for this profile. Applied once, here, so warm and
        # headless see the same text. The stored user bubble stays raw.
        # Mock mode skips it so hermetic replies stay exact.
        # A room turn never loads the surface instruction file.
        if (
            not room_turn
            and not mock_mode
            and getattr(profile, "kind", "") != "mock"
        ):
            try:
                agent_text = with_profile_instructions(profile, agent_text)
            except (OSError, ValueError) as exc:
                # Fail the turn before any CLI starts. The stored user
                # bubble is already the raw text.
                return TurnResult(ok=False, reply="", error=str(exc))
        # Grok already receives the card as --system-prompt-override.
        if room_turn and not mock_mode and getattr(profile, "kind", "") != "grok":
            try:
                agent_text = prepend_room_card(
                    room_card_text(self.config.room), agent_text
                )
            except (OSError, ValueError, RoomTurnRefused) as exc:
                return TurnResult(ok=False, reply="", error=str(exc))
        # Pin the model so example prompts do not cause incorrect self-identification.
        if not mock_mode and profile.kind == "goose":
            agent_text = with_goose_model_pin(profile, agent_text)
        # Room mode is headless for this turn only, and never resumes.
        use_warm = (
            not room_turn
            and profile.warm
            and not mock_mode
            and profile.kind != "mock"
            and self.warm.supports(profile)
        )
        sid = "" if room_turn else conv.agent_session_id
        # C8: restart-safe identity — seed from the durable max generation so
        # counters never reset after a Bridge restart.
        seed_gen = await self.store.max_runtime_generation(conversation_id)
        # Membership was committed in reserve, before this task existed.
        # Publish the run before any further receipt I/O so Stop and the
        # turn view observe identity as soon as the task is in flight.
        admitted = _ADMITTED_RUN_ID.get()
        run_id = admitted or new_run_id()
        _snap, sink = self.runtime.begin(
            conversation_id,
            run_id=run_id,
            kind=profile.kind,
            surface=profile.id,
            mode="warm" if use_warm else "headless",
            session_id=sid,
            started_mono=time.monotonic(),
            seed_generation=seed_gen,
            identity=build_run_identity(profile),
        )
        del _snap
        if admitted:
            await self.admissions.mark_running(admitted)

        def _on_activity() -> None:
            self._mark_turn_activity(conversation_id)
            sink.note_activity()

        if use_warm:
            # SSE streaming (BL-032): publish chunks to connected listeners.
            def _on_chunk(txt: str) -> None:
                self.events.publish(conversation_id, "chunk", txt)

            try:
                result = await self.warm.run_turn(
                    conversation_id, profile, agent_text, conv.agent_session_id,
                    **_accepted_kwargs(
                        self.warm.run_turn,
                        on_chunk=_on_chunk,
                        on_activity=_on_activity,
                        sink=sink,
                    ),
                )
                self._finish_runtime(conversation_id, result, sink)
                return result
            except WarmUnavailable as exc:
                # Full detail (stderr tails, paths) goes to the log only; the
                # chat history gets a fixed short note (AB-24). The fallback
                # must reuse the sid the warm session last knew — the store
                # snapshot may predate it (AB-20).
                log.warning("warm turn failed for %s: %s", conversation_id, exc)
                sid = getattr(exc, "agent_session_id", "") or sid
                await self.store.add_message(
                    conversation_id, Role.SYSTEM.value,
                    "warm session unavailable — ran headless instead.",
                )
                # Capability truth follows the path actually executing.  The
                # warm handshake/path is gone; recompute every promise from
                # the real headless path (structured for Claude/Qoder,
                # opaque for Grok/Goose).
                sink.set_execution_mode(profile.kind, "headless")

        def _register(proc) -> None:
            self._headless_procs[conversation_id] = proc

        try:
            async def _flush_reply(reply: str) -> None:
                flush_run = (
                    self.runtime.current_run_identity(conversation_id).get(
                        "run_id"
                    )
                    or ""
                )
                await self.store.persist_assistant_if_unanswered(
                    conversation_id, reply, run_id=flush_run
                )

            result = await self.runner.run_turn(
                profile, agent_text, sid,
                **_accepted_kwargs(
                    self.runner.run_turn,
                    on_proc=_register,
                    on_activity=_on_activity,
                    sink=sink,
                    on_reply_ready=_flush_reply,
                ),
            )
        finally:
            self._headless_procs.pop(conversation_id, None)
        if conversation_id in self._cancel_requested and not result.ok:
            result.error = "Turn cancelled."
            from agent_bridge.runtime.failures import F
            result.failure_class = F.CANCELLED
        self._finish_runtime(conversation_id, result, sink)
        return result

    def _finish_runtime(self, conversation_id: str, result: TurnResult, sink) -> None:
        self._refresh_run_identity(conversation_id, result)
        snap = self.runtime.snapshot(conversation_id)
        run_id = snap.run_id if snap is not None else ""
        if result.ok:
            sink.emit(EventKind.COMPLETED, "completed")
            self._queue_turn_finished(conversation_id, run_id)
            return
        # C9: typed classification end-to-end — never scrape error text.
        cls = as_failure_kind(result.failure_class)
        if cls == FailureKind.NONE:
            # Structural fallback only (test doubles / older callables):
            # a nonzero exit is a worker exit; anything else adapter-level.
            cls = (
                FailureKind.WORKER_EXIT
                if result.exit_code not in (None, 0)
                else FailureKind.ADAPTER_FAILURE
            )
        if cls == FailureKind.CANCELLED:
            sink.emit(EventKind.CANCELLED, result.error or "cancelled")
            return
        sink.emit(
            EventKind.FAILED, result.error or "failed",
            {"failure_kind": cls.value, "exit_code": result.exit_code},
        )

    def _queue_turn_finished(self, conversation_id: str, run_id: str) -> None:
        """Schedule one turn_finished frame. The reply is never passed in.

        A cancelled turn does not call this. The flag default is off, and
        then this returns before any task exists.
        """
        if not getattr(self.config, "notify_uplink", False):
            return
        if not run_id or self.uplink is None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        task = loop.create_task(self._emit_turn_finished(conversation_id, run_id))
        self._notify_tasks.add(task)
        task.add_done_callback(self._notify_tasks.discard)

    async def _emit_turn_finished(self, conversation_id: str, run_id: str) -> None:
        from agent_bridge.notify_uplink import (
            chat_title_for_lock_screen,
            machine_id_for,
            turn_finished_event,
        )

        try:
            title = ""
            conv = await self.store.get_conversation(conversation_id)
            if conv is not None:
                first = await self._first_user_text(conversation_id)
                title = chat_title_for_lock_screen(conv.title, first)
            event = turn_finished_event(
                machine_id=machine_id_for(self.config),
                conversation_id=conversation_id,
                run_id=run_id,
                chat_title=title,
            )
            if event is None:
                return
            send = getattr(self.uplink, "send_notify_event", None)
            if send is None:
                return
            await send(event)
        except Exception:
            log.warning("notify uplink: turn_finished was not sent for %s", conversation_id)

    async def _first_user_text(self, conversation_id: str) -> str:
        cur = await self.store.db.execute(
            "SELECT content FROM messages WHERE conversation_id = ? AND role = ?"
            " ORDER BY id ASC LIMIT 1",
            (conversation_id, Role.USER.value),
        )
        row = await cur.fetchone()
        if row is None:
            return ""
        return str(row["content"] or "")

    def _refresh_run_identity(self, conversation_id: str, result: TurnResult) -> None:
        """Prefer the model the CLI reported. Keep the run's first timestamp."""
        snap = self.runtime.snapshot(conversation_id)
        if snap is None:
            return
        profile = self.config.agent(snap.surface) if snap.surface else None
        if profile is None:
            return
        reported = (getattr(result, "model_id", "") or "").strip()
        if not reported and getattr(profile, "kind", "") == "grok":
            sid = (
                getattr(result, "agent_session_id", "")
                or snap.session_id
                or ""
            ).strip()
            if sid:
                from agent_bridge.session_index import read_grok_model_id

                reported = (read_grok_model_id(sid) or "").strip()
        previous = snap.extra.get("identity") if isinstance(snap.extra, dict) else None
        ident = build_run_identity(profile, reported_model=reported, previous=previous)
        snap.extra["identity"] = ident
        log.info(
            "run identity conv=%s surface=%s model=%s source=%s",
            conversation_id,
            ident.get("surface_id"),
            ident.get("model_identifier"),
            ident.get("model_source"),
        )

    async def run_record_identity(
        self, conversation_id: str, run_id: str | None = None
    ) -> dict | None:
        """Harness fields for this run, from memory, else the stored row."""
        snap = self.runtime.snapshot(conversation_id)
        if snap is not None and (not run_id or snap.run_id == run_id):
            ident = snap.extra.get("identity") if isinstance(snap.extra, dict) else None
            if isinstance(ident, dict):
                return ident
        if run_id:
            stored = await self.store.get_runtime_run(run_id)
            if stored is not None and isinstance(stored.extra, dict):
                ident = stored.extra.get("identity")
                if isinstance(ident, dict):
                    return ident
        return None

    def _stoppable(self, conversation_id: str) -> bool:
        """True when a killable handle exists for this conversation."""
        sess = self.warm.sessions.get(conversation_id)
        if sess is not None and getattr(sess, "busy", False):
            return True
        proc = self._headless_procs.get(conversation_id)
        return proc is not None and proc.returncode is None

    def _handle_tree_stop_degraded(self, conversation_id: str) -> bool:
        proc = self._headless_procs.get(conversation_id)
        handle = getattr(proc, "_bridge_handle", None) if proc is not None else None
        if handle is not None and getattr(handle, "tree_stop_degraded", False):
            return True
        sess = self.warm.sessions.get(conversation_id)
        warm_handle = getattr(sess, "handle", None) if sess is not None else None
        return bool(
            warm_handle is not None
            and getattr(warm_handle, "tree_stop_degraded", False)
        )

    async def _do_cancel(self, conversation_id: str) -> tuple[bool, bool]:
        """Kill warm + headless trees. Returns (killed, tree_stop_degraded)."""
        killed = False
        if await self.warm.cancel(conversation_id):
            killed = True
        proc = self._headless_procs.get(conversation_id)
        if proc is not None and proc.returncode is None:
            self._cancel_requested.add(conversation_id)
            handle = getattr(proc, "_bridge_handle", None)
            if handle is not None:
                handle.terminate_tree()
            else:
                kill_process_tree(proc)  # BL-026 fallback
            killed = True
        degraded = killed and self._handle_tree_stop_degraded(conversation_id)
        if killed:
            if degraded:
                self.runtime.finish_if_open(
                    conversation_id,
                    EventKind.CANCELLED,
                    "operator stop; descendant cleanup could not be confirmed",
                    {"tree_stop_degraded": True, "orphan_possible": True},
                )
            else:
                self.runtime.finish_if_open(
                    conversation_id, EventKind.CANCELLED, "operator stop",
                )
        return killed, degraded

    async def stop_turn(
        self,
        conversation_id: str,
        *,
        run_id: str | None = None,
        generation: int | None = None,
    ) -> StopOutcome:
        """C3 Stop contract — same service path for the phone route and API.

        - no fence → stop the current run (compat / current-tab simplicity);
        - fence matching the current run → stop it;
        - known-stale fence → refuse WITHOUT touching the newer run, with an
          explicit reason + current identity so the UI can re-arm;
        - run identity not yet published (tiny begin window) → wait briefly
          for it; if it never appears, treat the request as stop-current.
        """
        # begin() publishes identity slightly before the headless proc
        # registers / the warm session goes busy. Let the spawn window settle
        # so the fence is judged against real identity and the kill has a
        # handle to act on. If the CLI is still booting when the window
        # expires, the stop is accepted and _arm_pending_stop finishes the
        # job when the handle appears (grok ~8s, codex up to ~2min).
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            # Identity is published at begin() *before* ProcessHost.spawn
            # returns. Waiting on run_id alone races the handle and yields
            # "nothing stoppable". Stay until a killable handle exists.
            if self._stoppable(conversation_id):
                break
            if not self.turn_running(conversation_id):
                break  # nothing starting either
            await asyncio.sleep(0.02)

        identity = self.runtime.current_run_identity(conversation_id)
        current_run = identity.get("run_id") or ""
        current_gen = int(identity.get("generation") or 0)
        open_run = bool(identity.get("open"))
        # Empty run_id is "no fence", not a stale fence. Callers that snapshot
        # identity before begin() can pass "".
        fenced = bool(run_id) or generation is not None

        if fenced and current_run:
            stale = (
                (bool(run_id) and run_id != current_run)
                or (
                    generation is not None
                    and int(generation) != current_gen
                )
            )
            if stale:
                log.info(
                    "stale Stop refused: conv=%s fence(run=%s gen=%s)"
                    " current(run=%s gen=%s)",
                    conversation_id, run_id, generation,
                    current_run, current_gen,
                )
                return StopOutcome(
                    cancelled=False,
                    reason="stale stop refused — a newer run is active",
                    run_id=current_run,
                    generation=current_gen,
                )
        if not open_run and not self.turn_running(conversation_id):
            return StopOutcome(
                cancelled=False, reason="no active run",
                run_id=current_run, generation=current_gen,
            )

        killed, degraded = await self._do_cancel(conversation_id)
        if killed:
            return StopOutcome(
                cancelled=True,
                reason=TREE_STOP_DEGRADED_REASON if degraded else "",
                run_id=current_run,
                generation=current_gen,
                degraded=degraded,
            )
        # C3 spawn-window gap (evidence 2026-09-02, Workstation + Server): begin()
        # publishes identity before the warm session registers or the
        # headless proc spawns — CLI boot measured at ~8s (grok ACP) and
        # 78–115s (codex SDK). A Stop accepted in that window used to be
        # refused ("nothing stoppable") even though the UI offers Stop the
        # whole time, and the run then finished on its own. Accept the stop
        # and keep killing until a handle exists so the run dies the moment
        # it becomes stoppable.
        if open_run or self.turn_running(conversation_id):
            self._cancel_requested.add(conversation_id)
            self._arm_pending_stop(conversation_id, current_run)
            return StopOutcome(
                cancelled=True,
                reason=(
                    "stop accepted — run is still starting; it will be"
                    " cancelled when the process appears"
                ),
                run_id=current_run,
                generation=current_gen,
            )
        return StopOutcome(
            cancelled=False,
            reason="nothing stoppable found for this run",
            run_id=current_run, generation=current_gen,
        )

    def _arm_pending_stop(self, conversation_id: str, run_id: str) -> None:
        """Spawn-window Stop (C3): retry the kill until a handle appears."""
        if conversation_id in self._pending_stops:
            return
        task = asyncio.create_task(
            self._pending_stop_watch(conversation_id, run_id)
        )
        self._pending_stops[conversation_id] = task
        task.add_done_callback(
            lambda _t, cid=conversation_id: self._pending_stops.pop(cid, None)
        )

    async def _pending_stop_watch(self, conversation_id: str, run_id: str) -> None:
        """Kill the run the moment it becomes stoppable.

        Runs only while the armed run is alive; bounded by a hard ceiling so
        a wedged turn cannot pin the watcher forever. If the armed run ends
        and a newer run takes over before a handle ever appeared, disarm —
        the same do-not-touch-newer-runs rule as a stale fence. An empty
        armed run_id (identity not yet published) stops whichever run
        appears first, matching unfenced stop-current semantics.
        """
        deadline = time.monotonic() + 1800.0
        while time.monotonic() < deadline:
            ident = self.runtime.current_run_identity(conversation_id)
            if not (self.turn_running(conversation_id) or ident.get("open")):
                self._cancel_requested.discard(conversation_id)
                return
            if (
                run_id
                and ident.get("run_id")
                and ident["run_id"] != run_id
            ):
                self._cancel_requested.discard(conversation_id)
                return
            if await self._do_cancel(conversation_id):
                return
            await asyncio.sleep(0.1)
        log.warning(
            "pending stop gave up after ceiling: conv=%s", conversation_id
        )
        self._cancel_requested.discard(conversation_id)

    async def cancel(
        self, conversation_id: str, generation: int | None = None
    ) -> bool:
        """Boolean Stop. With a ``generation`` fence this routes through the
        full C3 contract (stale fences refuse). Without a fence it is the
        unfenced teardown kill used by drop/delete — it always attempts the
        warm/headless kill even when no run identity is published."""
        if generation is not None:
            outcome = await self.stop_turn(
                conversation_id, generation=generation
            )
            return outcome.cancelled
        killed, _degraded = await self._do_cancel(conversation_id)
        return killed

    def is_warm(self, conversation_id: str) -> bool:
        return self.warm.is_warm(conversation_id)

    async def drop_conversation(self, conversation_id: str) -> None:
        """Release runtime resources for a deleted/abandoned conversation:
        cancel any in-flight turn, then close its warm process (AB-21).
        Store rows are the caller's business — TG /new//use keeps history."""
        await self.cancel(conversation_id)
        await self.warm.drop(conversation_id)

    async def delete_conversation(self, conversation_id: str) -> None:
        """Delete a conversation and its rows under the turn lock (AB-6).

        Cancel first — a running background turn holds the lock, and the
        kill lets it wind down. Taking the lock afterwards guarantees the
        dying turn has persisted its final bubble BEFORE the rows go, so
        it can't resurrect the conversation as orphan messages."""
        await self.cancel(conversation_id)
        async with self._locks[conversation_id]:
            await self.warm.drop(conversation_id)
            await self.store.delete_conversation(conversation_id)
            # AB-32: remove orphan attachments from disk.
            uploads = Path(self.config.data_dir) / "uploads" / conversation_id
            if uploads.is_dir():
                shutil.rmtree(uploads, ignore_errors=True)

    async def aclose(self) -> None:
        for task in list(self._active_turns.values()):
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        for task in list(self._pending_stops.values()):
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        await self.warm.close_all()
        # Drop only after in-flight tasks have been cancelled, so a sweep
        # in this process cannot seal a turn this service is still closing.
        drop_live_owner(self.admissions.owner_id)

    def _prune_locks(self) -> None:
        """Drop idle per-conversation locks so the map cannot grow forever.

        A lock that reads unlocked can still have queued waiters (release()
        wakes the next waiter, but it only re-locks when its task resumes).
        Pruning such a lock would orphan the waiter on the old object while
        the next sender gets a fresh lock from the defaultdict — two turns
        running the same conversation concurrently (audit AB-28).

        GOOSE audit M-1: `Lock._waiters` is a CPython implementation detail.
        Kept (rather than dropping pruning) because single-machine scale keeps
        the map small either way, and the waiter guard is what makes pruning
        correct; pinned to CPython by this access.
        """
        if len(self._locks) <= _LOCK_PRUNE_THRESHOLD:
            return
        for key in [
            k for k, lock in self._locks.items()
            if not lock.locked() and not getattr(lock, "_waiters", None)
        ]:
            del self._locks[key]
