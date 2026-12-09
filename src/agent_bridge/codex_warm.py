"""Warm Codex sessions via the official ``openai-codex`` Python SDK.

Uses ``AsyncCodex`` → ``AsyncThread`` → ``AsyncTurnHandle`` for persistent
conversations.  The SDK manages the app-server daemon lifetime; the bridge
maps one thread per conversation and streams deltas to the phone.

Priority order (handoff Phase C):
1. official ``openai-codex`` Python SDK (this module);
2. direct ``codex app-server`` JSON-RPC only if SDK has a blocker;
3. ``codex exec --json`` as non-warm fallback (runner.py headless path).

Red lines hold: prompts are SDK ``RunInput`` text — never shell. Same cwd
guard, cancel/drop/fallback model as stream-json and ACP warm.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import shutil
import time
import traceback
from typing import Any

from agent_bridge.models import AgentProfile, TurnResult
from agent_bridge.runtime.failures import F
from agent_bridge.runtime.lifetime import (
    TurnIdleTimeout,
    next_turn_wait,
    stall_message,
    turn_clocks,
)
from agent_bridge.warm import WarmDied, WarmUnavailable

log = logging.getLogger("agent_bridge.codex_warm")

CODEX_SDK_KINDS = frozenset({"codex"})


def resolve_codex_bin() -> str | None:
    """Prefer a host-installed Codex CLI over the SDK-bundled binary.

    PyPI ``openai-codex`` 0.147.0 ships an older app-server. Laptop's PATH
    ``codex`` is 0.153.2 and is what ``gpt-6-astra`` actually requires.
    ``None`` lets the SDK fall back to its bundled CLI.
    """
    return shutil.which("codex")


def _approval_mode_for(profile: AgentProfile):
    """Map bridge permission_mode to the SDK ApprovalMode enum.

    Uses the same ``_CODEX_UNATTENDED`` frozenset as the headless path in
    ``runner.py`` so that warm and headless Codex have intentionally
    equivalent permission semantics for the same profile.

    SDK ApprovalMode (openai-codex 0.147.0) has only two values:
    - ``auto_review`` — SDK auto-approves tool actions (permissive).
    - ``deny_all`` — SDK denies all tool actions.

    There is no ``full_auto`` or ``suggest`` in this SDK version.
    """
    from openai_codex import ApprovalMode
    from agent_bridge.runner import _CODEX_UNATTENDED

    mode = (profile.permission_mode or "").strip().lower()
    if mode in _CODEX_UNATTENDED:
        return ApprovalMode.auto_review
    return ApprovalMode.deny_all


def _sandbox_for(profile: AgentProfile):
    """Full access requires an explicit unattended mode, matching headless."""
    from openai_codex import Sandbox
    from agent_bridge.runner import _CODEX_UNATTENDED

    mode = (profile.permission_mode or "").strip().lower()
    if mode in _CODEX_UNATTENDED:
        return Sandbox.full_access
    return Sandbox.read_only


# SDK 0.147.0 notification methods that prove the turn is doing work
# (verified against the installed wheel). The old ``command_exec`` prefix
# matched NONE of them — a dead branch, so long tool turns emitted zero
# activity evidence, and its unguarded ``on_activity(method)`` call violated
# the zero-arg contract every other call site honors (warm.py, runner.py,
# service.py ``_on_activity``) — a TypeError turn-killer waiting to fire.
_ACTIVITY_METHODS = frozenset({
    "item/started",
    "item/completed",
    "command/exec/outputDelta",
    "item/commandExecution/outputDelta",
    "item/commandExecution/terminalInteraction",
})

# Bound for letting the turn stream unwind after an interrupt. Real
# interrupts land sub-second (2026-09-01 SDK probe); past this the session
# goes defunct (AB-22) instead of hanging the conversation forever.
_CANCEL_GRACE_S = 3.0


class _StreamState:
    """Accumulated wire state of one turn stream."""

    __slots__ = ("reply_parts", "items", "usage_obj", "completed_event",
                 "activity_count", "stream_exc")

    def __init__(self) -> None:
        self.reply_parts: list[str] = []
        self.items: list = []
        self.usage_obj = None
        self.completed_event = None
        self.activity_count = 0
        self.stream_exc: Exception | None = None


class CodexWarmSession:
    """One Codex SDK thread per YOM Remote conversation.

    Lifecycle:
        session = CodexWarmSession(conv_id, profile)
        await session.start(agent_session_id)   # create or resume thread
        result = await session.send(prompt, timeout, ...)
        await session.close()                     # or daemon shutdown

    The shared ``AsyncCodex`` client is owned by ``CodexClientPool`` (singleton
    per bridge process) so the app-server daemon is not re-spawned per chat.
    """

    def __init__(self, conversation_id: str, profile: AgentProfile):
        self.conversation_id = conversation_id
        self.profile = profile
        self.session_id: str = ""   # Codex thread id
        self.alive: bool = False
        self.busy: bool = False
        self.defunct: bool = False
        self.cancelled: bool = False
        self._thread = None         # AsyncThread
        self._turn_handle = None    # AsyncTurnHandle (during send)
        self._cancel_event = asyncio.Event()
        self._interrupt_sent = False  # one interrupt per send()

    async def start(self, agent_session_id: str = "") -> None:
        """Create a new Codex thread or resume an existing one."""
        pool = await CodexClientPool.instance()
        if pool.closed:
            raise WarmUnavailable("Codex app-server not available")

        from agent_bridge.surface_roster import launch_model

        cwd = self.profile.cwd or ""
        model = launch_model(self.profile) or None

        try:
            if agent_session_id:
                # Resume an existing thread by its Codex thread id.
                self._thread = await pool.client.thread_resume(
                    agent_session_id,
                    cwd=cwd or None,
                    model=model,
                    sandbox=_sandbox_for(self.profile),
                    approval_mode=_approval_mode_for(self.profile),
                )
                self.session_id = agent_session_id
                log.info(
                    "codex thread resumed %s for conv %s",
                    agent_session_id[:12], self.conversation_id[:12],
                )
            else:
                # New thread.
                self._thread = await pool.client.thread_start(
                    cwd=cwd or None,
                    model=model,
                    sandbox=_sandbox_for(self.profile),
                    approval_mode=_approval_mode_for(self.profile),
                )
                self.session_id = self._thread.id
                log.info(
                    "codex thread started %s for conv %s",
                    self.session_id[:12], self.conversation_id[:12],
                )
        except Exception as exc:
            raise WarmUnavailable(
                f"codex thread start/resume failed: {exc}"
            ) from exc

        self.alive = True

    async def send(
        self,
        prompt: str,
        timeout: float,
        on_chunk=None,
        idle_timeout: float = 0,
        on_activity=None,
        sink=None,
    ) -> TurnResult:
        """Run a Codex turn with streaming deltas.

        Concurrency contract (2026-09-02 P0 Stop repair):

        - the whole turn (``turn()`` start + stream consumption) runs as one
          inner task, and operator Stop RACES it — cancel takes effect even
          while the stream is silent (a long tool call emits nothing for
          minutes; the old in-loop cancel check only ran per notification,
          so an accepted Stop hung the conversation forever — live repro
          conv 976d43539bf7 on d6a51be);
        - interactive turns have no generic Bridge wall and no silence
          kill (issue #25). Stop, SDK/provider error, and process exit
          still terminate;
        - when teardown cannot be confirmed within ``_CANCEL_GRACE_S`` the
          session goes defunct so the next message cold-starts on the store
          sid (AB-22) — the app-server daemon is SHARED across codex chats
          and is never killed here.
        """
        if not self._thread:
            raise WarmUnavailable("codex thread not initialised")
        if self.defunct:
            raise WarmUnavailable("codex session is defunct")

        self.busy = True
        self.cancelled = False
        self._cancel_event.clear()
        self._interrupt_sent = False
        # perf_counter: Windows monotonic ticks are ~15.6ms; instant SDK
        # fakes otherwise report duration_s == 0 and fail hermetic tests.
        started = time.perf_counter()
        clocks = turn_clocks(timeout, idle_timeout, policy="interactive")
        wall_deadline = None if clocks.wall is None else started + clocks.wall
        last_activity = [started]

        def _note_activity() -> None:
            last_activity[0] = time.perf_counter()
            if on_activity is not None:
                on_activity()

        exec_task = asyncio.ensure_future(
            self._execute_turn(prompt, on_chunk, _note_activity, started)
        )
        cancel_task = asyncio.ensure_future(self._cancel_event.wait())
        try:
            done = set()
            while not done:
                now = time.perf_counter()
                try:
                    wt = next_turn_wait(
                        now, last_activity[0], clocks, wall_deadline,
                    )
                except TurnIdleTimeout as exc:
                    await self._interrupt("idle stall")
                    await self._abandon(exec_task)
                    self.defunct = True
                    return self._idle_timeout_result(exc.idle_s, started)
                except asyncio.TimeoutError:
                    await self._interrupt("hard ceiling")
                    await self._abandon(exec_task)
                    self.defunct = True
                    return self._timeout_result(timeout, started)
                done, _pending = await asyncio.wait(
                    {exec_task, cancel_task},
                    timeout=wt,
                    return_when=asyncio.FIRST_COMPLETED,
                )
            if exec_task in done:
                # Normal end / typed failure / stream error — the mapping in
                # _execute_turn already produced the TurnResult. Exceptions
                # (e.g. turn() itself timing out) re-raise here and hit the
                # handlers below, preserving the previous contract.
                return exec_task.result()
            if not self._cancel_event.is_set():
                # Wall clock expired with the turn still in flight.
                await self._interrupt("hard ceiling")
                await self._abandon(exec_task)
                self.defunct = True
                return self._timeout_result(timeout, started)
            # Operator Stop: interrupt once, then give the stream a bounded
            # moment to unwind into the normal CANCELLED mapping.
            # After ANY operator stop we recycle the session: the real SDK
            # AsyncThread can deadlock on the next turn() after an interrupt,
            # so the warm manager cold-starts a fresh AsyncThread via
            # thread_resume(sid) on the next message (AB-22).
            await self._interrupt("operator stop")
            cancelled_result = None
            try:
                await asyncio.wait_for(
                    asyncio.shield(exec_task), _CANCEL_GRACE_S
                )
                cancelled_result = exec_task.result()
            except asyncio.TimeoutError:
                await self._abandon(exec_task)
            self.defunct = True
            return (
                cancelled_result
                if cancelled_result is not None
                else self._cancelled_result(started)
            )
        except asyncio.TimeoutError:
            await self._interrupt("hard ceiling")
            self.defunct = True
            return self._timeout_result(timeout, started)
        except Exception as exc:
            self.defunct = True
            raise WarmUnavailable(
                f"codex turn failed: {exc}",
                agent_session_id=self.session_id,
            ) from exc
        finally:
            for task in (exec_task, cancel_task):
                if not task.done():
                    task.cancel()
            await asyncio.gather(exec_task, cancel_task,
                                 return_exceptions=True)
            self._turn_handle = None
            self.busy = False

    async def _execute_turn(
        self, prompt: str, on_chunk, on_activity, started: float
    ) -> TurnResult:
        """turn() start + single stream consumption + typed mapping."""
        from agent_bridge.surface_roster import launch_model

        # Start the turn — returns an AsyncTurnHandle immediately.
        # RunInput accepts a bare str for plain-text prompts.
        self._turn_handle = await self._thread.turn(
            prompt,
            cwd=self.profile.cwd or None,
            model=launch_model(self.profile) or None,
            sandbox=_sandbox_for(self.profile),
            approval_mode=_approval_mode_for(self.profile),
        )
        state = _StreamState()
        if self._cancel_event.is_set():
            # Stop landed while turn() was in flight — never consume.
            await self._interrupt("stop before stream")
            return self._map_outcome(state, started)
        await self._consume_stream(state, on_chunk, on_activity)
        return self._map_outcome(state, started)

    async def _consume_stream(self, state, on_chunk, on_activity) -> None:
        """Consume the turn stream exactly once, accumulating into *state*.

        ``AsyncTurnHandle.run()`` internally calls ``stream()`` — calling
        both would double-register and hang (SDK 0.147.0).
        """
        from openai_codex.generated.v2_all import (
            ItemCompletedNotification,
            ThreadTokenUsageUpdatedNotification,
            TurnCompletedNotification as _TurnCompleted,
        )

        try:
            async for notification in self._turn_handle.stream():
                if self._cancel_event.is_set():
                    # Stop wins. send() sends the single interrupt; breaking
                    # here ends consumption while notifications flow.
                    break

                method = getattr(notification, "method", "")
                payload = getattr(notification, "payload", None)

                if method == "agent_message_delta":
                    # KNOWN FINDING (2026-09-02): SDK 0.147.0 emits
                    # 'item/agentMessage/delta'; this legacy name never
                    # matches the real wire, so live deltas do not stream
                    # and the reply arrives via the item fallback in
                    # _map_outcome. Kept deliberately — out of scope for
                    # the Stop P0 (issue #5); tracked as a follow-up.
                    delta = getattr(payload, "delta", "") or ""
                    if delta:
                        state.reply_parts.append(delta)
                        if on_chunk:
                            on_chunk(delta)
                elif method == "turn/completed":
                    if isinstance(payload, _TurnCompleted):
                        state.completed_event = payload
                    break
                elif method in _ACTIVITY_METHODS:
                    state.activity_count += 1
                    if on_activity is not None:
                        # Zero-arg contract (service._on_activity), guarded
                        # like every other call site (warm.py, runner.py).
                        with contextlib.suppress(Exception):
                            on_activity()

                # Collect items (for final_response fallback).
                if isinstance(payload, ItemCompletedNotification):
                    state.items.append(payload.item)
                elif isinstance(
                    payload, ThreadTokenUsageUpdatedNotification
                ):
                    state.usage_obj = payload.token_usage
        except asyncio.CancelledError:
            raise
        except Exception as stream_exc:  # noqa: BLE001 — classified in mapping
            state.stream_exc = stream_exc
            log.warning(
                "codex stream error for conv %s: %s",
                self.conversation_id[:12], stream_exc,
            )

    def _map_outcome(self, state: _StreamState, started: float) -> TurnResult:
        """Turn stream state -> typed TurnResult (2026-09-01 contract).

        The app-server can complete a turn WITH AN ERROR (e.g. usage limit):
        the text must reach ``TurnResult.error`` — the service renders
        ``error: {result.error}`` into the phone bubble and runtime record.
        Protocol-level failures carry ``exit_code=None`` so C7 resume
        recovery never fires on them (same rule as stream-json warm).
        """
        duration = time.perf_counter() - started
        reply = "".join(state.reply_parts)

        # Determine ok / error from the completed event.
        turn_ok = False
        turn_error = None
        status_str = ""
        completed_event = state.completed_event
        if completed_event is not None:
            turn = completed_event.turn
            turn_error = getattr(turn, "error", None)
            status_val = getattr(turn, "status", None)
            status_str = (
                status_val.value
                if hasattr(status_val, "value")
                else str(status_val or "")
            )
            turn_ok = (
                status_str in ("completed", "") and turn_error is None
            )
            # Fall back to items-based extraction if deltas were empty.
            if not reply and state.items:
                try:
                    from openai_codex._run import (
                        _final_assistant_response_from_items,
                    )
                    reply = (
                        _final_assistant_response_from_items(state.items)
                        or ""
                    )
                except Exception:
                    pass

        # Parse SDK usage from the usage notification.
        input_tok = 0
        output_tok = 0
        cache_read = 0
        usage_source = ""
        codex_telem = None
        if state.usage_obj is not None:
            try:
                ud = (
                    state.usage_obj.model_dump()
                    if hasattr(state.usage_obj, "model_dump")
                    else vars(state.usage_obj)
                )
                from agent_bridge.telemetry import from_codex_usage

                input_tok = int(ud.get("input_tokens", 0) or 0)
                output_tok = int(ud.get("output_tokens", 0) or 0)
                # exec JSON says cached_input_tokens; the warm SDK says
                # cached_tokens. Either name is a real cache read.
                parsed = from_codex_usage(ud) or {}
                cache_val = parsed.get("cache_read_tokens")
                cache_read = cache_val if isinstance(cache_val, int) else 0
                usage_source = "cli"
                codex_telem = parsed or None
            except Exception:
                pass

        failure_class = ""
        error_text = ""
        if self.cancelled:
            failure_class = F.CANCELLED
            error_text = "Turn cancelled."
        elif turn_ok and not reply:
            turn_ok = False
            failure_class = F.ADAPTER_FAILURE
            error_text = "Codex turn produced no output"
        elif not turn_ok:
            if turn_error is not None:
                error_text = (
                    getattr(turn_error, "message", "") or str(turn_error)
                )
                info = getattr(turn_error, "codex_error_info", None)
                if info is not None:
                    # CodexErrorInfo wraps an enum (root); the enum's
                    # value is the machine kind, e.g. usageLimitExceeded.
                    root = getattr(info, "root", None)
                    info_str = getattr(root, "value", "") or str(info)
                    if info_str and info_str not in error_text:
                        error_text = f"{error_text} [{info_str}]"
            elif completed_event is None:
                error_text = "Codex turn stream ended without a " \
                    "completed event"
                if state.stream_exc is not None:
                    error_text = f"{error_text}: {state.stream_exc}"
            elif status_str == "interrupted":
                failure_class = F.CANCELLED
                error_text = "Turn interrupted."
            else:
                error_text = (
                    f"Codex turn ended with status {status_str!r}"
                )
            if not failure_class:
                failure_class = F.ADAPTER_FAILURE

        if not turn_ok:
            log.warning(
                "codex turn failed conv=%s status=%s error=%s",
                self.conversation_id[:12], status_str or "(none)",
                error_text,
            )

        return TurnResult(
            ok=turn_ok,
            reply=reply if turn_ok else "",
            error=error_text,
            failure_class=failure_class,
            agent_session_id=self.session_id,
            duration_s=duration,
            exit_code=0 if turn_ok else None,
            warm=True,
            input_tokens=input_tok,
            output_tokens=output_tok,
            cache_read_tokens=cache_read,
            usage_source=usage_source,
            telemetry=codex_telem,
        )

    async def _interrupt(self, reason: str) -> None:
        """Send the SDK turn interrupt at most once per send().

        The app-server daemon is SHARED across codex conversations — the
        per-turn interrupt is the only cancel lever; the process is never
        killed here. Failures are logged: the old blanket suppress hid WHY
        an accepted Stop did not take effect.
        """
        if self._interrupt_sent:
            return
        handle = self._turn_handle
        if handle is None:
            return  # turn() still in flight — _execute_turn re-checks
        self._interrupt_sent = True
        try:
            await handle.interrupt()
        except Exception as exc:  # noqa: BLE001 — logged, never fatal here
            log.warning(
                "codex interrupt (%s) failed conv=%s: %s",
                reason, self.conversation_id[:12], exc,
            )

    @staticmethod
    async def _abandon(task) -> None:
        """Force-teardown a turn task that ignored interrupt within grace."""
        if task.done():
            return
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    def _timeout_result(self, timeout: float, started: float) -> TurnResult:
        # Same semantics as stream-json warm (_timeout_result): typed
        # HARD_CEILING failure with the text in TurnResult.error, and
        # exit_code=None so C7 resume recovery never fires on it.
        return TurnResult(
            ok=False,
            reply="",
            agent_session_id=self.session_id,
            duration_s=time.perf_counter() - started,
            exit_code=None,
            warm=True,
            failure_class=F.HARD_CEILING,
            error=(
                f"Codex turn timed out after {int(timeout)}s — raise "
                "this agent's timeout in config.yaml, then try again "
                "or start a new chat."
            ),
        )

    def _idle_timeout_result(self, idle_s: float, started: float) -> TurnResult:
        return TurnResult(
            ok=False,
            reply="",
            agent_session_id=self.session_id,
            duration_s=time.perf_counter() - started,
            exit_code=None,
            warm=True,
            failure_class=F.STALL_VERIFIED,
            error=stall_message(idle_s),
        )

    def _cancelled_result(self, started: float) -> TurnResult:
        """Synthetic CANCELLED when the stream ignored interrupt+grace."""
        self.cancelled = True
        return TurnResult(
            ok=False,
            reply="",
            error="Turn cancelled.",
            failure_class=F.CANCELLED,
            agent_session_id=self.session_id,
            duration_s=time.perf_counter() - started,
            exit_code=None,
            warm=True,
        )

    async def request_cancel(self) -> None:
        """Request cancellation of the in-flight turn.

        Sets the event that send()'s cancel race watches — effective even
        while the stream is silent or ``turn()`` is still starting (the
        2026-09-02 live hang: the old per-notification check never ran on a
        quiet turn, so an accepted Stop left the chat stuck forever). The
        interrupt itself is sent once, centrally, by ``_interrupt``.
        """
        self.cancelled = True
        self._cancel_event.set()
        # Do not await the SDK interrupt here.  The send() cancel branch owns
        # that operation and its bounded teardown.  AsyncTurnHandle.interrupt
        # can itself wait indefinitely even after the turn has durably
        # cancelled (live Server repro 2026-09-03); awaiting it on the HTTP Stop
        # path leaves the client hanging despite a neutral cancelled bubble.

    def kill(self) -> None:
        """Mark defunct; the pool handles daemon lifecycle."""
        self.defunct = True
        self.alive = False

    async def close(self) -> None:
        """Release the thread reference. Daemon stays alive."""
        self._thread = None
        self._turn_handle = None
        self.alive = False


class CodexClientPool:
    """Singleton pool: one ``AsyncCodex`` client per bridge process.

    The SDK manages the app-server daemon. We hold the client for the
    bridge's entire lifetime and release it on shutdown.
    """

    _instance: CodexClientPool | None = None
    _lock = asyncio.Lock()

    def __init__(self):
        self.client = None
        self.closed = True

    @classmethod
    async def instance(cls) -> CodexClientPool:
        if cls._instance is not None and not cls._instance.closed:
            return cls._instance
        async with cls._lock:
            if cls._instance is not None and not cls._instance.closed:
                return cls._instance
            pool = cls()
            await pool._open()
            cls._instance = pool
            return pool

    async def _open(self) -> None:
        from openai_codex import AsyncCodex, CodexConfig

        try:
            codex_bin = resolve_codex_bin()
            config = CodexConfig(
                client_name="yom_remote",
                client_title="Yet One More Remote",
                codex_bin=codex_bin,
            )
            self.client = AsyncCodex(config=config)
            await self.client.__aenter__()
            self.closed = False
            log.info(
                "Codex app-server client opened bin=%s",
                codex_bin or "sdk-bundled",
            )
        except Exception as exc:
            self.closed = True
            log.error("failed to open Codex app-server: %s", exc)
            raise

    async def close(self) -> None:
        if self.client is not None and not self.closed:
            with contextlib.suppress(Exception):
                await self.client.__aexit__(None, None, None)
            self.closed = True
            log.info("Codex app-server client closed")
        CodexClientPool._instance = None
