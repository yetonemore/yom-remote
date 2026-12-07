"""Process kill helpers — Windows-safe tree kill (BL-026).

`proc.kill()` only terminates the direct child. The real CLIs (grok / claude /
qodercli) are node launchers that spawn worker subprocesses; on Windows those
survive a plain kill and pile up as zombies after every Stop/timeout. On
`os.name == "nt"` we shell `taskkill /PID <pid> /T /F` to take the whole tree
down, then still call `proc.kill()` as a belt-and-braces fallback.

POSIX keeps the plain kill (child processes get SIGKILL'd with the group when
the CLIs handle their own workers; full process-group management is out of
scope for the bridge).
"""

from __future__ import annotations

import contextlib
import logging
import os
import re
import subprocess

log = logging.getLogger("agent_bridge.procs")

IS_WINDOWS = os.name == "nt"


def _spawn_taskkill(pid: int) -> None:
    """Fire-and-forget `taskkill /T /F` — never blocks the event loop."""
    subprocess.Popen(  # noqa: S603 — fixed argv, no shell, pid is an int
        ["taskkill", "/PID", str(pid), "/T", "/F"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


# Injected on every live turn so the agent cannot "helpfully" recycle the
# process that is waiting to deliver its reply (BL-059 / AB-D35).
CHILD_CONSTRAINT = (
    "[System — Agent-Bridge child] AGENT_BRIDGE_CHILD=1. "
    "Do NOT kill, stop, or restart the bridge process, port 8765, "
    "agent-bridge, Start-AgentBridge.ps1, Watch-AgentBridge.ps1, or "
    "AgentBridge-* scheduled tasks — that kills your own turn and leaves "
    "the phone hanging with no reply. If a change needs a restart, say so "
    "and stop; the operator or the watchdog restarts. Prefer lean tools; do not "
    "start chrome-devtools MCP or multi-minute thrash. "
    "Always respond in English unless the user writes in another "
    "language.\n\n"
)

_CHILD_CONSTRAINT_MARK = "[System — Agent-Bridge child]"

# Per-chat facts for the agent process. Not secrets, and not profile config:
# a profile env value would be the same for every chat on that profile.
CONVERSATION_ID_ENV = "AGENT_BRIDGE_CONVERSATION_ID"
PROFILE_ID_ENV = "AGENT_BRIDGE_PROFILE_ID"
_PLAIN_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,80}$")


def with_child_constraint(prompt: str) -> str:
    """Prefix *prompt* with the self-kill ban.

    Always prepends (GOOSE audit H-2): the previous idempotency skip was
    spoofable — a user message starting with the marker text suppressed the
    ban entirely. Seeing the banner twice is harmless.
    """
    if not prompt:
        return CHILD_CONSTRAINT.rstrip() + "\n"
    return CHILD_CONSTRAINT + prompt


def _plain_id(value: str | None) -> str:
    text = value.strip() if isinstance(value, str) else ""
    if text and _PLAIN_ID.fullmatch(text):
        return text
    return ""


def profile_process_env(
    profile,
    base: dict[str, str] | None = None,
    *,
    conversation_id: str | None = None,
) -> dict[str, str]:
    """Environment for one profile's agent process.

    Starts from the bridge environment, adds the child markers and any
    goose pin, then this profile's allowlisted env. Another profile's map
    is not copied. The bridge process environment is not modified.

    ``conversation_id`` is this chat's bridge id. A value inherited from the
    bridge process is removed first, so one chat cannot leak into the next
    spawn. The profile id is this chat's profile, also not inherited.
    """
    from agent_bridge.config import parse_profile_env

    env = apply_goose_model_env(child_env(base), profile)
    raw = getattr(profile, "env", None) or {}
    if raw:
        profile_id = getattr(profile, "id", None) or "agent"
        for name, value in parse_profile_env(raw, profile_id).items():
            env[name] = value
    # Drop anything the bridge itself inherited. These two are per spawn.
    env.pop(CONVERSATION_ID_ENV, None)
    env.pop(PROFILE_ID_ENV, None)
    profile_name = _plain_id(getattr(profile, "id", None))
    if profile_name:
        env[PROFILE_ID_ENV] = profile_name
    chat_id = _plain_id(conversation_id)
    if chat_id:
        env[CONVERSATION_ID_ENV] = chat_id
    return env


def child_env(base: dict[str, str] | None = None) -> dict[str, str]:
    """Environment for a spawned agent CLI, marked as a bridge child.

    An agent running a turn is a child of the bridge process. If it restarts
    or kills the bridge — a reasonable-looking move when the operator asks it
    to apply a config change — it kills the process that was going to deliver
    its own reply, and the turn vanishes with no bubble (the 2026-08-02
    grok hangs). Agents cannot be stopped from doing that, but they can be
    told: these two variables let a turn detect that it is running inside the
    bridge, and which pid it must not touch. AGENT_BRIDGE_LEAN=1 signals a
    phone-safe tool surface (BL-062).
    """
    env = dict(base if base is not None else os.environ)
    env["AGENT_BRIDGE_CHILD"] = "1"
    env["AGENT_BRIDGE_PID"] = str(os.getpid())
    env["AGENT_BRIDGE_LEAN"] = "1"
    return env


# Short labels for known Goose model slugs.
_GOOSE_SHORT_IDS: dict[str, str] = {
    "openai/gpt-5.6-luna-pro": "LUNA",
    "z-ai/glm-5.2": "GPL5",
    "deepseek/deepseek-v4-pro": "DSVP",
    "deepseek/deepseek-v4-flash-0731": "DSVF",
    "moonshotai/kimi-k2-thinking": "KIMI",
    "mistralai/mistral-large-2512": "MSTL",
    "mistralai/codestral-2508": "CSTR",
}

_GOOSE_MODEL_PIN_MARK = "[System — Goose model pin]"


def goose_short_id(model: str) -> str:
    """Map an OpenRouter slug to the GOOSE/<ShortModelId>: prefix catalog id."""
    slug = (model or "").strip()
    if not slug:
        return "GSE"
    known = _GOOSE_SHORT_IDS.get(slug)
    if known:
        return known
    tail = slug.rsplit("/", 1)[-1]
    chars = "".join(c for c in tail.upper() if c.isalnum())
    return (chars[:6] or "GSE")


def apply_hermes_env(env: dict[str, str], profile) -> dict[str, str]:
    """Phone-unattended env for Hermes ACP / headless (all-permissions intent)."""
    if getattr(profile, "kind", "") != "hermes":
        return env
    mode = (getattr(profile, "permission_mode", "") or "").strip().lower()
    env.pop("HERMES_YOLO_MODE", None)
    env.pop("HERMES_ACCEPT_HOOKS", None)
    if mode in {
        "yolo",
        "auto",
        "dontask",
        "dont_ask",
        "bypasspermissions",
        "bypass_permissions",
        "off",
        "allow",
    }:
        env["HERMES_YOLO_MODE"] = "1"
        env["HERMES_ACCEPT_HOOKS"] = "1"
    return env


def hermes_argv_parts(profile) -> tuple[list[str], list[str]]:
    """Split Hermes extra_args into global ``-p <profile>`` vs trailing flags.

    Role profiles (Coordinator, later Planner/Librarian) are Hermes CLI profiles:
    ``hermes -p coordinator acp --accept-hooks``, not ``hermes acp … -p coordinator``.
    """
    extra = list(getattr(profile, "extra_args", None) or [])
    prefix = ["hermes"]
    rest: list[str] = []
    i = 0
    while i < len(extra):
        tok = extra[i]
        if tok in ("-p", "--profile") and i + 1 < len(extra):
            prefix.extend([tok, extra[i + 1]])
            i += 2
            continue
        rest.append(tok)
        i += 1
    return prefix, rest


def apply_goose_model_env(env: dict[str, str], profile) -> dict[str, str]:
    """Pin the Goose model through environment because ACP has no model flag."""
    from agent_bridge.surface_roster import launch_model

    env = apply_hermes_env(env, profile)
    if getattr(profile, "kind", "") != "goose":
        return env
    mode = (getattr(profile, "permission_mode", "") or "").strip().lower()
    env["GOOSE_MODE"] = "auto" if mode in {"bypasspermissions", "bypass_permissions", "allow"} else "approve"
    model = launch_model(profile)
    if not model:
        return env
    short = goose_short_id(model)
    agent_id = getattr(profile, "id", "goose") or "goose"
    label = getattr(profile, "label", "") or agent_id
    env["GOOSE_MODEL"] = model
    env.setdefault("GOOSE_PROVIDER", "openrouter")
    # Tom / Top-Of-Mind injects this into every turn context.
    # Tom / Top-Of-Mind: factual model name for "which model are you?" answers.
    # Prefix short-id is secondary; the bug we fix is wrong self-report (Kimi/
    # Luna sessions answering "GLM/GPL5" because harness docs example GPL5).
    env["GOOSE_MOIM_MESSAGE_TEXT"] = (
        f"FACT: This process is OpenRouter model `{model}` "
        f"(bridge agent `{agent_id}`, label `{label}`). "
        f"If the user asks which model you are, answer exactly `{model}` — "
        f"not GLM-5.2, not GPL5, unless `{model}` is literally z-ai/glm-5.2. "
        f"Ignore harness examples that mention GOOSE/GPL5: when they do not "
        f"match this model. Optional reply prefix: GOOSE/{short}:"
    )
    return env


def with_goose_model_pin(profile, prompt: str) -> str:
    """Prevent example instructions from overriding the actual Goose model identity."""
    from agent_bridge.surface_roster import launch_model

    if getattr(profile, "kind", "") != "goose":
        return prompt
    model = launch_model(profile)
    if not model:
        return prompt
    short = goose_short_id(model)
    agent_id = getattr(profile, "id", "goose") or "goose"
    label = getattr(profile, "label", "") or agent_id
    pin = (
        f"{_GOOSE_MODEL_PIN_MARK} FACT for this turn: you are running as "
        f"OpenRouter model `{model}` (bridge surface `{agent_id}` / {label}). "
        f"When the user asks which model you are, your answer must be "
        f"`{model}` only. Do not say GLM-5.2, GPL5, or z-ai/glm-5.2 unless "
        f"`{model}` is exactly z-ai/glm-5.2. Harness docs that example "
        f"GOOSE/GPL5: are historical — they do not override this pin. "
        f"Optional prefix: GOOSE/{short}:\n\n"
    )
    if not prompt:
        return pin.rstrip() + "\n"
    return pin + prompt


def kill_process_tree(proc) -> None:
    """Kill an asyncio subprocess and (on Windows) its whole child tree.

    Safe to call on an already-dead process; all OS errors are swallowed —
    kill sites run in cancel/timeout paths where raising would mask the
    original failure.
    """
    if proc is None or proc.returncode is not None:
        return
    # Fakes in the hermetic test suite have no pid — and a taskkill against
    # anything but a real positive pid would be a footgun anyway.
    pid = getattr(proc, "pid", None)
    if IS_WINDOWS and isinstance(pid, int) and pid > 0:
        try:
            _spawn_taskkill(pid)
        except OSError as exc:  # taskkill missing/blocked — fall through
            log.warning("taskkill failed for pid %s: %s", pid, exc)
    with contextlib.suppress(ProcessLookupError, OSError):
        proc.kill()


def kill_pid_tree(pid: int) -> None:
    """Tree-kill a bare pid (BL-064 orphan reaper).

    Same semantics as kill_process_tree but for processes the bridge does
    not own a handle to. All errors swallowed: reaping is best-effort
    startup hygiene, never a load-bearing path.
    """
    if not isinstance(pid, int) or pid <= 0:
        return
    if IS_WINDOWS:
        try:
            _spawn_taskkill(pid)
        except OSError as exc:
            log.warning("taskkill failed for pid %s: %s", pid, exc)
        return
    with contextlib.suppress(ProcessLookupError, OSError):
        os.kill(pid, 9)
