"""Agent runner — one headless CLI turn per chat message.

The bridge never opens a raw terminal for the phone. Each user message becomes
one non-interactive CLI invocation (`grok -p` / `claude -p`); conversation
continuity comes from the CLI's own session store (`--session-id` on the first
turn, `--resume <id>` afterwards). Prompts are passed as a single argv element
(no shell interpolation), so chat text cannot inject shell commands.

provider_mode=mock short-circuits everything with a canned echo so tests and
default dev runs never spawn real agents (harness rule: mock providers in CI).

Track B integration changes vs the GRK candidate:
- B1 (CLD): unattended wall still covers PROCESS EXIT after pipe EOF;
  interactive chat turns no longer use a generic Bridge wall (issue #25);
- C5/M2: headless streams spawn with ``limit=STREAM_LIMIT`` and a chunked
  line pump with a bounded partial buffer — one >64 KB JSON line can no
  longer terminate reading, split into fake events, or explode memory;
- C6: CR-only output is sampled into the native tail so progress bars stay
  visible and bounded;
- A6/CLD-B2: claude/qoder headless use ``--output-format stream-json``
  (LIVE-VERIFIED on Server 2026-08-18 for both exact argvs) with assistant-text
  accumulation — a missing ``result`` envelope is a typed
  ``adapter_failure``, never a silent empty success; plain-text output is
  still honored when a CLI answers with text;
- C9: every failure path carries a typed ``failure_class``.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import logging
import os
import re
import time
import uuid
from pathlib import Path

from agent_bridge.config import BridgeConfig
from agent_bridge.runtime.lifetime import (
    TurnIdleTimeout,
    next_turn_wait,
    stall_message,
    turn_clocks,
    wait_timeout,
)
from agent_bridge.execution_host import (
    ExecutionHostError,
    ProcessHost,
    prompt_channel_for,
    resolve_native_executable,
    win_pid_alive,
)
from agent_bridge.models import AgentProfile, TurnResult
from agent_bridge.procs import hermes_argv_parts, profile_process_env
from agent_bridge.runtime.failures import F
from agent_bridge.runtime.text import append_visible_text

log = logging.getLogger("agent_bridge.runner")

# stdout tail kept when a CLI fails, so the chat shows a useful error.
_ERR_TAIL = 800
# Phone bubbles never get the raw tail — only a short human line.
_PUBLIC_ERR_MAX = 280
_AGY_INCOMPLETE = (
    "The agent did not return a final reply. Retry the last message."
)
_AGY_UNUSABLE = (
    "The agent did not return a usable reply. Retry the last message."
)
# Internal runtime / native stream markers must never reach the phone bubble.
# ``failure_kind`` is a runtime_runs column. Naming it in a sentence is not a
# dump. It is a dump only when it is a JSON key, including a row after a
# short prefix. A leading "[" (a Markdown link or "[Finding]") is not enough.
_TELEMETRY_MARKERS = (
    "process_alive",
    "native_output",
    "step_update",
    "step_type",
    '"event":',
    '"type": "init"',
)
_COLUMN_MARKERS = (
    "failure_kind",
)
_FAILURE_KIND_KEY_RE = re.compile(r"""["']failure_kind["']\s*:""")

# Bounded retention for streamed bytes. The reply is extracted from the TAIL
# of stdout, so keeping the last bytes preserves the answer of very chatty
# workers while capping memory (DSVP L4).
_STDOUT_KEEP = 8 * 1024 * 1024
_STDERR_KEEP = 64 * 1024
# A single line may legitimately be huge (tool output JSON), but a partial
# line above this cap without a newline is treated as pathological and
# resynced with a typed malformed event instead of buffered forever.
_PARTIAL_CAP = 1 * 1024 * 1024
# CR-progress sampling cadence into the native tail (C6).
_PARTIAL_SAMPLE_S = 1.0

# kind -> (executable, --output-format value). Each CLI spells the plain-text
# format differently; do not "unify" (see docs/CLI-CONTRACT.md).
# Antigravity (`agy`) is handled separately — different session flags + JSON
# envelope (no --session-id/--resume; no Claude-style stream-json warm input).
# claude/qoder headless stream-json: LIVE-VERIFIED on Server 2026-08-18
# (init → assistant blocks → result; exit 0). grok stays plain text
# (OPAQUE-BUT-LIVE — no wire evidence for a structured grok -p format).
_HEADLESS_CLIS = {
    "grok": ("grok", "plain"),
    "claude": ("claude", "stream-json"),
    "qoder": ("qodercli", "stream-json"),
}
# Kinds whose headless stdout is parsed as Claude-shaped stream-json.
_STREAM_JSON_HEADLESS = frozenset({"claude", "qoder"})

# Codex permission_mode values that mean "phone unattended — never prompt".
_CODEX_UNATTENDED = frozenset({
    "skip",
    "auto",
    "dontask",
    "dont_ask",
    "bypasspermissions",
    "bypass_permissions",
    "dangerously-bypass-approvals-and-sandbox",
    "danger",
})

# permission_mode values that mean "phone unattended — never prompt".
_AGY_SKIP_PERMS = frozenset({
    "skip",
    "auto",
    "dontask",
    "dont_ask",
    "bypasspermissions",
    "bypass_permissions",
    "acceptedits",
    "accept_edits",
    "dangerously-skip-permissions",
})

# agy 1.1.27 `--print-timeout` is a Go duration with default 5m0s and no
# documented disable. Server 2026-09-08: `0` / `1s` both died with
# "timeout waiting for response"; `30s` completed `AG: PONG`. Leftover
# host extra_args of 30m/60m are ordinary elapsed walls (issue #25).
# Inject a long duration so print-mode cannot kill healthy native work.
AGY_PRINT_TIMEOUT = "168h"


def _strip_flag(argv: list[str], flag: str) -> list[str]:
    """Drop ``flag`` and its following value (or ``flag=value``) from argv."""
    out: list[str] = []
    skip = False
    prefix = flag + "="
    for item in argv:
        if skip:
            skip = False
            continue
        if item == flag:
            skip = True
            continue
        if item.startswith(prefix):
            continue
        out.append(item)
    return out


class _BoundedBuf:
    """Tail-preserving byte buffer: memory stays capped, last bytes survive."""

    __slots__ = ("_parts", "_total", "_cap")

    def __init__(self, cap: int):
        self._parts: list[bytes] = []
        self._total = 0
        self._cap = cap

    def add(self, data: bytes) -> None:
        if not data:
            return
        self._parts.append(data)
        self._total += len(data)
        if self._total > self._cap:
            while self._total > self._cap and len(self._parts) > 1:
                self._total -= len(self._parts.pop(0))

    def text(self) -> str:
        return b"".join(self._parts).decode("utf-8", errors="replace")


def parse_agy_json(stdout: str, fallback_sid: str = "") -> tuple[str, str, str]:
    """Parse agy --output-format json stdout.

    Returns (reply_text, conversation_id, error_or_empty).
    On non-JSON stdout, returns the raw text and fallback_sid (no error).
    """
    text = (stdout or "").strip()
    if not text:
        return "(agent returned no text)", fallback_sid, ""
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return text, fallback_sid, ""
    if not isinstance(data, dict):
        return text, fallback_sid, ""

    reply = data.get("response")
    if reply is None:
        reply = data.get("result")
    if reply is None:
        reply = text
    if not isinstance(reply, str):
        reply = str(reply)
    reply = reply.strip() or "(agent returned no text)"

    cid = data.get("conversation_id") or fallback_sid
    if not isinstance(cid, str):
        cid = str(cid) if cid else fallback_sid

    status = str(data.get("status") or "").upper()
    if status and status not in ("SUCCESS", "OK", ""):
        err = data.get("error") or data.get("message") or f"agy status={status}"
        return reply, cid, user_visible_error(str(err))
    # A successful envelope whose "response" is itself telemetry JSON is still
    # a leak if we pass it through as the chat reply.
    if _looks_like_telemetry(reply):
        return "", cid, _AGY_UNUSABLE
    return reply, cid, ""


def user_visible_error(raw: str) -> str:
    """Phone-safe failure text. Raw CLI/runtime dumps stay in host logs."""
    text = (raw or "").strip()
    if not text:
        return _AGY_INCOMPLETE
    if _looks_like_telemetry(text):
        return _AGY_UNUSABLE
    if len(text) > _PUBLIC_ERR_MAX:
        text = text[: _PUBLIC_ERR_MAX - 3] + "..."
    return text


def _json_has_key(value: object, key: str) -> bool:
    if isinstance(value, dict):
        if key in value:
            return True
        return any(_json_has_key(child, key) for child in value.values())
    if isinstance(value, list):
        return any(_json_has_key(child, key) for child in value)
    return False


def _failure_kind_is_json_key(sample: str) -> bool:
    """True when ``failure_kind`` is a JSON key, not merely a word."""
    if _FAILURE_KIND_KEY_RE.search(sample):
        return True
    try:
        parsed = json.loads(sample)
    except json.JSONDecodeError:
        return False
    return _json_has_key(parsed, "failure_kind")


def _looks_like_telemetry(text: str) -> bool:
    sample = (text or "").strip()
    if not sample:
        return False
    if sample[:1] in "{[" and ("\n{" in sample or sample.count("{") > 2):
        return True
    lowered = sample.lower()
    if any(marker in lowered for marker in _TELEMETRY_MARKERS):
        return True
    if any(marker in lowered for marker in _COLUMN_MARKERS):
        return _failure_kind_is_json_key(sample)
    return False


def parse_hermes_quiet(stdout: str, fallback_sid: str = "") -> tuple[str, str]:
    """Parse Hermes ``chat -Q`` / quiet stdout into (reply, session_id)."""
    sid = fallback_sid or ""
    body: list[str] = []
    for line in (stdout or "").splitlines():
        if line.lower().startswith("session_id:"):
            got = line.split(":", 1)[1].strip()
            if got:
                sid = got
            continue
        body.append(line)
    reply = "\n".join(body).strip() or "(agent returned no text)"
    return reply, sid


def parse_codex_jsonl(stdout: str, fallback_sid: str = "") -> tuple[str, str]:
    """Extract (reply_text, session_id) from `codex exec --json` stdout.

    Codex emits JSONL events. Session/thread ids appear under several keys
    depending on version; we take the first plausible UUID-looking value.
    Reply is the last non-empty agent/message text field found.
    """
    sid = fallback_sid or ""
    reply_parts: list[str] = []
    for line in (stdout or "").splitlines():
        line = line.strip()
        if not line or line[0] not in "{[":
            continue
        try:
            data = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(data, dict):
            continue
        if not sid:
            for key in (
                "session_id",
                "thread_id",
                "conversation_id",
                "id",
            ):
                val = data.get(key)
                if isinstance(val, str) and len(val) >= 8:
                    sid = val
                    break
            # Nested common envelopes
            for nest_key in ("session", "thread", "conversation"):
                nest = data.get(nest_key)
                if isinstance(nest, dict) and not sid:
                    for key in ("id", "session_id", "thread_id"):
                        val = nest.get(key)
                        if isinstance(val, str) and len(val) >= 8:
                            sid = val
                            break
        # Message / agent text
        for key in ("text", "message", "content", "last_agent_message"):
            val = data.get(key)
            if isinstance(val, str) and val.strip():
                reply_parts.append(val.strip())
        item = data.get("item")
        if isinstance(item, dict):
            for key in ("text", "content"):
                val = item.get(key)
                if isinstance(val, str) and val.strip():
                    reply_parts.append(val.strip())
    reply = reply_parts[-1] if reply_parts else ""
    return reply, sid or fallback_sid


def build_turn_args(
    profile: AgentProfile, prompt: str, agent_session_id: str
) -> tuple[list[str], str]:
    """Build the argv for one turn. Returns (args, session_id_used).

    For grok/claude/qoder kinds a fresh UUID is generated when the conversation
    has no CLI session yet; the caller persists the returned id for later
    resumes.

    For agy the session id is Antigravity's conversation_id — only known after
    the first successful JSON reply. First turn leaves sid empty; later turns
    pass ``--conversation <id>`` (not Claude/Grok ``--session-id``/``--resume``).
    """
    kind = profile.kind
    from agent_bridge.surface_roster import launch_model

    model = launch_model(profile)

    if kind == "agy":
        # Verified Workstation 2026-08-01 (agy Local\\agy\\bin): no --session-id/--resume,
        # no --input-format (true warm not available). Print mode only.
        sid = agent_session_id or ""
        args = ["agy", "-p", prompt, "--output-format", "stream-json"]
        if agent_session_id:
            args += ["--conversation", agent_session_id]
        if model:
            args += ["--model", model]
        mode = (profile.permission_mode or "").strip().lower()
        if mode in _AGY_SKIP_PERMS:
            args.append("--dangerously-skip-permissions")
        args += profile.extra_args
        args = _strip_flag(args, "--print-timeout")
        args += ["--print-timeout", AGY_PRINT_TIMEOUT]
        return args, sid

    if kind == "goose":
        # Headless fallback when ACP warm is down. Named sessions via -n / -r.
        # Prefer warm (goose acp). Quiet text stdout = chat reply.
        # Model is also pinned via env in run_turn (GOOSE_MODEL + identity MOIM).
        sid = agent_session_id or str(uuid.uuid4())
        args = [
            "goose", "run",
            "-t", prompt,
            "-n", sid,
            "-q",
            "--output-format", "text",
        ]
        if agent_session_id:
            args.append("--resume")
        if model:
            args += ["--model", model]
        # Prefer OpenRouter when the profile carries an OpenRouter-style slug.
        # Operators can still override with extra_args ["--provider", "…"].
        extra = list(profile.extra_args)
        if model and "--provider" not in extra:
            args += ["--provider", "openrouter"]
        args += extra
        return args, sid

    if kind == "hermes":
        # Headless fallback when ACP warm is down. Quiet mode prints
        # `session_id: <id>` then the reply. Role profiles: hermes -p coordinator …
        sid = agent_session_id or ""
        prefix, rest = hermes_argv_parts(profile)
        from agent_bridge.procs import apply_hermes_env

        args = prefix + ["chat", "-q", prompt, "-Q"]
        if apply_hermes_env({}, profile):
            args += ["--yolo", "--accept-hooks"]
        if agent_session_id:
            args += ["--resume", agent_session_id]
        if model:
            args += ["-m", model]
        args += rest
        return args, sid

    if kind == "codex":
        mode = (profile.permission_mode or "").strip().lower()
        args = ["codex"]
        if mode not in _CODEX_UNATTENDED:
            args += ["--ask-for-approval", "never", "--sandbox", "read-only"]
        args.append("exec")
        if agent_session_id:
            args += ["resume", agent_session_id]
        # JSONL events so we can recover thread/session id; last-message file
        # is injected in run_turn (needs a temp path).
        args.append("--json")
        args.append("--skip-git-repo-check")
        if model:
            args += ["-m", model]
        if mode in _CODEX_UNATTENDED:
            args.append("--dangerously-bypass-approvals-and-sandbox")
        args += list(profile.extra_args)
        # Prompt travels on stdin (`-`), never as multiline argv — Windows
        # `.CMD` shims truncated at the first newline (Workstation CDX 2026-08-19).
        args.append("-")
        return args, agent_session_id or ""

    if kind in _HEADLESS_CLIS:
        exe, fmt = _HEADLESS_CLIS[kind]
        sid = agent_session_id or str(uuid.uuid4())
        args = [exe, "-p", prompt, "--output-format", fmt]
        if (
            kind == "claude" and fmt == "stream-json"
            and "--verbose" not in profile.extra_args
        ):
            args.append("--verbose")  # claude requires it with stream-json out
        if agent_session_id:
            args += ["--resume", sid]
        else:
            args += ["--session-id", sid]
        if model:
            args += ["--model", model]
        if profile.permission_mode:
            args += ["--permission-mode", profile.permission_mode]
        args += profile.extra_args
        return args, sid

    if kind == "generic":
        # {prompt} placeholder substitution; no session continuity.
        args = [prompt if part == "{prompt}" else part for part in profile.command]
        return args, agent_session_id

    raise ValueError(f"Unknown agent kind: {kind!r}")


def with_profile_instructions(profile: AgentProfile, prompt: str) -> str:
    """Prepend a profile's instructions file. Empty means the prompt is unchanged.

    A relative path is resolved against the profile working folder. A missing
    or empty file is an error so a live turn cannot run without the card.
    """
    path_text = str(getattr(profile, "instructions_file", "") or "").strip()
    if not path_text:
        return prompt
    path = Path(path_text).expanduser()
    if not path.is_absolute():
        base = Path(profile.cwd).expanduser() if profile.cwd else Path.cwd()
        path = base / path
    if not path.is_file():
        raise FileNotFoundError(f"profile instructions file is missing: {path}")
    text = path.read_text(encoding="utf-8")
    if not text.strip():
        raise ValueError(f"profile instructions file is empty: {path}")
    return (
        "Standing instructions for this profile. They apply to every turn.\n"
        "=== BEGIN PROFILE INSTRUCTIONS ===\n"
        f"{text.rstrip()}\n"
        "=== END PROFILE INSTRUCTIONS ===\n\n"
        f"{prompt or ''}"
    )


def check_live_cwd(profile: AgentProfile) -> str:
    """Return an error message when the profile cwd is unusable for live runs.

    Empty string means the cwd is fine. Shared by the headless runner and the
    warm session manager (audit AB-1 / DECISIONS AB-D15).
    """
    if not profile.cwd:
        return ("Agent cwd is not set — refusing to run in the bridge "
                "launch directory. Set cwd in config.yaml.")
    if not Path(profile.cwd).is_dir():
        return f"Agent cwd does not exist: {profile.cwd}"
    return ""


class AgentRunner:
    """Runs one turn against a profile; serialized per conversation upstream."""

    def __init__(self, config: BridgeConfig, host: ProcessHost | None = None):
        self.config = config
        self.host = host or ProcessHost()

    @property
    def mock_mode(self) -> bool:
        return self.config.provider_mode != "live"

    def executable_for(self, profile: AgentProfile) -> str:
        if profile.kind == "generic":
            return profile.command[0] if profile.command else ""
        if profile.kind == "agy":
            return "agy"
        if profile.kind == "goose":
            return "goose"
        if profile.kind == "hermes":
            return "hermes"
        if profile.kind == "codex":
            return "codex"
        pair = _HEADLESS_CLIS.get(profile.kind)
        return pair[0] if pair else ""

    def available(self, profile: AgentProfile) -> bool:
        """True when the profile can actually run in the current mode."""
        if self.mock_mode or profile.kind == "mock":
            return True
        exe = self.executable_for(profile)
        if not exe:
            return False
        try:
            resolve_native_executable(exe)
        except ExecutionHostError:
            return False
        return True

    async def run_turn(
        self,
        profile: AgentProfile,
        prompt: str,
        agent_session_id: str = "",
        on_proc=None,
        on_activity=None,
        sink=None,
        on_reply_ready=None,
        clock_policy: str = "interactive",
    ) -> TurnResult:
        if self.mock_mode or profile.kind == "mock":
            sid = agent_session_id or f"mock-{uuid.uuid4().hex[:8]}"
            return TurnResult(
                ok=True,
                reply=f"[mock:{profile.id}] {prompt}",
                agent_session_id=sid,
            )

        try:
            args, sid = build_turn_args(profile, prompt, agent_session_id)
        except ValueError as exc:
            return TurnResult(
                ok=False, reply="", error=str(exc),
                failure_class=F.ADAPTER_FAILURE,
            )

        if not args:
            return TurnResult(
                ok=False,
                reply="",
                agent_session_id=agent_session_id,
                error="CLI not found on PATH: ?",
                failure_class=F.SPAWN_FAILURE,
            )
        try:
            resolve_native_executable(args[0])
        except ExecutionHostError as exc:
            return TurnResult(
                ok=False,
                reply="",
                agent_session_id=agent_session_id,
                error=str(exc),
                failure_class=F.SPAWN_FAILURE,
            )

        # An empty cwd would inherit the bridge's launch directory, so a live
        # turn could run in the wrong project. Refuse it (audit AB-1, and the
        # behaviour DECISIONS AB-D15 already claims). A configured-but-missing
        # cwd would surface as a confusing OSError; give a doctor-style message.
        cwd_error = check_live_cwd(profile)
        if cwd_error:
            return TurnResult(
                ok=False,
                reply="",
                agent_session_id=agent_session_id,
                error=cwd_error,
                failure_class=F.SPAWN_FAILURE,
            )

        started = time.monotonic()
        # Codex: write last agent message to a temp file (stable reply extract).
        last_msg_path: Path | None = None
        run_args = list(args)
        if profile.kind == "codex" and args and args[0] == "codex":
            import tempfile

            tmp = tempfile.NamedTemporaryFile(
                prefix="bridge-codex-", suffix=".txt", delete=False
            )
            last_msg_path = Path(tmp.name)
            tmp.close()
            # Insert before the trailing prompt placeholder (`-`).
            if run_args:
                prompt_el = run_args[-1]
                run_args = run_args[:-1] + [
                    "-o", str(last_msg_path), prompt_el,
                ]
        stdin_data = None
        if prompt_channel_for(profile.kind) == "stdin" and run_args and run_args[-1] == "-":
            stdin_data = (prompt or "").encode("utf-8")
        if getattr(profile, "room_turn", False):
            from agent_bridge.room import argv_is_room_safe

            if not argv_is_room_safe(
                run_args, profile.permission_mode, profile.kind
            ):
                return TurnResult(
                    ok=False,
                    reply="",
                    agent_session_id="",
                    error="room_unsupported",
                    failure_class=F.SPAWN_FAILURE,
                )
        try:
            try:
                from agent_bridge.warm import STREAM_LIMIT  # lazy: no cycle

                chat_id = ""
                if sink is not None:
                    raw_chat = getattr(sink, "conversation_id", "") or ""
                    if isinstance(raw_chat, str):
                        chat_id = raw_chat.strip()
                handle = await self.host.spawn(
                    run_args,
                    cwd=profile.cwd or None,
                    env=profile_process_env(profile, conversation_id=chat_id),
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    stdin_data=stdin_data,
                    # C5: same order as warm — one >64 KB JSONL line must not
                    # choke the reader (GRK audit M2).
                    limit=STREAM_LIMIT,
                )
            except ExecutionHostError as exc:
                return TurnResult(
                    ok=False, reply="", agent_session_id=agent_session_id,
                    error=str(exc),
                    failure_class=F.SPAWN_FAILURE,
                )
            proc = handle.proc
            with contextlib.suppress(Exception):
                setattr(proc, "_bridge_handle", handle)
            if on_proc is not None:
                on_proc(proc)
            if sink is not None and proc.pid:
                from agent_bridge.runtime.identity import pid_start_identity

                sink.registry.attach_pid(
                    sink.conversation_id, proc.pid,
                    pid_start_identity(proc.pid),
                    generation=sink.generation,
                )
                sink.emit("process_alive", f"pid {proc.pid}", {"pid": proc.pid})

            try:
                stdout, stderr = await _stream_process(
                    proc,
                    timeout=profile.timeout,
                    idle_timeout=float(getattr(profile, "idle_timeout", 0) or 0),
                    kind=profile.kind,
                    on_activity=on_activity,
                    sink=sink,
                    handle=handle,
                    on_reply_ready=on_reply_ready,
                    clock_policy=clock_policy,
                )
            except TurnIdleTimeout as exc:
                handle.terminate_tree()
                try:
                    await asyncio.wait_for(proc.wait(), timeout=10)
                except asyncio.TimeoutError:
                    pass
                if sink is not None:
                    sink.emit(
                        "failed",
                        stall_message(exc.idle_s),
                        {"failure_kind": F.STALL_VERIFIED},
                    )
                return TurnResult(
                    ok=False,
                    reply="",
                    agent_session_id=sid,
                    duration_s=time.monotonic() - started,
                    failure_class=F.STALL_VERIFIED,
                    error=stall_message(exc.idle_s),
                )
            except asyncio.TimeoutError:
                # B1: the deadline covers process EXIT, so this fires even
                # when the worker closed its pipes and kept running.
                handle.terminate_tree()
                try:
                    await asyncio.wait_for(proc.wait(), timeout=10)
                except asyncio.TimeoutError:
                    pass
                if sink is not None:
                    sink.emit(
                        "failed",
                        f"wall-clock timeout after {int(profile.timeout)}s",
                        {"failure_kind": F.HARD_CEILING},
                    )
                return TurnResult(
                    ok=False,
                    reply="",
                    agent_session_id=sid,
                    duration_s=time.monotonic() - started,
                    failure_class=F.HARD_CEILING,
                    error=(
                        f"Wall-clock timeout after {int(profile.timeout)}s — raise "
                        f"this agent’s timeout in config.yaml, then restart the bridge"
                    ),
                )

            with contextlib.suppress(Exception):
                await persist_then_reap(
                    handle, stdout, profile.kind, on_reply_ready
                )

            duration = time.monotonic() - started

            if profile.kind == "agy":
                # Result-event is completion authority (issue #32): a usable
                # terminal result wins even when the process later exits
                # non-zero or the stream also carried init/step_update.
                reply, out_sid, parse_err, complete = parse_agy_stream(stdout, sid)
                from agent_bridge.telemetry import agy_usage_from_stdout, turn_fields

                agy_fields = turn_fields(agy_usage_from_stdout(stdout))
                if complete and not parse_err:
                    return TurnResult(
                        ok=True,
                        reply=reply,
                        agent_session_id=out_sid,
                        duration_s=duration,
                        exit_code=proc.returncode or 0,
                        **agy_fields,
                    )
                raw = parse_err or stderr[-_ERR_TAIL:] or stdout[-_ERR_TAIL:] or (
                    f"{args[0]} exited {proc.returncode}"
                    if proc.returncode not in (None, 0) else _AGY_INCOMPLETE
                )
                log.warning("agy turn failed cid=%s: %s", out_sid or sid, raw[:2000])
                return TurnResult(
                    ok=False,
                    reply="",
                    agent_session_id=out_sid,
                    duration_s=duration,
                    exit_code=proc.returncode,
                    failure_class=(
                        F.WORKER_EXIT
                        if proc.returncode not in (None, 0)
                        else F.ADAPTER_FAILURE
                    ),
                    error=user_visible_error(raw),
                    **agy_fields,
                )

            if proc.returncode != 0:
                if sink is not None:
                    sink.emit(
                        "process_exited",
                        f"exited {proc.returncode}",
                        {"exit_code": proc.returncode},
                    )
                detail = stderr[-_ERR_TAIL:] or stdout[-_ERR_TAIL:] or "no output"
                raw = f"{args[0]} exited {proc.returncode}: {detail}"
                log.warning("headless turn failed: %s", raw[:2000])
                return TurnResult(
                    ok=False,
                    reply="",
                    agent_session_id=sid,
                    duration_s=duration,
                    exit_code=proc.returncode,
                    failure_class=F.WORKER_EXIT,
                    error=user_visible_error(raw),
                )

            reply = stdout or "(agent returned no text)"
            out_sid = sid
            usage_fields: dict = {}
            if profile.kind in _STREAM_JSON_HEADLESS:
                (reply, out_sid, usage_fields,
                 sj_err, sj_class) = _extract_stream_json_reply(
                    stdout, sid, sink
                )
                if sj_err:
                    return TurnResult(
                        ok=False,
                        reply="",
                        agent_session_id=out_sid,
                        duration_s=duration,
                        exit_code=0,
                        failure_class=sj_class or F.ADAPTER_FAILURE,
                        error=sj_err,
                    )
            elif profile.kind in _HEADLESS_CLIS and stdout.lstrip().startswith("{"):
                # BL-068 parse-with-fallback: if a CLI answers with its JSON
                # result envelope, take reply + usage from it; otherwise the
                # stdout is text exactly as today. This respects the CLI contract
                # ("each CLI spells the format differently; do not unify") — we
                # only *notice* JSON, never request a different format.
                try:
                    data = json.loads(stdout)
                except ValueError:
                    data = None
                if isinstance(data, dict) and data.get("type") == "result":
                    from agent_bridge.warm import extract_usage  # lazy: no cycle

                    usage_fields = extract_usage(data)
                    result_text = str(data.get("result") or "").strip()
                    if result_text:
                        reply = result_text
            if profile.kind == "codex":
                json_reply, out_sid = parse_codex_jsonl(stdout, sid)
                from agent_bridge.telemetry import codex_usage_from_stdout, turn_fields

                usage_fields = {
                    **usage_fields,
                    **turn_fields(codex_usage_from_stdout(stdout)),
                }
                file_reply = ""
                if last_msg_path is not None and last_msg_path.is_file():
                    try:
                        file_reply = last_msg_path.read_text(
                            encoding="utf-8", errors="replace"
                        ).strip()
                    except OSError:
                        file_reply = ""
                reply = (
                    file_reply or json_reply or reply or "(agent returned no text)"
                )
            if profile.kind == "hermes":
                reply, out_sid = parse_hermes_quiet(stdout, sid)

            return TurnResult(
                ok=True,
                reply=reply,
                agent_session_id=out_sid,
                duration_s=duration,
                exit_code=0,
                **usage_fields,
            )
        finally:
            if last_msg_path is not None:
                try:
                    last_msg_path.unlink(missing_ok=True)
                except OSError:
                    pass


def _is_raw_event_stream(text: str) -> bool:
    """True when ``text`` is NDJSON of typed events (``{"type":...}`` lines).

    Prose, and a single JSON object that is not an event, are false.
    """
    raw = (text or "").lstrip("\ufeff \t\r\n")
    if not raw.startswith('{"type":'):
        return False
    lines = [line.strip() for line in raw.splitlines() if line.strip()]
    if not lines:
        return False
    for line in lines:
        if not line.startswith("{"):
            return False
        try:
            obj = json.loads(line)
        except ValueError:
            return False
        if not isinstance(obj, dict) or not isinstance(obj.get("type"), str):
            return False
    return True


def _extract_stream_json_reply(
    stdout: str, sid: str, sink
) -> tuple[str, str, dict, str, str]:
    """Reply extraction for headless claude/qoder stream-json (CLD B2 fix).

    Returns (reply, session_id, usage_fields, error, failure_class). Assistant
    text blocks accumulate as the reply WHILE streaming; the final ``result``
    envelope is the completion authority. stdout that is not stream-json at
    all is returned verbatim as a text reply (BL-068-style fallback). A raw
    event stream is never that reply: no ``result`` event is a typed
    adapter_failure. Missing ``result`` after structured activity is the same
    failure — never a silent empty success; an ``is_error`` result is
    agent_error (shared L1).
    """
    text_parts: list[str] = []
    result_event: dict | None = None
    saw_structure = False
    out_sid = sid
    primary_model = ""
    pending_rate = None
    pending_ratio = None
    saved_usage: dict = {}
    from agent_bridge.telemetry import (
        rate_limit_from_event, ratio_from_event, with_rate_limit, with_ratio,
    )
    for line in stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        if line[0] not in "{[":
            if not saw_structure:
                # Plain text output (older CLI / fallback) — keep as reply.
                text_parts.append(line)
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        etype = event.get("type")
        if etype is None:
            continue
        saw_structure = True
        esid = event.get("session_id")
        if isinstance(esid, str) and esid:
            out_sid = esid
        if etype == "rate_limit_event":
            parsed_rate = rate_limit_from_event(event)
            if parsed_rate is not None:
                pending_rate = parsed_rate
        seen_ratio = ratio_from_event(event)
        if seen_ratio is not None:
            pending_ratio = seen_ratio
        override = None
        if etype == "result":
            from agent_bridge.warm import extract_usage

            saved_usage = with_ratio(
                with_rate_limit(
                    extract_usage(event, primary_model=primary_model or None),
                    pending_rate,
                ),
                pending_ratio,
            )
            override = saved_usage.get("telemetry")
        if sink is not None:
            try:
                from agent_bridge.runtime.adapters.stream_json import (
                    ingest_stream_json_event,
                )
                for ev in ingest_stream_json_event(event):
                    payload = dict(ev.get("payload") or {})
                    if override:
                        payload["telemetry"] = override
                    sink.emit(
                        ev["kind"], ev.get("summary") or "",
                        payload,
                        ephemeral=bool(ev.get("ephemeral")),
                    )
            except Exception:  # noqa: BLE001 — telemetry must not kill turns
                pass
        if (
            etype == "system"
            and event.get("subtype") == "init"
        ):
            # D10: same session-model capture as warm.py. _feed_line's init
            # handler is handshake telemetry only and does not feed usage.
            model = event.get("model")
            if isinstance(model, str) and model.strip():
                primary_model = model.strip()
        if etype == "assistant":
            for block in _assistant_text_blocks(event):
                txt = block.get("text") or ""
                if isinstance(txt, str) and txt:
                    append_visible_text(text_parts, txt)
        elif etype == "result":
            result_event = event

    if not saw_structure:
        # The CLI answered with plain text — honour it (text fallback).
        # A dump that starts like stream-json but never yielded a result
        # event is a failed turn, not a reply.
        plain = "".join(text_parts).strip()
        if _is_raw_event_stream(plain) or (stdout or "").lstrip().startswith('{"type":'):
            return (
                "",
                out_sid,
                {},
                "stream-json ended without a result envelope",
                F.ADAPTER_FAILURE,
            )
        return plain or "(agent returned no text)", out_sid, {}, "", ""

    usage = saved_usage if result_event else {}
    if result_event is not None:
        is_error = bool(result_event.get("is_error"))
        result_text = str(result_event.get("result") or "").strip()
        if is_error:
            # Agent-reported error at exit 0 — agent_error (shared L1).
            return ("", out_sid, {},
                    result_text or "agent reported an error (stream-json result)",
                    F.AGENT_ERROR)
        reply = result_text or "".join(text_parts).strip()
        if _is_raw_event_stream(reply):
            return (
                "",
                out_sid,
                {},
                "stream-json result was a raw event stream, not an answer",
                F.ADAPTER_FAILURE,
            )
        return reply or "(agent returned no text)", out_sid, usage, "", ""

    # Structured activity but no result envelope — typed incompleteness. The
    # partial text survives in the error so no completed work hides behind an
    # empty chat (the exact CLD B2 failure, inverted).
    partial = "".join(text_parts).strip()
    if partial:
        shown = partial[:1200]
        err = (
            "stream-json ended without a result envelope "
            f"(adapter/protocol incomplete). Partial output: {shown}"
        )
    else:
        err = "stream-json ended without a result envelope and no text"
    return "", out_sid, {}, err, F.ADAPTER_FAILURE


def _assistant_text_blocks(event: dict) -> list[dict]:
    blocks: list[dict] = []
    msg = event.get("message")
    if isinstance(msg, dict) and isinstance(msg.get("content"), list):
        blocks.extend(b for b in msg["content"]
                      if isinstance(b, dict) and b.get("type") == "text")
    if isinstance(event.get("content"), list):
        blocks.extend(b for b in event["content"]
                      if isinstance(b, dict) and b.get("type") == "text")
    return blocks


def parse_agy_stream(
    stdout: str, fallback_sid: str = ""
) -> tuple[str, str, str, bool]:
    """Parse AGY JSON envelope or stream-json stdout.

    Returns ``(reply, conversation_id, error_or_empty, complete)``.

    Completion authority is a terminal ``result`` event (or a single JSON
    envelope). ``init`` / ``step_update`` activity without a result is an
    incomplete turn — never a success that dumps the stream into chat.
    """
    text = stdout or ""
    sid = fallback_sid
    last_result = ""
    saw_stream = False
    for line in text.splitlines():
        line = line.strip()
        if not line or line[0] not in "{[":
            continue
        try:
            data = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(data, dict):
            continue
        cid = data.get("conversation_id")
        if isinstance(cid, str) and cid:
            sid = cid
        name = str(data.get("event") or data.get("type") or "")
        if name in ("init", "step_update", "text_delta", "delta"):
            saw_stream = True
        if name == "result":
            last_result = line
            nest = data.get("result")
            if isinstance(nest, dict):
                nest_cid = nest.get("conversation_id")
                if isinstance(nest_cid, str) and nest_cid:
                    sid = nest_cid
    if last_result:
        try:
            data = json.loads(last_result)
        except json.JSONDecodeError:
            data = {}
        if isinstance(data, dict):
            envelope = (
                data.get("result") if isinstance(data.get("result"), dict) else data
            )
            reply, cid, err = parse_agy_json(json.dumps(envelope), sid)
            return reply, cid or sid, err, True
    stripped = text.strip()
    if stripped[:1] == "{" and "\n" not in stripped:
        reply, cid, err = parse_agy_json(stripped, sid)
        return reply, cid, err, True
    if saw_stream:
        return "", sid, _AGY_INCOMPLETE, False
    reply, cid, err = parse_agy_json(text, sid)
    if _looks_like_telemetry(reply) and not err:
        return "", cid, _AGY_UNUSABLE, False
    return reply, cid, err, False


async def _drain_stream(
    stream,
    name: str,
    buf: _BoundedBuf,
    kind: str,
    on_activity=None,
    sink=None,
    parse_lines: bool = True,
) -> None:
    """Chunked line pump for one stream (C5/C6).

    - reads fixed chunks (never blocks on a newline), so CR-only progress is
      visible via periodic partial samples;
    - frames complete \n-terminated lines for JSON dispatch with a bounded
      partial buffer — one huge line cannot terminate reading or explode
      memory;
    - pathological partials (> _PARTIAL_CAP without newline) are resynced
      with a typed malformed event instead of buffered forever.
    """
    partial = bytearray()
    last_sample_mono = 0.0
    while True:
        try:
            chunk = await stream.read(65536)
        except (asyncio.IncompleteReadError, ValueError):
            chunk = b""
        if not chunk:
            break
        buf.add(chunk)
        if on_activity is not None:
            try:
                on_activity()
            except Exception:  # noqa: BLE001
                pass
        if sink is not None:
            # Native tail sees raw progress (sanitized server-side), incl.
            # CR redraws — sample partial lines so bar-style output is live.
            now = time.monotonic()
            if now - last_sample_mono >= _PARTIAL_SAMPLE_S:
                last_sample_mono = now
                try:
                    sample = bytes(partial[-512:]).decode("utf-8", "replace")
                    if sample.strip():
                        sink.note_output(sample, name)
                except Exception:  # noqa: BLE001
                    pass
        if not parse_lines:
            continue
        partial.extend(chunk)
        # Extract complete lines.
        while True:
            idx = partial.find(b"\n")
            if idx < 0:
                break
            line = bytes(partial[:idx + 1])
            del partial[:idx + 1]
            _feed_line(line, name, kind, on_activity, sink)
        if len(partial) > _PARTIAL_CAP:
            # Pathological single line: keep the stream alive, drop the blob.
            if sink is not None:
                try:
                    sink.emit(
                        "malformed",
                        f"oversized {name} line dropped (>{_PARTIAL_CAP} bytes)",
                        {"stream": name},
                    )
                except Exception:  # noqa: BLE001
                    pass
            partial.clear()
    # Flush the final unterminated line at EOF.
    if partial and parse_lines:
        _feed_line(bytes(partial), name, kind, on_activity, sink)
        partial.clear()


def _feed_line(line: bytes, name: str, kind: str, on_activity, sink) -> None:
    """Dispatch one complete line: tail + structured adapter ingestion."""
    if sink is not None:
        try:
            sink.note_output(line.decode("utf-8", errors="replace"), name)
        except Exception:  # noqa: BLE001
            pass
    if name != "stdout" or sink is None:
        return
    text = line.strip().decode("utf-8", errors="replace") if line else ""
    if not text or text[0] not in "{[":
        return
    try:
        event = json.loads(text)
    except ValueError:
        return
    if not isinstance(event, dict):
        return
    try:
        if kind == "codex":
            from agent_bridge.runtime.adapters.codex import ingest_codex_event
            ingested = ingest_codex_event(event)
        elif kind == "agy":
            from agent_bridge.runtime.adapters.agy import ingest_agy_event
            ingested = ingest_agy_event(event)
        elif kind in _STREAM_JSON_HEADLESS:
            # Handshake + milestones for claude/qoder headless too.
            if (
                event.get("type") == "system"
                and event.get("subtype") == "init"
            ):
                sink.note_handshake({
                    "session_id": event.get("session_id") or "",
                    "permission_mode": event.get("permissionMode") or "",
                    "capabilities": event.get("capabilities") or [],
                })
            from agent_bridge.runtime.adapters.stream_json import (
                ingest_stream_json_event,
            )
            ingested = ingest_stream_json_event(event)
        else:
            ingested = []
        for ev in ingested:
            sink.emit(
                ev["kind"], ev.get("summary") or "", ev.get("payload") or {},
                ephemeral=bool(ev.get("ephemeral")),
            )
    except Exception:  # noqa: BLE001
        pass


def extract_terminal_reply(stdout: str, kind: str) -> str:
    """Best-effort assistant text from a finished worker's stdout.

    Stream-json kinds use the turn parser. An empty return means the
    pre-reap flush must not store stdout: a missing result fails the turn
    instead of saving the raw stream.
    """
    text = stdout or ""
    if kind == "agy":
        reply, _sid, err, complete = parse_agy_stream(text, "")
        if err or not complete:
            return ""
        reply = (reply or "").strip()
        if reply and reply != "(agent returned no text)":
            return reply
        return ""
    if kind == "hermes":
        reply, _sid = parse_hermes_quiet(text, "")
        return "" if reply == "(agent returned no text)" else reply
    if kind in _STREAM_JSON_HEADLESS:
        reply, _sid, _usage, err, _cls = _extract_stream_json_reply(text, "", None)
        if err:
            return ""
        reply = (reply or "").strip()
        if not reply or reply == "(agent returned no text)":
            return ""
        return reply
    return text.strip()


async def persist_then_reap(handle, stdout: str, kind: str, on_reply_ready) -> None:
    """Incident #3: flush the assistant bubble before ExecutionHost reap."""
    reply = extract_terminal_reply(stdout or "", kind)
    if on_reply_ready is not None and reply:
        maybe = on_reply_ready(reply)
        if inspect.isawaitable(maybe):
            await maybe
    if handle is not None:
        handle.reap_on_completion()


async def _stream_process(
    proc: asyncio.subprocess.Process,
    timeout: float,
    kind: str,
    on_activity=None,
    sink=None,
    handle=None,
    on_reply_ready=None,
    idle_timeout: float = 0.0,
    clock_policy: str = "interactive",
) -> tuple[str, str]:
    """Read stdout/stderr live.

    Interactive chat (default): no generic wall or silence kill. Unattended
    jobs/tests pass ``clock_policy="unattended"`` to keep a separately
    justified idle/wall. Handshake is not used here.

    If the direct child exits while a descendant still holds stdout/stderr,
    reap the leftover tree so the pipes can EOF instead of waiting on a
    hung descendant.
    """
    stdout_buf = _BoundedBuf(_STDOUT_KEEP)
    stderr_buf = _BoundedBuf(_STDERR_KEEP)
    loop = asyncio.get_running_loop()
    clocks = turn_clocks(timeout, idle_timeout, policy=clock_policy)
    deadline = None if clocks.wall is None else loop.time() + clocks.wall
    last_activity = [loop.time()]

    def _note_activity() -> None:
        last_activity[0] = loop.time()
        if on_activity is not None:
            on_activity()

    readers_task = asyncio.ensure_future(asyncio.gather(
        _drain_stream(proc.stdout, "stdout", stdout_buf, kind,
                      _note_activity, sink),
        _drain_stream(proc.stderr, "stderr", stderr_buf, kind,
                      _note_activity, sink),
    ))
    wait_task = asyncio.ensure_future(_wait_direct_child_exit(proc))
    try:
        done = set()
        while not done:
            now = loop.time()
            try:
                wt = next_turn_wait(now, last_activity[0], clocks, deadline)
            except TurnIdleTimeout:
                readers_task.cancel()
                wait_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await readers_task
                raise
            except asyncio.TimeoutError:
                readers_task.cancel()
                wait_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await readers_task
                raise
            done, _pending = await asyncio.wait(
                {readers_task, wait_task},
                timeout=wt,
                return_when=asyncio.FIRST_COMPLETED,
            )

        if wait_task.done():
            # Direct child exited. If a descendant still holds the pipes,
            # cancel the Proactor readers *before* Job terminate (Workstation
            # Stop-fence hang), then reap the leftover tree.
            if not readers_task.done():
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(
                        asyncio.shield(readers_task), timeout=0.2
                    )
            if not readers_task.done():
                for stream in (proc.stdout, proc.stderr):
                    if stream is not None:
                        with contextlib.suppress(Exception):
                            stream.close()
                readers_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await readers_task
            with contextlib.suppress(Exception):
                await persist_then_reap(
                    handle, stdout_buf.text(), kind, on_reply_ready
                )
            with contextlib.suppress(asyncio.TimeoutError, Exception):
                await asyncio.wait_for(proc.wait(), timeout=1.0)

        if not wait_task.done():
            try:
                await asyncio.wait_for(
                    wait_task, timeout=wait_timeout(deadline, loop.time()),
                )
            except asyncio.TimeoutError:
                readers_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await readers_task
                raise
        if readers_task.done():
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await readers_task
        elif not readers_task.cancelled():
            try:
                await asyncio.wait_for(
                    readers_task, timeout=wait_timeout(deadline, loop.time()),
                )
            except asyncio.TimeoutError:
                readers_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await readers_task
                raise
    finally:
        if not wait_task.done():
            wait_task.cancel()
    return stdout_buf.text().strip(), stderr_buf.text().strip()


async def _wait_direct_child_exit(proc: asyncio.subprocess.Process) -> None:
    """Return when the direct child has exited.

    asyncio ``proc.wait()`` can stay pending on both Windows (Proactor pipe
    lifetime) and Linux (a descendant still holds inherited stdout/stderr)
    even after the OS has recorded the child's exit. The transport's
    ``returncode`` is the portable signal; Windows also polls the kernel
    process handle because Proactor may leave ``returncode`` unset until
    the pipes EOF.
    """
    pid = int(proc.pid or 0)
    handle = getattr(proc, "_bridge_handle", None)
    while True:
        if handle is not None:
            with contextlib.suppress(Exception):
                handle.track_descendants()
        if getattr(proc, "returncode", None) is not None:
            return
        if os.name == "nt" and pid > 0 and not win_pid_alive(pid):
            return
        await asyncio.sleep(0.05)
