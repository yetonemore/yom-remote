"""Warm sessions — persistent CLI processes for fast chat turns.

Headless mode pays full CLI startup on every message. Warm mode keeps ONE hot
process per conversation so replies skip startup and the agent keeps context.

Two wire protocols (kind selects which):

* **stream-json** (claude / qoder) — `-p --input-format stream-json` NDJSON
  (verified Laptop, 2026-07-28, claude 2.1.218 / qodercli 1.1.5).
* **ACP** (grok / goose / hermes) — `grok` ACP stdio (permission mode
  honoured; see `acp_warm.build_acp_args`), `goose acp`, or
  `hermes [-p role] acp --accept-hooks` JSON-RPC. See `acp_warm.py`.

Red lines hold: prompts are one JSON field / ACP text block — never shell.
On warm failure the service falls back to one headless turn on the SAME
session id so context survives (AB-20).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
import uuid
from collections import deque

from agent_bridge.config import BridgeConfig
from agent_bridge.execution_host import ExecutionHostError, ProcessHandle, ProcessHost
from agent_bridge.models import AgentProfile, TurnResult
from agent_bridge.runtime.lifetime import (
    TurnIdleTimeout,
    next_turn_wait,
    stall_message,
    turn_clocks,
)
from agent_bridge.procs import kill_process_tree, profile_process_env
from agent_bridge.runner import check_live_cwd
from agent_bridge.runtime.failures import F

log = logging.getLogger("agent_bridge.warm")

# kind -> executable. Stream-json warm (claude/qoder). Grok uses ACP (see acp_warm).
STREAM_JSON_KINDS = {"claude": "claude", "qoder": "qodercli"}
# Back-compat alias used by older tests / docs.
WARM_KINDS = STREAM_JSON_KINDS
ACP_KINDS = frozenset({"grok", "goose", "hermes"})
# Codex warm via the official openai-codex Python SDK (see codex_warm).
CODEX_SDK_KINDS = frozenset({"codex"})

# Big tool outputs arrive as single NDJSON lines; default 64 KiB would choke.
# GOOSE audit M-6: public names — acp_warm shares these; the underscore
# aliases stay for back-compat only.
STREAM_LIMIT = 16 * 1024 * 1024
STDERR_TAIL = 2048
_REAPER_INTERVAL = 60.0

# Warm process / protocol creation is NOT an interactive model turn. It must
# be bounded independently so a wedged CLI/SDK handshake cannot leave the
# phone in "Starting" forever. Codex SDK cold starts have been observed near
# two minutes, so keep a generous ceiling while remaining finite. This does
# not reintroduce the generic turn wall/silence watchdog removed by issue #25.
WARM_STARTUP_TIMEOUT_S = 180.0
_WARM_STARTUP_POLL_S = 0.10


class WarmUnavailable(Exception):
    """Warm turn could not run (spawn/protocol failure) — fall back headless.

    Carries the last-known CLI session id when the warm process had already
    started (AB-20): the store snapshot may predate the sid the warm session
    generated or captured, and falling back on a different id would fragment
    the conversation context.
    """

    def __init__(self, message: str, agent_session_id: str = ""):
        super().__init__(message)
        self.agent_session_id = agent_session_id


class WarmDied(Exception):
    """Process exited mid-turn without a result event."""


# GOOSE audit M-6: back-compat aliases (acp_warm used to import the private
# names). New code uses the public ones.
_WarmDied = WarmDied
_STREAM_LIMIT = STREAM_LIMIT
_STDERR_TAIL = STDERR_TAIL


def _entry_tokens(entry: dict) -> int:
    """Total tokens attributable to one ``modelUsage`` entry (BL-119).

    Used only to rank entries against each other, so it deliberately sums
    every positive numeric field rather than naming them — the CLI adds new
    token buckets between releases and an unknown bucket should still count.
    ``contextWindow`` is a capacity, not a consumption, and cost fields are
    not token counts, so both are excluded.
    """
    total = 0
    for key, value in entry.items():
        if key == "contextWindow" or "ost" in key:  # contextWindow, costUSD…
            continue
        if isinstance(value, bool):  # bools are ints in Python; not tokens
            continue
        if isinstance(value, (int, float)) and value > 0:
            total += int(value)
    return total


def _normalize_model_id(mid: str) -> str:
    """Strip window qualifiers and dated snapshot suffixes for alias match.

    ``claude-opus-5-5[1m]`` and ``claude-opus-5-5-20251101`` both normalize
    to ``claude-opus-5-5``. Does not treat ``claude-opus-5`` as an alias of
    ``claude-opus-5-5`` — those are different models.
    """
    if not isinstance(mid, str):
        return ""
    name = mid.strip()
    bracket = name.find("[")
    if bracket >= 0:
        name = name[:bracket]
    # Trailing -YYYYMMDD dated snapshot (Anthropic CLI ids).
    if len(name) > 9 and name[-9] == "-" and name[-8:].isdigit():
        name = name[:-9]
    return name


def _is_haiku_helper(mid: str) -> bool:
    """Background title/compaction helpers — never shown as a helper suffix.

    D10 judgement: exclude ``claude-haiku-*`` entirely rather than a token
    threshold. Those entries are CLI background work, not session subagents.
    A haiku *session* still labels as haiku when it is the primary model.
    """
    return _normalize_model_id(mid).startswith("claude-haiku")


def _match_model_usage_key(primary: str, keys: list[str]) -> str | None:
    """Exact key, else normalized alias (``[1m]`` / dated suffix)."""
    if primary in keys:
        return primary
    norm = _normalize_model_id(primary)
    if not norm:
        return None
    matches = [k for k in keys if _normalize_model_id(k) == norm]
    if not matches:
        return None
    if primary in matches:
        return primary
    return sorted(matches)[0]


def _context_window(entry: dict) -> int:
    window = entry.get("contextWindow")
    return int(window) if isinstance(window, (int, float)) and window > 0 else 0


def extract_usage(event: dict, primary_model: str | None = None) -> dict:
    """BL-068: pull token usage out of a stream-json ``result`` event.

    Verified live on Workstation 2026-08-02 (claude -p ... --output-format json):
    the event carries ``usage`` (input/output + cache token counts),
    ``modelUsage.<model>.contextWindow`` and ``total_cost_usd``. claude
    reports it today; qoder shares the protocol family. Every access is
    defensive — a CLI that reports nothing (or a different shape) simply
    yields an empty dict and nothing is displayed.

    D10: ``primary_model`` is the session's own model from the CLI
    ``{"type":"system","subtype":"init"}`` ``model`` field. When it matches
    a ``modelUsage`` key (exact or alias — ``claude-opus-5-5`` vs
    ``claude-opus-5-5[1m]`` / dated suffix), ``model_id`` and the context
    window come from that entry even if a helper (Sonnet subagent) burned
    more tokens. Other non-haiku ``modelUsage`` keys land in
    ``helper_models`` (sorted). Without ``primary_model``, BL-119 still
    picks the largest burner so older call sites stay unchanged.

    Token totals stay aggregate across every model in the turn.
    """
    usage = event.get("usage")
    if not isinstance(usage, dict) or not usage:
        return {}

    def _count(key: str) -> int:
        value = usage.get(key)
        return int(value) if isinstance(value, (int, float)) else 0

    context = 0
    model_id = ""
    helper_models: list[str] = []
    entries: list[tuple[str, dict, int, int]] = []
    model_usage = event.get("modelUsage")
    if isinstance(model_usage, dict):
        # BL-119: the dict keys are model ids, and a single turn reports
        # SEVERAL — the model that did the work plus small helpers the CLI
        # runs in the background (claude-haiku-* for titles and the like).
        # Taking the first key made the winner depend on dict insertion
        # order: 1 turn in 12 displayed "claude-haiku-4-5-20251001" for an
        # Opus turn, and took haiku's 200k contextWindow with it, which is
        # what produced a "2156% ctx" reading on the phone.
        #
        # D10: when the session model is known, that entry is the label
        # even if a subagent burned more tokens. Otherwise keep BL-119 —
        # pick the largest burner — and read id + window off the same entry.
        for mid, entry in model_usage.items():
            if not (isinstance(mid, str) and mid) or not isinstance(entry, dict):
                continue
            tokens = _entry_tokens(entry)
            entries.append((mid, entry, tokens, _context_window(entry)))

    largest_mid = ""
    largest_window = 0
    best_tokens = -1
    for mid, _entry, tokens, window in entries:
        if tokens > best_tokens:
            best_tokens = tokens
            largest_mid = mid
            largest_window = window

    primary = (
        primary_model.strip()
        if isinstance(primary_model, str) and primary_model.strip()
        else ""
    )
    matched_key: str | None = None
    if primary:
        matched_key = _match_model_usage_key(primary, [mid for mid, *_ in entries])
        if matched_key:
            for mid, _entry, _tokens, window in entries:
                if mid == matched_key:
                    model_id = mid
                    context = window
                    break
        else:
            # Known session model, but this result has no matching entry —
            # keep the init id and borrow the largest window only as fallback.
            model_id = primary
            context = largest_window
    else:
        model_id = largest_mid
        context = largest_window

    primary_norm = _normalize_model_id(matched_key or model_id)
    for mid, _entry, tokens, _window in entries:
        if tokens <= 0:
            continue
        if _is_haiku_helper(mid):
            continue
        if mid == model_id or mid == matched_key:
            continue
        if primary_norm and _normalize_model_id(mid) == primary_norm:
            continue
        helper_models.append(mid)
    helper_models.sort()

    # Context fill: the summed counters above cover EVERY model call in the
    # turn (a tool-heavy turn re-reads the whole context each call), so they
    # overshoot the window and the phone showed "ctx n/a". The CLI also lists
    # each call in ``usage.iterations``; the last one is what the context
    # holds right now. Verified on claude 2026-10-03 (stream-json result).
    context_used = 0
    iterations = usage.get("iterations")
    if isinstance(iterations, list) and iterations and isinstance(iterations[-1], dict):
        last = iterations[-1]
        for key in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"):
            value = last.get(key)
            if isinstance(value, (int, float)):
                context_used += int(value)

    cost = event.get("total_cost_usd")
    result = {
        "input_tokens": _count("input_tokens"),
        "output_tokens": _count("output_tokens"),
        "cache_read_tokens": _count("cache_read_input_tokens"),
        "cache_creation_tokens": _count("cache_creation_input_tokens"),
        "context_tokens": context,
        "context_used_tokens": context_used,
        "cost_list_usd": float(cost) if isinstance(cost, (int, float)) else 0.0,
        "usage_source": "cli",
    }
    # BL-099: include model_id when captured — no schema change, just an
    # extra key in the usage_json payload. Missing/empty → omit entirely.
    if model_id:
        result["model_id"] = model_id
    if helper_models:
        result["helper_models"] = helper_models
    chosen: dict = {}
    chosen_id = matched_key or model_id
    for mid, entry, _tokens, _window in entries:
        if mid == chosen_id:
            chosen = entry
            break
    from agent_bridge.telemetry import _positive_amount, from_stream_usage

    credits = event.get("total_credits")
    if _positive_amount(credits) is None:
        credits = usage.get("credits")
    if _positive_amount(credits) is None and chosen:
        credits = chosen.get("credits")
    basis = chosen.get("costBasis") if chosen else ""
    telem = from_stream_usage(
        usage,
        context_window_raw=context,
        context_used=context_used,
        model_id=model_id,
        cost=event.get("total_cost_usd"),
        cost_basis=basis if isinstance(basis, str) else "",
        credits=credits,
    )
    if telem is not None:
        result["telemetry"] = telem
    return result


def build_warm_args(
    profile: AgentProfile, agent_session_id: str
) -> tuple[list[str], str]:
    """Argv for a persistent stream-json process. Returns (args, session_id)."""
    exe = STREAM_JSON_KINDS[profile.kind]
    sid = agent_session_id or str(uuid.uuid4())
    args = [exe, "-p", "--input-format", "stream-json",
            "--output-format", "stream-json"]
    if profile.kind == "claude":
        args.append("--verbose")  # claude requires it with stream-json output
    if agent_session_id:
        args += ["--resume", sid]
    else:
        args += ["--session-id", sid]
    from agent_bridge.surface_roster import launch_model

    model = launch_model(profile)
    if model:
        args += ["--model", model]
    if profile.permission_mode:
        args += ["--permission-mode", profile.permission_mode]
    args += profile.extra_args
    return args, sid


class WarmSession:
    """One hot CLI process bound to one conversation. Single-flight: the
    service's per-conversation lock guarantees send() is never concurrent."""

    def __init__(self, conversation_id: str, profile: AgentProfile):
        self.conversation_id = conversation_id
        self.profile = profile
        self.session_id = ""
        self.last_used = time.monotonic()
        self.busy = False
        self.cancelled = False
        self.defunct = False  # killed (e.g. timeout) but not yet reaped
        self.proc: asyncio.subprocess.Process | None = None
        self.handle: ProcessHandle | None = None
        self._stderr_tail: deque[bytes] = deque(maxlen=32)
        self._stderr_task: asyncio.Task | None = None
        self._idle_watch_task: asyncio.Task | None = None
        self.last_evidence = time.monotonic()
        self._sink = None
        # D10: session model from stream-json system/init ``model`` field.
        self.primary_model = ""

    @property
    def alive(self) -> bool:
        return (not self.defunct and self.proc is not None
                and self.proc.returncode is None)

    async def start(self, agent_session_id: str) -> None:
        args, sid = build_warm_args(self.profile, agent_session_id)
        cwd_error = check_live_cwd(self.profile)
        if cwd_error:
            raise WarmUnavailable(cwd_error)
        try:
            self.handle = await ProcessHost().spawn(
                args,
                cwd=self.profile.cwd,
                env=profile_process_env(
                    self.profile, conversation_id=self.conversation_id
                ),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                limit=STREAM_LIMIT,
            )
            self.proc = self.handle.proc
        except ExecutionHostError as exc:
            raise WarmUnavailable(str(exc)) from exc
        self.session_id = sid
        self._stderr_task = asyncio.create_task(self._drain_stderr())
        log.info("warm session up: conv=%s agent=%s pid=%s",
                 self.conversation_id, self.profile.id, self.proc.pid)

    async def send(
        self,
        prompt: str,
        timeout: float,
        on_chunk=None,
        idle_timeout: float = 0.0,
        on_activity=None,
        sink=None,
    ) -> TurnResult:
        assert self.proc is not None and self.proc.stdin is not None
        payload = json.dumps({
            "type": "user",
            "message": {"role": "user",
                        "content": [{"type": "text", "text": prompt}]},
        })
        started = time.monotonic()
        clocks = turn_clocks(timeout, idle_timeout, policy="interactive")
        wall_deadline = None if clocks.wall is None else started + clocks.wall
        last_activity = started
        await self._stop_idle_watch()
        self.busy = True
        self._sink = sink
        self._pending_rate = None
        self._pending_ratio = None
        try:
            try:
                self.proc.stdin.write(payload.encode("utf-8") + b"\n")
                await self.proc.stdin.drain()
            except (ConnectionError, OSError, BrokenPipeError) as exc:
                raise WarmDied(str(exc)) from exc

            while True:
                now = time.monotonic()
                try:
                    line = await asyncio.wait_for(
                        self.proc.stdout.readline(),
                        timeout=next_turn_wait(
                            now, last_activity, clocks, wall_deadline,
                        ),
                    )
                except TurnIdleTimeout as exc:
                    return self._idle_timeout_result(exc.idle_s, started)
                except asyncio.TimeoutError:
                    now2 = time.monotonic()
                    if (
                        clocks.idle is not None
                        and (now2 - last_activity) >= clocks.idle
                    ):
                        return self._idle_timeout_result(clocks.idle, started)
                    return self._timeout_result(timeout, started)
                except ValueError as exc:  # line exceeded STREAM_LIMIT
                    raise WarmDied(f"oversized stream-json line: {exc}") from exc

                if not line:  # EOF — process died (or was cancelled)
                    if self.cancelled:
                        return TurnResult(
                            ok=False, reply="", warm=True,
                            agent_session_id=self.session_id,
                            duration_s=time.monotonic() - started,
                            failure_class=F.CANCELLED,
                            error="Turn cancelled.",
                        )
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
                    event = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(event, dict):
                    continue
                # C2: fold the session handshake into the capability manifest.
                # D10: capture the session model even when no sink is attached
                # so extract_usage can label the turn as the session, not a
                # helper that burned more tokens.
                if (
                    event.get("type") == "system"
                    and event.get("subtype") == "init"
                ):
                    model = event.get("model")
                    if isinstance(model, str) and model.strip():
                        self.primary_model = model.strip()
                    if self._sink is not None:
                        with contextlib.suppress(Exception):
                            self._sink.note_handshake({
                                "session_id": event.get("session_id") or "",
                                "permission_mode": event.get("permissionMode") or "",
                                "capabilities": event.get("capabilities") or [],
                            })
                from agent_bridge.telemetry import (
                    rate_limit_from_event, ratio_from_event,
                )

                if event.get("type") == "rate_limit_event":
                    parsed_rate = rate_limit_from_event(event)
                    if parsed_rate is not None:
                        self._pending_rate = parsed_rate
                seen_ratio = ratio_from_event(event)
                if seen_ratio is not None:
                    self._pending_ratio = seen_ratio
                # The result event is emitted after usage is folded in, so
                # the run snapshot gets the same object the message stores.
                if event.get("type") != "result":
                    self._emit_runtime_event(event)
                sid = event.get("session_id")
                if isinstance(sid, str) and sid:
                    self.session_id = sid
                # Stream partial text to SSE listeners (BL-032). The
                # stream-json protocol emits assistant content blocks as
                # {"type": "assistant", "message": {"content": [...]}} events
                # before the final {"type": "result"}.
                if on_chunk is not None and event.get("type") == "assistant":
                    msg = event.get("message") or {}
                    blocks = list(msg.get("content") or [])
                    if isinstance(event.get("content"), list):
                        blocks.extend(event["content"])
                    for block in blocks:
                        if isinstance(block, dict) and block.get("type") == "text":
                            txt = block.get("text") or ""
                            if txt:
                                on_chunk(txt)
                if event.get("type") == "result":
                    is_error = bool(event.get("is_error"))
                    reply = str(event.get("result") or "")
                    # BL-068: the usage payload already arrives inside this
                    # event — capture it instead of discarding it.
                    from agent_bridge.telemetry import with_rate_limit, with_ratio

                    usage_fields = with_ratio(
                        with_rate_limit(
                            extract_usage(
                                event, primary_model=self.primary_model or None
                            ),
                            getattr(self, "_pending_rate", None),
                        ),
                        getattr(self, "_pending_ratio", None),
                    )
                    self._emit_runtime_event(
                        event, telemetry=usage_fields.get("telemetry")
                    )
                    # exit_code stays None on protocol-level agent errors: the
                    # process did not exit, so resume recovery (C7) must not
                    # fire off error text that merely mentions "session" (AB-25).
                    return TurnResult(
                        ok=not is_error,
                        reply=reply if not is_error else "",
                        agent_session_id=self.session_id,
                        duration_s=time.monotonic() - started,
                        exit_code=0 if not is_error else None,
                        failure_class="" if not is_error else F.AGENT_ERROR,
                        error=(reply or "agent reported an error")
                              if is_error else "",
                        warm=True,
                        **usage_fields,
                    )
        finally:
            self.busy = False
            self.last_used = time.monotonic()
            self.last_evidence = time.monotonic()
            self._sink = None
            self._start_idle_watch()

    def _timeout_result(self, timeout: float, started: float) -> TurnResult:
        # Same semantics as headless (AB-D12): kill, report, never re-run.
        self.defunct = True
        self.kill()
        return TurnResult(
            ok=False, reply="", warm=True,
            agent_session_id=self.session_id,
            duration_s=time.monotonic() - started,
            failure_class=F.HARD_CEILING,
            # BL-137/BL-138: absolute wall (last resort).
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

    def _emit_runtime_event(self, event: dict, telemetry: dict | None = None) -> None:
        sink = self._sink
        if sink is None:
            return
        from agent_bridge.runtime.adapters.stream_json import ingest_stream_json_event

        for ev in ingest_stream_json_event(event):
            payload = dict(ev.get("payload") or {})
            if telemetry:
                payload["telemetry"] = telemetry
            sink.emit(
                ev["kind"], ev.get("summary") or "", payload,
                ephemeral=bool(ev.get("ephemeral")),
            )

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
        """Idle stdout drain: late background output refreshes the evidence
        clock, but idle lines are DISCARDED — replaying them into the next
        turn's parser was the BL-031 failure class (CLD M2)."""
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
                if self._sink is None:
                    continue  # no active run — evidence only, discard content
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if isinstance(event, dict):
                    self._emit_runtime_event(event)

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
        # Checked against the raw process, not `alive`: defunct is set BEFORE
        # killing on the timeout/cancel paths, and `alive` is false by then.
        # Tree kill (BL-026): the CLIs spawn node workers that would survive
        # a plain proc.kill() on Windows.
        if self._stderr_task is not None:
            self._stderr_task.cancel()
        if self.handle is not None:
            self.handle.terminate_tree()
        else:
            kill_process_tree(self.proc)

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

    async def _drain_stderr(self) -> None:
        assert self.proc is not None and self.proc.stderr is not None
        with contextlib.suppress(Exception):
            while True:
                chunk = await self.proc.stderr.read(4096)
                if not chunk:
                    return
                self._stderr_tail.append(chunk)


class WarmSessionManager:
    """Hot process pool: one warm session per conversation, with an idle
    reaper so abandoned phone chats do not pin CLI processes forever.

    BL-141: no process-count cap by default (warm_max_sessions = 0) — the
    idle reaper bounds resource use, and a hard cap only forced active
    conversations onto slow headless fallback. A cap > 0 re-enables the
    old LRU eviction for tight machines.

    Sessions are either stream-json (WarmSession) or ACP (AcpWarmSession).
    """

    def __init__(self, config: BridgeConfig):
        self.config = config
        self.sessions: dict[str, object] = {}
        self._reaper_task: asyncio.Task | None = None
        self._reaper_interval = _REAPER_INTERVAL
        # Optional: ChatService installs a callback(conv_id) -> bool that
        # is True when an open runtime run or fresh evidence must survive.
        self.protect_check = None
        # Optional: ChatService installs a callback(conv_id) -> bool for an
        # operator Stop accepted while a new warm session is still starting.
        # A session is intentionally registered only after start succeeds,
        # so the ordinary cancel path cannot see it during that window.
        self.cancel_check = None

    @staticmethod
    def supports(profile: AgentProfile) -> bool:
        return (
            profile.kind in STREAM_JSON_KINDS
            or profile.kind in ACP_KINDS
            or profile.kind in CODEX_SDK_KINDS
        )

    def is_warm(self, conversation_id: str) -> bool:
        sess = self.sessions.get(conversation_id)
        return bool(sess and getattr(sess, "alive", False))

    def hot_count(self) -> int:
        """Live warm processes right now (health endpoint, BL-005)."""
        return sum(
            1 for s in self.sessions.values() if getattr(s, "alive", False)
        )

    def _make_session(self, conversation_id: str, profile: AgentProfile):
        if profile.kind in ACP_KINDS:
            from agent_bridge.acp_warm import AcpWarmSession
            return AcpWarmSession(conversation_id, profile)
        if profile.kind in CODEX_SDK_KINDS:
            from agent_bridge.codex_warm import CodexWarmSession
            return CodexWarmSession(conversation_id, profile)
        return WarmSession(conversation_id, profile)

    async def _start_session_guarded(
        self,
        conversation_id: str,
        sess,
        agent_session_id: str,
        started: float,
    ) -> TurnResult | None:
        """Start one warm backend with real Stop semantics and a finite guard.

        The session stays private until startup succeeds, so no other caller
        can mistake a half-started backend for a hot session. Because that also
        means ``cancel()`` cannot see it yet, this helper races startup against
        ChatService's spawn-window cancel flag directly. A cancelled or timed-
        out startup never dispatches the user prompt.
        """
        task = asyncio.create_task(sess.start(agent_session_id))
        deadline = time.monotonic() + WARM_STARTUP_TIMEOUT_S
        try:
            while True:
                cancel_check = self.cancel_check
                if callable(cancel_check) and cancel_check(conversation_id):
                    sid = getattr(sess, "session_id", "") or agent_session_id
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
                    setattr(sess, "defunct", True)
                    with contextlib.suppress(Exception):
                        await sess.close()
                    return TurnResult(
                        ok=False,
                        reply="",
                        agent_session_id=sid,
                        duration_s=time.monotonic() - started,
                        error="Turn cancelled.",
                        failure_class=F.CANCELLED,
                        warm=True,
                    )

                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    sid = getattr(sess, "session_id", "") or agent_session_id
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
                    setattr(sess, "defunct", True)
                    with contextlib.suppress(Exception):
                        await sess.close()
                    raise WarmUnavailable(
                        f"warm startup timed out after {int(WARM_STARTUP_TIMEOUT_S)}s",
                        agent_session_id=sid,
                    )

                done, _pending = await asyncio.wait(
                    {task},
                    timeout=min(_WARM_STARTUP_POLL_S, remaining),
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if task in done:
                    await task
                    # Close the final race: Stop can arrive between the last
                    # poll and successful startup. Never send the prompt then.
                    cancel_check = self.cancel_check
                    if callable(cancel_check) and cancel_check(conversation_id):
                        sid = getattr(sess, "session_id", "") or agent_session_id
                        setattr(sess, "defunct", True)
                        with contextlib.suppress(Exception):
                            await sess.close()
                        return TurnResult(
                            ok=False,
                            reply="",
                            agent_session_id=sid,
                            duration_s=time.monotonic() - started,
                            error="Turn cancelled.",
                            failure_class=F.CANCELLED,
                            warm=True,
                        )
                    return None
        except asyncio.CancelledError:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            with contextlib.suppress(Exception):
                await sess.close()
            raise
        except Exception:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            with contextlib.suppress(Exception):
                await sess.close()
            raise

    async def run_turn(
        self,
        conversation_id: str,
        profile: AgentProfile,
        prompt: str,
        agent_session_id: str,
        on_chunk=None,
        on_activity=None,
        sink=None,
    ) -> TurnResult:
        started = time.monotonic()
        if not self.supports(profile):
            raise WarmUnavailable(f"kind {profile.kind!r} has no warm mode")
        self._ensure_reaper()

        sess = self.sessions.get(conversation_id)
        if sess is not None and (
            not getattr(sess, "alive", False)
            or getattr(sess, "profile").id != profile.id
        ):
            await self._close_one(conversation_id)
            sess = None
        if sess is None:
            await self._evict_over_cap()
            sess = self._make_session(conversation_id, profile)
            startup_result = await self._start_session_guarded(
                conversation_id, sess, agent_session_id, started
            )
            if startup_result is not None:
                return startup_result
            # C3: close the spawn-window race deterministically.  A Stop can
            # be accepted while start() is waiting on a slow CLI/SDK
            # handshake.  The guarded starter now cancels the actual startup
            # task; retain this post-start check as an additional race fence.
            cancel_check = self.cancel_check
            if callable(cancel_check) and cancel_check(conversation_id):
                sid = getattr(sess, "session_id", "") or agent_session_id
                setattr(sess, "defunct", True)
                with contextlib.suppress(Exception):
                    await sess.close()
                return TurnResult(
                    ok=False,
                    reply="",
                    agent_session_id=sid,
                    duration_s=time.monotonic() - started,
                    error="Turn cancelled.",
                    failure_class=F.CANCELLED,
                    warm=True,
                )
            self.sessions[conversation_id] = sess

        try:
            # Interactive turns: no generic wall or silence kill.
            result = await sess.send(  # type: ignore[union-attr]
                prompt,
                profile.timeout,
                on_chunk=on_chunk,
                idle_timeout=float(getattr(profile, "idle_timeout", 0) or 0),
                on_activity=on_activity,
                sink=sink,
            )
        except WarmDied as exc:
            sid = getattr(sess, "session_id", "") or ""
            await self._close_one(conversation_id)
            raise WarmUnavailable(
                f"warm process died: {exc}", agent_session_id=sid
            ) from exc
        except WarmUnavailable as exc:
            # Protocol errors mid-turn: drop the hot process and fall back
            # headless on the last-known sid (AB-20). start() failures never
            # land in self.sessions (registered only after start succeeds).
            sid = (
                getattr(exc, "agent_session_id", "")
                or getattr(sess, "session_id", "")
                or ""
            )
            if conversation_id in self.sessions:
                await self._close_one(conversation_id)
            if not getattr(exc, "agent_session_id", ""):
                raise WarmUnavailable(str(exc), agent_session_id=sid) from exc
            raise
        if getattr(sess, "defunct", False):
            await self._close_one(conversation_id)
        return result

    async def cancel(self, conversation_id: str) -> bool:
        """Kill an in-flight warm turn. True when something was cancelled."""
        sess = self.sessions.get(conversation_id)
        if sess is None or not getattr(sess, "busy", False):
            return False
        # Same teardown as timeout (AB-22): defunct first so `alive` is false
        # immediately and run_turn closes the session after send() settles —
        # the next message always cold-starts a fresh process on the same
        # store sid (`--resume` / session/load), never reuses a killed one.
        request_cancel = getattr(sess, "request_cancel", None)
        if callable(request_cancel):
            # Same bound as ACP stdin.drain(): a session that waits on a
            # peer before it kills must not pin Stop. 1.5s leaves the 1.0s
            # notify its chance, then the tree kill still runs.
            try:
                await asyncio.wait_for(request_cancel(), timeout=1.5)
            except asyncio.TimeoutError:
                sess.cancelled = True  # type: ignore[attr-defined]
                sess.defunct = True  # type: ignore[attr-defined]
                kill = getattr(sess, "kill", None)
                if callable(kill):
                    kill()
        else:
            sess.cancelled = True  # type: ignore[attr-defined]
            sess.defunct = True  # type: ignore[attr-defined]
            sess.kill()  # type: ignore[attr-defined]
        return True

    async def drop(self, conversation_id: str) -> None:
        """Close a conversation's warm session (deleted / abandoned chat) —
        public API for AB-21, so callers never reach into _close_one."""
        await self._close_one(conversation_id)

    async def close_all(self) -> None:
        if self._reaper_task is not None:
            self._reaper_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._reaper_task
            self._reaper_task = None
        for conv_id in list(self.sessions):
            await self._close_one(conv_id)

    # -- internals ------------------------------------------------------

    async def _close_one(self, conversation_id: str, expect: object = None) -> None:
        """Close a session. When *expect* is given, only close the exact
        object — if someone already replaced it under the same key, skip
        (CLD audit §7 P1: key-vs-identity race)."""
        sess = self.sessions.get(conversation_id)
        if sess is None:
            return
        if expect is not None and sess is not expect:
            return  # someone replaced it — not ours to kill
        self.sessions.pop(conversation_id, None)
        await sess.close()  # type: ignore[union-attr]
        log.info("warm session closed: conv=%s", conversation_id)

    async def _evict_over_cap(self) -> None:
        cap = self.config.warm_max_sessions
        if cap <= 0:
            return  # BL-141: unlimited — the idle reaper is the only bound
        idle = sorted(
            (s for s in self.sessions.values() if not getattr(s, "busy", False)),
            key=lambda s: getattr(s, "last_used", 0.0),
        )
        while len(self.sessions) >= cap and idle:
            victim = idle.pop(0)
            # CLD audit §7 P1: recheck busy immediately before the kill —
            # a session may have gone busy during a prior await.
            if getattr(victim, "busy", False):
                continue
            await self._close_one(
                getattr(victim, "conversation_id"), expect=victim
            )
        if len(self.sessions) >= cap:
            # Every session is mid-turn: refuse instead of silently exceeding
            # the advertised cap — the service falls back to one headless
            # turn on the same sid (AB-23 / AB-D20).
            raise WarmUnavailable(
                "all warm session slots are busy — cap "
                f"{cap} reached"
            )

    def _ensure_reaper(self) -> None:
        if self._reaper_task is None or self._reaper_task.done():
            self._reaper_task = asyncio.create_task(self._reap_idle_loop())

    async def _reap_idle_loop(self) -> None:
        while True:
            await asyncio.sleep(self._reaper_interval)
            cutoff = time.monotonic() - self.config.warm_idle_s
            for conv_id, sess in list(self.sessions.items()):
                if getattr(sess, "busy", False):
                    continue
                if getattr(sess, "alive", False) and self._protect_from_reap(sess):
                    continue
                if (
                    getattr(sess, "last_used", 0.0) < cutoff
                    or not getattr(sess, "alive", False)
                ):
                    # last_used is the last *turn reply*. last_evidence /
                    # descendants / open-run protect post-reply subagents.
                    age = time.monotonic() - getattr(sess, "last_used", 0.0)
                    log.info(
                        "idle-reap %s last_used_age=%.0fs warm_idle_s=%.0fs "
                        "busy=%s alive=%s",
                        conv_id,
                        age,
                        self.config.warm_idle_s,
                        getattr(sess, "busy", False),
                        getattr(sess, "alive", False),
                    )
                    # CLD audit §7 P1: pass expect=sess so a replacement
                    # that landed during the sleep is never killed.
                    await self._close_one(conv_id, expect=sess)

    def _protect_from_reap(self, sess) -> bool:
        """True when a non-busy session must not be idle-reaped."""
        now = time.monotonic()
        idle_s = float(self.config.warm_idle_s or 0)
        last_ev = float(getattr(sess, "last_evidence", 0.0) or 0.0)
        if idle_s > 0 and last_ev and (now - last_ev) < idle_s:
            return True
        check = self.protect_check
        conv_id = getattr(sess, "conversation_id", "")
        if callable(check) and conv_id and check(conv_id):
            return True
        proc = getattr(sess, "proc", None)
        pid = getattr(proc, "pid", None) if proc is not None else None
        # C4: cross-platform seam. Unknown truth protects (conservative).
        return _has_live_descendants(pid)


def _has_live_descendants(pid: int | None) -> bool:
    """True when *pid* has live descendants OR the truth is unavailable.

    Linux: recursive non-blocking /proc reads. Windows: ctypes Toolhelp32
    seam. Any probe failure degrades to protection — never reap a session
    merely because descendant truth could not be established (C4).
    """
    from agent_bridge.runtime.descendants import descendant_protects

    return descendant_protects(pid)
