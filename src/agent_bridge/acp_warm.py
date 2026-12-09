"""ACP warm sessions (Agent Client Protocol over stdio).

Claude/qoder warm uses stream-json on `cli -p`. Grok Build and goose use ACP:

    grok [--permission-mode <mode>] agent [--always-approve] [-m <model>] stdio
    goose acp

Wire (verified live against grok 0.2.x on Workstation, 2026-07-29; goose 1.45 ACP
compatible surface on Workstation, 2026-08-01):
  initialize → session/new (or session/load) → session/prompt per turn
  agent_message_chunk updates accumulate the reply text
  session/prompt result carries stopReason (end_turn / cancelled / …)
  session/cancel cancels an in-flight prompt

Red lines: prompts are JSON-RPC text content only — never shell. Same cwd
guard, cancel/drop/fallback model as stream-json warm (AB-D16…D22).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from collections import deque
from typing import Any

from agent_bridge import __version__
from agent_bridge.execution_host import ExecutionHostError, ProcessHandle, ProcessHost
from agent_bridge.runtime.lifetime import (
    POLICY_HANDSHAKE,
    POLICY_INTERACTIVE,
    TurnIdleTimeout,
    next_turn_wait,
    stall_message,
    turn_clocks,
)
from agent_bridge.models import AgentProfile, TurnResult
from agent_bridge.procs import kill_process_tree, profile_process_env
from agent_bridge.runner import check_live_cwd
from agent_bridge.runtime.failures import F
from agent_bridge.runtime.text import (
    append_visible_text,
    looks_like_agent_prefix,
    needs_reply_gap,
)
from agent_bridge.runtime.loop_detector import (
    ActionLoopDetector,
    ActionRepetitionLoop,
)
from agent_bridge.warm import STDERR_TAIL, STREAM_LIMIT, WarmDied, WarmUnavailable

# GOOSE audit M-6: back-compat — older code referenced the private names.
_WarmDied = WarmDied
_STREAM_LIMIT = STREAM_LIMIT
_STDERR_TAIL = STDERR_TAIL

log = logging.getLogger("agent_bridge.acp_warm")

# BL-087: repetition-loop circuit breaker. A model that falls into a
# repetition loop (GLM-5.2 did on 2026-08-03) streams the same output until
# the full profile timeout, leaving the phone stuck on "working". Detect the
# loop and kill the turn early with a visible error bubble instead.
REPEAT_CHUNK_STREAK = 4   # identical chunk streamed 4x in a row
REPEAT_MIN_CHUNK = 8      # shorter chunks are too coarse to judge
REPEAT_UNIT = 128         # suffix block size (chars)
REPEAT_SUFFIX_STREAK = 3  # consecutive chunks still showing a repeated block
REPEAT_TOOL_STREAK = 6    # identical tool call 6x in a row
REPETITION_ERROR = (
    "Agent stuck in a repetition loop — turn cancelled. "
    "Try again or start a new chat."
)


# BL-150 join lives in runtime.text; aliases keep existing tests stable.
_looks_like_agent_prefix = looks_like_agent_prefix
_needs_reply_gap = needs_reply_gap


class _RepetitionLoop(Exception):
    """BL-087: the model repeated itself — end the turn before the timeout."""


class _IdleTimeout(TurnIdleTimeout):
    """Unattended stall kill — not used on interactive native turns."""


# ACP option kinds. reject_once is preferred: one denial, not a session-wide ban.
_REJECT_OPTION_KINDS = ("reject_once", "reject_always")


def _grok_mode_key(profile: AgentProfile) -> str:
    return (profile.permission_mode or "").strip().lower()


def _grok_permission_restricted(profile: AgentProfile) -> bool:
    """Deny ACP permission requests unless the operator explicitly opted in."""
    return _grok_mode_key(profile) not in {
        "dontask", "dont_ask", "bypasspermissions", "bypass_permissions",
        "yolo", "allow",
    }


def _reject_option_id(options) -> str:
    """Pick a deny option id, preferring reject_once. Empty if none."""
    found: dict[str, str] = {}
    for opt in options or []:
        if not isinstance(opt, dict):
            continue
        kind = str(opt.get("kind") or "").strip().lower()
        oid = str(opt.get("optionId") or "")
        if kind in _REJECT_OPTION_KINDS and oid:
            found[kind] = oid
    for kind in _REJECT_OPTION_KINDS:
        if kind in found:
            return found[kind]
    return ""


def _safe_kind_token(value: object) -> str:
    """ACP tool kind only: a short identifier, never a path or arguments."""
    kind = str(value or "").strip().lower()
    if not kind or len(kind) > 32:
        return ""
    first = kind[0]
    if not first.isascii() or not first.islower():
        return ""
    for ch in kind:
        if ch.isascii() and (ch.islower() or ch.isdigit() or ch in "_-"):
            continue
        return ""
    return kind


def _kind_from_tool(tool: dict) -> str:
    """Kind from the tool call itself. Never title, locations, or rawInput."""
    if not isinstance(tool, dict):
        return ""
    kind = _safe_kind_token(tool.get("kind"))
    if kind:
        return kind
    meta = tool.get("_meta")
    if isinstance(meta, dict):
        xai = meta.get("x.ai/tool")
        if isinstance(xai, dict):
            return _safe_kind_token(xai.get("kind"))
    return ""


def _permission_refused_line(kind: str) -> str:
    safe = _safe_kind_token(kind)
    if safe:
        return f"A tool needing permission was refused ({safe})."
    return "A tool needing permission was refused."


def build_acp_args(profile: AgentProfile) -> list[str]:
    """Argv for a persistent ACP agent process (no prompt — multi-turn stdin)."""
    kind = profile.kind
    if kind == "goose":
        # goose reads provider/model from its own config / env (OpenRouter etc.).
        # Optional model override is not a first-class `goose acp` flag — pass
        # via GOOSE_MODEL in the process environment when needed.
        args = ["goose", "acp"]
        args += list(profile.extra_args)
        return args

    if kind == "hermes":
        # Role profiles use global ``hermes -p coordinator acp --accept-hooks``.
        from agent_bridge.procs import hermes_argv_parts

        prefix, rest = hermes_argv_parts(profile)
        from agent_bridge.procs import apply_hermes_env

        hooks = ["--accept-hooks"] if apply_hermes_env({}, profile) else []
        return prefix + ["acp"] + hooks + rest

    # Default: Grok Build.
    # `--permission-mode` is a root `grok` flag. After `agent` the CLI
    # rejects it (`unexpected argument`). `--always-approve` stays on the
    # `agent` subcommand, except plan/default, which must not auto-approve.
    from agent_bridge.surface_roster import launch_model

    mode = profile.permission_mode or ""
    restricted = _grok_permission_restricted(profile)
    args = ["grok"]
    if mode:
        args += ["--permission-mode", mode]
    args.append("agent")
    if not restricted:
        args.append("--always-approve")
    model = launch_model(profile)
    if model:
        args += ["-m", model]
    args.append("stdio")
    extra = list(profile.extra_args)
    if restricted:
        extra = [tok for tok in extra if tok != "--always-approve"]
    args += extra
    return args


class AcpWarmSession:
    """One hot ACP process (grok agent stdio / goose acp) per conversation.

    Single-flight: ChatService's per-conversation lock guarantees send() is
    never concurrent on the same session.
    """

    def __init__(self, conversation_id: str, profile: AgentProfile):
        self.conversation_id = conversation_id
        self.profile = profile
        self.session_id = ""
        self.last_used = time.monotonic()
        self.busy = False
        self.cancelled = False
        self.defunct = False
        self.proc: asyncio.subprocess.Process | None = None
        self.handle: ProcessHandle | None = None
        self._stderr_tail: deque[bytes] = deque(maxlen=32)
        self._stderr_task: asyncio.Task | None = None
        self._next_id = 1
        self._load_session = False  # agent advertised loadSession
        self._handshake: dict = {}  # C2: initialize capabilities for the sink
        self._idle_watch_task: asyncio.Task | None = None
        self.last_evidence = time.monotonic()
        self._sink = None
        self._action_loop = ActionLoopDetector(repeat_streak=REPEAT_TOOL_STREAK)
        self._reply_break_pending = False
        self._refused_tool_kind = ""
        self._tool_kinds: dict[str, str] = {}
        self._saw_permission_rejected = False
        self._reset_repetition()

    @property
    def alive(self) -> bool:
        return (
            not self.defunct
            and self.proc is not None
            and self.proc.returncode is None
        )

    async def start(self, agent_session_id: str) -> None:
        args = build_acp_args(self.profile)
        cwd_error = check_live_cwd(self.profile)
        if cwd_error:
            raise WarmUnavailable(cwd_error)

        # Goose ACP requires the model selection in its environment, not argv.
        env = profile_process_env(self.profile, conversation_id=self.conversation_id)

        try:
            self.handle = await ProcessHost().spawn(
                args,
                cwd=self.profile.cwd,
                env=env,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                limit=STREAM_LIMIT,
            )
            self.proc = self.handle.proc
        except ExecutionHostError as exc:
            raise WarmUnavailable(str(exc)) from exc

        self._stderr_task = asyncio.create_task(self._drain_stderr())
        try:
            init = await self._request(
                "initialize",
                {
                    "protocolVersion": 1,
                    "clientCapabilities": {},
                    "clientInfo": {
                        "name": "agent-bridge",
                        "title": "YOM Remote Agent-Bridge",
                        "version": __version__,
                    },
                },
                timeout=60.0,
            )
            caps = (init or {}).get("agentCapabilities") or {}
            self._load_session = bool(caps.get("loadSession"))
            # C2: session handshake truth for the capability manifest. The
            # sink only exists during a turn, so store and deliver on send().
            prompt_caps = (init or {}).get("promptCapabilities") or {}
            self._handshake = {
                "session_id": self.session_id,
                "load_session": self._load_session,
                "agent_capabilities": {
                    k: bool(v) for k, v in caps.items()
                    if isinstance(v, (bool, int, str))
                },
                "prompt_capabilities": {
                    k: bool(v) for k, v in prompt_caps.items()
                    if isinstance(v, (bool, int, str))
                },
            }

            # Optional; Grok accepts traffic without it, but ACP clients SHOULD send it.
            with contextlib.suppress(Exception):
                await self._notify("initialized", {})

            if agent_session_id and self._load_session:
                try:
                    await self._request(
                        "session/load",
                        {
                            "sessionId": agent_session_id,
                            "cwd": self.profile.cwd,
                            "mcpServers": [],
                        },
                        timeout=120.0,
                    )
                    self.session_id = agent_session_id
                except WarmDied:
                    raise
                except Exception as exc:
                    # Hermes HQ attach must not silently fork a stranger
                    # session (CDX 2026-09-18). Grok/goose keep the old
                    # session/new fallback.
                    if self.profile.kind == "hermes":
                        raise WarmUnavailable(
                            f"ACP session/load failed for {agent_session_id} "
                            f"({exc}) — refusing session/new",
                            agent_session_id=agent_session_id,
                        ) from exc
                    log.info(
                        "acp session/load failed for %s (%s) — session/new",
                        agent_session_id, exc,
                    )
                    agent_session_id = ""

            if not self.session_id:
                result = await self._request(
                    "session/new",
                    {"cwd": self.profile.cwd, "mcpServers": []},
                    timeout=120.0,
                )
                sid = (result or {}).get("sessionId") or ""
                if not sid:
                    raise WarmUnavailable("ACP session/new returned no sessionId")
                self.session_id = str(sid)
        except WarmUnavailable:
            await self.close()
            raise
        except WarmDied as exc:
            sid = self.session_id
            await self.close()
            raise WarmUnavailable(
                f"ACP handshake failed: {exc}", agent_session_id=sid
            ) from exc
        except Exception as exc:
            sid = self.session_id
            await self.close()
            raise WarmUnavailable(
                f"ACP handshake failed: {exc}", agent_session_id=sid
            ) from exc

        log.info(
            "acp warm session up: conv=%s agent=%s model=%s sid=%s pid=%s",
            self.conversation_id, self.profile.id,
            getattr(self.profile, "model", "") or "",
            self.session_id,
            self.proc.pid if self.proc else "?",
        )

    async def send(
        self,
        prompt: str,
        timeout: float,
        on_chunk=None,
        idle_timeout: float = 0.0,
        on_activity=None,
        sink=None,
    ) -> TurnResult:
        assert self.proc is not None
        started = time.monotonic()
        await self._stop_idle_watch()
        self.busy = True
        self.cancelled = False
        self._sink = sink
        self._telemetry = None
        self._refused_tool_kind = ""
        self._tool_kinds = {}
        self._saw_permission_rejected = False
        if sink is not None and self._handshake:
            with contextlib.suppress(Exception):
                sink.note_handshake(self._handshake)
        self._reset_repetition()
        self._reply_break_pending = False
        reply_parts: list[str] = []

        def _collect(update: dict) -> None:
            streamed = self._collect_reply(update, reply_parts)
            self._remember_tool_kind(update)
            self._note_usage(update)
            self._emit_runtime_update(update)
            kind = update.get("sessionUpdate")
            if kind == "agent_message_chunk":
                content = update.get("content") or {}
                if isinstance(content, dict) and content.get("type") == "text":
                    txt = content.get("text") or ""
                    if txt:
                        self._observe_chunk(txt)  # BL-087 — may raise
                        # Stream partial text to SSE listeners (BL-032).
                        if on_chunk is not None:
                            on_chunk(streamed or txt)
            elif kind in (
                "tool_call", "tool_call_update", "tool_call_delta_chunk",
                "agent_tool_call",
            ):
                # Phase-0: starts and updates are distinct. Updates for one
                # toolCallId are progress, not additional invocations.
                self._observe_tool_call(update)  # BL-087 — may raise

        try:
            result = await self._request(
                "session/prompt",
                {
                    "sessionId": self.session_id,
                    "prompt": [{"type": "text", "text": prompt}],
                },
                timeout=timeout,
                on_update=_collect,
                idle_timeout=idle_timeout,
                on_activity=on_activity,
                policy=POLICY_INTERACTIVE,
            )
            if isinstance(result, dict):
                self._note_permission_rejected_meta(result, result.get("_meta"))
            stop = str((result or {}).get("stopReason") or "")
            category = str((result or {}).get("cancellationCategory") or "")
            reply = "".join(reply_parts).strip()
            # Grok ends a rejected tool as cancelled + PermissionRejected.
            # That is not an operator Stop: keep the text already produced
            # and say which kind of tool was refused. A real Stop sets
            # self.cancelled and still takes the wipe below.
            if self._is_permission_rejected_stop(stop, category):
                return self._permission_refused_result(reply, started)
            if self.cancelled or stop == "cancelled":
                return TurnResult(
                    ok=False, reply="", warm=True,
                    agent_session_id=self.session_id,
                    duration_s=time.monotonic() - started,
                    failure_class=F.CANCELLED,
                    error="Turn cancelled.",
                )
            if stop in ("refusal",):
                return TurnResult(
                    ok=False, reply="", warm=True,
                    agent_session_id=self.session_id,
                    duration_s=time.monotonic() - started,
                    exit_code=None,
                    failure_class=F.AGENT_ERROR,
                    error=reply or "agent refused",
                )
            from agent_bridge.telemetry import turn_fields

            return TurnResult(
                ok=True,
                reply=reply or "(agent returned no text)",
                agent_session_id=self.session_id,
                duration_s=time.monotonic() - started,
                exit_code=0,
                warm=True,
                **turn_fields(getattr(self, "_telemetry", None)),
            )
        except asyncio.TimeoutError:
            return self._timeout_result(timeout, started)
        except TurnIdleTimeout as exc:
            return self._idle_timeout_result(exc.idle_s, started)
        except _RepetitionLoop as exc:
            # BL-087: same teardown as timeout — defunct + tree kill, and an
            # error bubble with Retry on the phone. The manager closes the
            # session because defunct is set.
            self.defunct = True
            self.kill()
            return TurnResult(
                ok=False, reply="", warm=True,
                agent_session_id=self.session_id,
                duration_s=time.monotonic() - started,
                failure_class=F.REPETITION,
                error=str(exc),
            )
        except WarmUnavailable as exc:
            # BL-031: preserve partial reply on RPC error — the agent may have
            # streamed useful text before the error arrived.
            partial = "".join(reply_parts).strip()
            if partial:
                return TurnResult(
                    ok=True,
                    reply=partial + f"\n\n[turn ended early: {exc}]",
                    agent_session_id=self.session_id,
                    duration_s=time.monotonic() - started,
                    exit_code=None,
                    warm=True,
                )
            raise
        except WarmDied as exc:
            if self.cancelled:
                return TurnResult(
                    ok=False, reply="", warm=True,
                    agent_session_id=self.session_id,
                    duration_s=time.monotonic() - started,
                    failure_class=F.CANCELLED,
                    error="Turn cancelled.",
                )
            raise
        finally:
            self.busy = False
            self.last_used = time.monotonic()
            self.last_evidence = time.monotonic()
            self._sink = None
            # BL-031: leftover notifications become evidence, not next-turn
            # pollution. Idle watch keeps last_evidence fresh for reaper.
            self._start_idle_watch()

    def _is_permission_rejected_stop(self, stop: str, category: str) -> bool:
        """True when Grok cancelled the turn because a tool was refused.

        Operator Stop sets ``self.cancelled`` first and must stay on the
        wipe path, even if the prompt result also says PermissionRejected.
        """
        if self.cancelled or stop != "cancelled":
            return False
        if category.strip().lower() == "permissionrejected":
            return True
        # Live Grok puts the category on the turn_completed notification,
        # not on the session/prompt result.
        return bool(self._saw_permission_rejected)

    def _note_permission_rejected_meta(self, update, meta) -> None:
        """Remember a PermissionRejected end. Never copy tool arguments.

        Grok 1.0.70 sends this on ``_x.ai/session/update`` ``turn_completed``
        ``_meta``, not on the session/prompt result. ``tool_name`` is a
        short identifier. ``reason`` and any other context are ignored.
        """
        metas: list[dict] = []
        if isinstance(meta, dict):
            metas.append(meta)
        if isinstance(update, dict) and isinstance(update.get("_meta"), dict):
            metas.append(update["_meta"])
        for item in metas:
            category = str(item.get("cancellationCategory") or "")
            if category.strip().lower() != "permissionrejected":
                continue
            self._saw_permission_rejected = True
            if self._refused_tool_kind:
                return
            ctx = item.get("cancellationContext")
            if isinstance(ctx, dict):
                name = _safe_kind_token(ctx.get("tool_name"))
                if name:
                    self._refused_tool_kind = name
            return

    def _remember_tool_kind(self, update: dict) -> None:
        if not isinstance(update, dict):
            return
        if update.get("sessionUpdate") not in (
            "tool_call", "tool_call_update", "agent_tool_call",
        ):
            return
        kind = _kind_from_tool(update)
        if not kind:
            return
        tid = str(update.get("toolCallId") or "")
        if tid:
            self._tool_kinds[tid] = kind

    def _kind_for_call(self, tool_call: dict) -> str:
        kind = _kind_from_tool(tool_call)
        if kind:
            return kind
        tid = str(tool_call.get("toolCallId") or "")
        if tid and tid in self._tool_kinds:
            return self._tool_kinds[tid]
        return ""

    def _permission_refused_result(self, reply: str, started: float) -> TurnResult:
        """Completed turn that kept the text and recorded the refusal.

        Not a user Stop: ``ok`` so the reply is stored, and the runtime
        journal notes permission_denied before the service marks the run
        completed. The added line names the tool kind only.
        """
        from agent_bridge.telemetry import turn_fields

        line = _permission_refused_line(self._refused_tool_kind)
        text = f"{reply}\n{line}" if reply else line
        sink = self._sink
        if sink is not None:
            from agent_bridge.runtime.types import EventKind

            kind = _safe_kind_token(self._refused_tool_kind) or "tool"
            sink.emit(
                EventKind.PERMISSION_DENIED,
                f"permission refused ({kind})",
                {"tool_kind": kind},
            )
        return TurnResult(
            ok=True,
            reply=text,
            agent_session_id=self.session_id,
            duration_s=time.monotonic() - started,
            exit_code=0,
            warm=True,
            **turn_fields(getattr(self, "_telemetry", None)),
        )

    # Tool activity sits between Grok/Goose visible utterances. Joining those
    # chunks with "" glued "status.GRK: next status" into one phone wall.
    _TEXT_BREAK_KINDS = frozenset({
        "tool_call", "tool_call_update", "tool_call_delta_chunk",
        "agent_tool_call",
    })

    def _collect_reply(self, update: dict, parts: list[str]) -> str:
        """Accumulate assistant text. Return the fragment to SSE-stream.

        Insert a paragraph break when a new visible line starts after tools
        (or when a chunk itself starts a new ``GRK:`` / peer prefix) so the
        phone bubble keeps progress lines and the final report apart.
        """
        kind = update.get("sessionUpdate")
        if kind != "agent_message_chunk":
            if kind in self._TEXT_BREAK_KINDS:
                self._reply_break_pending = True
            return ""
        content = update.get("content") or {}
        if not (isinstance(content, dict) and content.get("type") == "text"):
            return ""
        text = content.get("text")
        if not isinstance(text, str) or not text:
            return ""
        streamed = append_visible_text(
            parts, text, break_pending=self._reply_break_pending
        )
        self._reply_break_pending = False
        return streamed

    # -- BL-087: repetition detection ------------------------------------

    def _reset_repetition(self) -> None:
        self._rep_last_chunk = ""
        self._rep_chunk_streak = 0
        self._rep_tail = ""  # rolling accumulator of the reply tail
        self._rep_suffix_streak = 0
        self._action_loop.reset()

    def _observe_chunk(self, txt: str) -> None:
        """Track streamed text and raise `_RepetitionLoop` when the model is
        visibly repeating itself. Two complementary signals:

        1. identical chunks back-to-back (looping generators usually emit the
           same chunk at the same boundaries);
        2. the same REPEAT_UNIT-char block at the tail of the accumulated
           reply, regardless of chunk boundaries.
        """
        stripped = txt.strip()
        if stripped:
            if stripped == self._rep_last_chunk:
                self._rep_chunk_streak += 1
            else:
                self._rep_chunk_streak = 1
                self._rep_last_chunk = stripped
            if (
                self._rep_chunk_streak >= REPEAT_CHUNK_STREAK
                and len(stripped) >= REPEAT_MIN_CHUNK
            ):
                raise _RepetitionLoop(REPETITION_ERROR)
        self._rep_tail = (self._rep_tail + txt)[-(REPEAT_UNIT * 8):]
        if len(self._rep_tail) >= REPEAT_UNIT * 2:
            tail = self._rep_tail[-REPEAT_UNIT:]
            prev = self._rep_tail[-REPEAT_UNIT * 2:-REPEAT_UNIT]
            self._rep_suffix_streak = (
                self._rep_suffix_streak + 1 if tail == prev else 0
            )
            if self._rep_suffix_streak >= REPEAT_SUFFIX_STREAK:
                raise _RepetitionLoop(REPETITION_ERROR)

    def _note_usage(self, update: dict) -> None:
        """Keep ACP counters. An update with no usage leaves them in place."""
        from agent_bridge.telemetry import from_acp_update, merge_telemetry

        incoming = from_acp_update(update)
        if incoming is None:
            return
        self._telemetry = merge_telemetry(getattr(self, "_telemetry", None), incoming)

    def _emit_runtime_update(self, update: dict) -> None:
        sink = self._sink
        if sink is None or not isinstance(update, dict):
            return
        from agent_bridge.runtime.adapters.acp import ingest_acp_message

        fake = {"method": "session/update", "params": {"update": update}}
        for ev in ingest_acp_message(fake):
            sink.emit(
                ev["kind"], ev.get("summary") or "", ev.get("payload") or {},
                ephemeral=bool(ev.get("ephemeral")),
            )

    def _observe_tool_call(self, update: dict) -> None:
        """Observe a meaningful action identity, never a display title alone."""
        try:
            self._action_loop.observe(update)
        except ActionRepetitionLoop as exc:
            raise _RepetitionLoop(str(exc)) from exc

    def _timeout_result(self, timeout: float, started: float) -> TurnResult:
        self.defunct = True
        self.kill()
        return TurnResult(
            ok=False, reply="", warm=True,
            agent_session_id=self.session_id,
            duration_s=time.monotonic() - started,
            failure_class=F.HARD_CEILING,
            # BL-137/BL-138: absolute wall (last resort), not the stall detector.
            error=(
                f"Wall-clock timeout after {int(timeout)}s — raise this "
                f"agent’s timeout in config.yaml, then restart the bridge"
            ),
        )

    def _idle_timeout_result(self, idle_s: float, started: float) -> TurnResult:
        self.defunct = True
        self.kill()
        return TurnResult(
            ok=False, reply="", warm=True,
            agent_session_id=self.session_id,
            duration_s=time.monotonic() - started,
            failure_class=F.STALL_VERIFIED,
            error=stall_message(idle_s),
        )

    def _release_stdio(self) -> None:
        """Close pipes so Windows wait() can complete after Stop/reap."""
        proc = self.proc
        if proc is None:
            return
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            if stream is None:
                continue
            with contextlib.suppress(Exception):
                stream.close()
        transport = getattr(proc, "_transport", None)
        if transport is not None:
            for fd in (0, 1, 2):
                with contextlib.suppress(Exception):
                    pipe = transport.get_pipe_transport(fd)
                    if pipe is not None:
                        pipe.close()

    def kill(self) -> None:
        # Tree kill (BL-026) — see procs.kill_process_tree.
        if self._stderr_task is not None:
            self._stderr_task.cancel()
        if self.handle is not None:
            self.handle.terminate_tree()
        else:
            kill_process_tree(self.proc)

    async def request_cancel(self) -> None:
        """Best-effort ACP cancel, then process kill (AB-22 teardown).

        ``stdin.drain()`` has no deadline. If the agent stops reading, the
        cancel write must not sit in front of the kill. Liveness is sampled
        first: ``defunct`` is set before the write so other observers see
        the session as dead, and the notify still runs when it was alive.
        """
        self.cancelled = True
        notify = bool(self.session_id) and self.alive
        self.defunct = True
        try:
            if notify:
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(
                        self._notify(
                            "session/cancel", {"sessionId": self.session_id}
                        ),
                        timeout=1.0,
                    )
        finally:
            self.kill()

    async def close(self) -> None:
        # Close pipes and kill first so idle stdout/stderr readers unblock.
        # Use asyncio.wait instead of suppress(CancelledError) + wait_for so
        # cancelling an outer caller (e.g. _reaper_task in close_all) is never
        # swallowed inside _reap_idle_loop's while-True loop.
        self.defunct = True
        if self._idle_watch_task is not None:
            self._idle_watch_task.cancel()
        if self._stderr_task is not None:
            self._stderr_task.cancel()
        self._release_stdio()
        self.kill()
        try:
            await self._stop_idle_watch()
            if self._stderr_task is not None:
                if not self._stderr_task.done():
                    await asyncio.wait({self._stderr_task}, timeout=1.0)
                self._stderr_task = None
            if self.proc is not None and self.proc.returncode is None:
                # wait_for() can swallow cancellation of this task on 3.11.
                # asyncio.wait lets close_all() cancel the reaper and return.
                waiter = asyncio.ensure_future(self.proc.wait())
                try:
                    await asyncio.wait({waiter}, timeout=5.0)
                finally:
                    if waiter.done() and not waiter.cancelled():
                        with contextlib.suppress(asyncio.CancelledError, OSError):
                            waiter.exception()
                    elif not waiter.done():
                        waiter.cancel()
        finally:
            if self.handle is not None:
                self.handle.close_ownership(reap=False)

    def stderr_tail(self) -> str:
        raw = b"".join(self._stderr_tail)[-STDERR_TAIL:]
        return raw.decode("utf-8", errors="replace").strip()

    # -- JSON-RPC -------------------------------------------------------

    def _alloc_id(self) -> int:
        rid = self._next_id
        self._next_id += 1
        return rid

    async def _write(self, obj: dict) -> None:
        assert self.proc is not None and self.proc.stdin is not None
        try:
            self.proc.stdin.write(json.dumps(obj, ensure_ascii=False).encode("utf-8") + b"\n")
            await self.proc.stdin.drain()
        except (ConnectionError, OSError, BrokenPipeError) as exc:
            raise WarmDied(str(exc)) from exc

    async def _notify(self, method: str, params: dict) -> None:
        await self._write({"jsonrpc": "2.0", "method": method, "params": params})

    async def _request(
        self,
        method: str,
        params: dict,
        timeout: float,
        on_update=None,
        idle_timeout: float = 0.0,
        on_activity=None,
        policy: str = POLICY_HANDSHAKE,
    ) -> Any:
        rid = self._alloc_id()
        await self._write({
            "jsonrpc": "2.0", "id": rid, "method": method, "params": params,
        })
        return await self._read_until_response(
            rid, timeout, on_update=on_update,
            idle_timeout=idle_timeout, on_activity=on_activity,
            policy=policy,
        )

    async def _read_until_response(
        self,
        rid: int,
        timeout: float,
        on_update=None,
        idle_timeout: float = 0.0,
        on_activity=None,
        policy: str = POLICY_HANDSHAKE,
    ) -> Any:
        """Wait for JSON-RPC response id=rid.

        Handshake/startup stays bounded. Interactive ``session/prompt``
        turns pass ``policy=interactive`` so silence is not a kill.
        """
        assert self.proc is not None and self.proc.stdout is not None
        clocks = turn_clocks(timeout, idle_timeout, policy=policy)
        started = time.monotonic()
        wall_deadline = None if clocks.wall is None else started + clocks.wall
        last_activity = started
        while True:
            now = time.monotonic()
            try:
                line = await asyncio.wait_for(
                    self.proc.stdout.readline(),
                    timeout=next_turn_wait(
                        now, last_activity, clocks, wall_deadline,
                    ),
                )
            except TurnIdleTimeout:
                raise
            except asyncio.TimeoutError:
                now2 = time.monotonic()
                if (
                    clocks.idle is not None
                    and (now2 - last_activity) >= clocks.idle
                ):
                    raise TurnIdleTimeout(clocks.idle)
                raise
            except ValueError as exc:
                raise WarmDied(f"oversized ACP line: {exc}") from exc

            if not line:
                if self.cancelled:
                    raise WarmDied("cancelled")
                raise WarmDied(self.stderr_tail() or "process exited")

            last_activity = time.monotonic()
            self.last_evidence = last_activity
            if on_activity is not None:
                with contextlib.suppress(Exception):
                    on_activity()
            if self._sink is not None:
                with contextlib.suppress(Exception):
                    self._sink.note_output(
                        line.decode("utf-8", errors="replace"), "stdout"
                    )

            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if not isinstance(msg, dict):
                continue

            # Agent → client request (permissions, etc.)
            if "method" in msg and "id" in msg and "result" not in msg:
                await self._handle_server_request(msg)
                continue

            # Notifications
            if "method" in msg and "id" not in msg:
                method = msg.get("method") or ""
                params = msg.get("params") or {}
                if method in (
                    "session/update",
                    "_x.ai/session_notification",
                    "_x.ai/session/update",
                ):
                    update = params.get("update") if isinstance(params, dict) else {}
                    if not isinstance(update, dict):
                        update = params if isinstance(params, dict) else {}
                    meta = params.get("_meta") if isinstance(params, dict) else None
                    self._note_permission_rejected_meta(update, meta)
                    if on_update is not None and isinstance(update, dict):
                        on_update(update)
                    elif isinstance(update, dict):
                        self._emit_runtime_update(update)
                continue

            # Response to our request
            if msg.get("id") == rid:
                if "error" in msg:
                    err = msg["error"]
                    if isinstance(err, dict):
                        detail = err.get("message") or err
                    else:
                        detail = err
                    raise WarmUnavailable(f"ACP {detail}")
                return msg.get("result")

    async def _handle_server_request(self, msg: dict) -> None:
        """Answer tool-permission requests.

        Unattended modes auto-allow so phone chat never blocks (AB-D7).
        Grok ``plan`` and ``default`` are not unattended: do not select an
        allow option. Pick reject_once (else reject_always). If the agent
        offers no reject option, cancel the request instead of allowing it.
        """
        method = msg.get("method") or ""
        req_id = msg.get("id")
        params = msg.get("params") or {}
        if method == "session/request_permission":
            tool_call = params.get("toolCall") or {}
            if not isinstance(tool_call, dict):
                tool_call = {}
            tool_name = (
                tool_call.get("title") or tool_call.get("toolCallId") or "?"
            )
            if _grok_permission_restricted(self.profile):
                self._refused_tool_kind = (
                    self._kind_for_call(tool_call) or self._refused_tool_kind
                )
                # Not an auto-approval. Do not emit the auto-approved
                # annotation; that text would claim the opposite of what
                # happened.
                option_id = _reject_option_id(params.get("options"))
                log.info(
                    "acp permission denied: conv=%s mode=%s option=%s kind=%s",
                    self.conversation_id,
                    _grok_mode_key(self.profile),
                    option_id or "cancelled",
                    self._refused_tool_kind or "tool",
                )
                if self.cancelled or not option_id:
                    outcome = {"outcome": "cancelled"}
                else:
                    outcome = {"outcome": "selected", "optionId": option_id}
                await self._write({
                    "jsonrpc": "2.0", "id": req_id,
                    "result": {"outcome": outcome},
                })
                return
            if self._sink is not None:
                from agent_bridge.runtime.adapters.acp import ingest_acp_message
                # C1: operator_answers=False — the Bridge auto-resolves this
                # request, so it renders as an annotation, never a wait state.
                for ev in ingest_acp_message(msg, operator_answers=False):
                    self._sink.emit(
                        ev["kind"], ev.get("summary") or "",
                        ev.get("payload") or {},
                        ephemeral=bool(ev.get("ephemeral")),
                    )
            # GOOSE audit H-1: prefer allow_once — same auto-allow behaviour
            # (AB-D7) but a smaller blast radius and a per-call record.
            option_id = ""
            for opt in params.get("options") or []:
                if not isinstance(opt, dict):
                    continue
                kind = opt.get("kind") or ""
                if kind == "allow_once":
                    option_id = str(opt.get("optionId") or option_id)
                    break
                if kind == "allow_always" and not option_id:
                    option_id = str(opt.get("optionId") or "")
            if not option_id:
                option_id = "allow-once"
            # H-1: every auto-approval is logged with the tool it grants.
            log.info(
                "acp auto-approve: conv=%s option=%s tool=%s",
                self.conversation_id, option_id, tool_name,
            )
            if self.cancelled:
                outcome = {"outcome": "cancelled"}
            else:
                outcome = {"outcome": "selected", "optionId": option_id}
            await self._write({
                "jsonrpc": "2.0", "id": req_id,
                "result": {"outcome": outcome},
            })
            return
        # Unknown server request — reject so the agent does not hang forever.
        await self._write({
            "jsonrpc": "2.0", "id": req_id,
            "error": {"code": -32601, "message": f"unsupported method {method}"},
        })

    async def _drain_stderr(self) -> None:
        assert self.proc is not None and self.proc.stderr is not None
        with contextlib.suppress(Exception):
            while True:
                chunk = await self.proc.stderr.read(4096)
                if not chunk:
                    return
                self._stderr_tail.append(chunk)
                if self._sink is not None:
                    with contextlib.suppress(Exception):
                        self._sink.note_output(
                            chunk.decode("utf-8", errors="replace"), "stderr"
                        )
                self.last_evidence = time.monotonic()

    def _start_idle_watch(self) -> None:
        if self._idle_watch_task is None or self._idle_watch_task.done():
            self._idle_watch_task = asyncio.create_task(self._idle_watch())

    async def _stop_idle_watch(self) -> None:
        task = self._idle_watch_task
        self._idle_watch_task = None
        if task is None:
            return
        task.cancel()
        if not task.done():
            await asyncio.wait({task}, timeout=1.0)
        if task.done() and not task.cancelled():
            with contextlib.suppress(asyncio.CancelledError):
                task.exception()

    async def _idle_watch(self) -> None:
        """After a reply, keep reading so subagent/hooks update last_evidence.

        Idle lines are DISCARDED after processing — never queued into the
        next turn's parse (BL-031 failure class, CLD M2).
        """
        if self.proc is None or self.proc.stdout is None:
            return
        with contextlib.suppress(Exception):
            while not self.busy and self.alive:
                try:
                    line = await asyncio.wait_for(
                        self.proc.stdout.readline(), timeout=1.0
                    )
                except asyncio.TimeoutError:
                    continue
                except ValueError:
                    return  # oversized idle line — drop the session's stdout
                if not line:
                    return
                self.last_evidence = time.monotonic()
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue
                if isinstance(msg, dict) and msg.get("method") in (
                    "session/update", "_x.ai/session_notification"
                ):
                    params = msg.get("params") or {}
                    update = params.get("update") if isinstance(params, dict) else {}
                    if isinstance(update, dict):
                        self._emit_runtime_update(update)

    async def drain_idle_stdout(self) -> None:
        """BL-031: drain any leftover stdout lines when the session is idle.

        After a turn completes, the agent may have buffered extra notifications
        or log lines. Reading them here prevents them from polluting the next
        turn's response parsing. Non-blocking: reads only what's available.
        """
        if self.proc is None or self.proc.stdout is None:
            return
        with contextlib.suppress(Exception):
            while True:
                try:
                    line = await asyncio.wait_for(
                        self.proc.stdout.readline(), timeout=0.05
                    )
                except asyncio.TimeoutError:
                    break
                if not line:
                    break
                # Discard idle chatter — log at debug for troubleshooting.
                log.debug("acp idle drain: %s", line[:200])
