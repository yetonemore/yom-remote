"""Domain models for Agent-Bridge."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum


class Channel(str, Enum):
    WEB = "web"
    TELEGRAM = "telegram"


class Role(str, Enum):
    USER = "user"
    AGENT = "agent"
    SYSTEM = "system"


@dataclass
class AgentProfile:
    """One chat-able local CLI surface (or a mock/generic command)."""

    id: str
    label: str
    kind: str = "mock"  # mock | grok | claude | qoder | generic
    enabled: bool = True
    cwd: str = ""
    model: str = ""
    permission_mode: str = "default"
    # Interactive native turns ignore both values as kill clocks (issue #25).
    # timeout remains on the profile for unattended/opt-in hard_ceiling and
    # for handshake callers. 1800/3600 are legacy product ceilings and are
    # never ordinary walls.
    timeout: float = 0.0
    # Quiet-for UI threshold / unattended idle kill. Interactive chat never
    # terminates a healthy process just because this many seconds passed
    # without stdout. Unattended/background may still use it as a lease.
    idle_timeout: float = 180.0
    extra_args: list[str] = field(default_factory=list)
    command: list[str] = field(default_factory=list)  # generic kind only
    warm: bool = False  # persistent session: stream-json (claude/qoder) or ACP (grok)
    # Optional standing instructions, read on every live turn for this profile.
    # Empty means the prompt is unchanged. Absolute path, or relative to cwd.
    instructions_file: str = ""
    # Non-secret environment for this profile's agent process only.
    # Names are an allowlist. A secret-looking name or value is refused at load.
    env: dict[str, str] = field(default_factory=dict)
    # Turn-only. Set on a copy by room mode. Never read from config.yaml.
    # A room turn does not resume, does not use warm, and does not load this
    # profile's instruction file.
    room_turn: bool = False


@dataclass
class Conversation:
    id: str
    agent_id: str
    channel: str
    title: str
    agent_session_id: str = ""
    created_at: str = ""
    updated_at: str = ""
    archived: bool = False
    pinned: bool = False  # BL-083: pinned chats sort to the top of home
    # BL-103: optional per-conversation cwd override. Empty = profile.cwd.
    # Never free-text from the phone: only allowlisted roots / agent cwds.
    cwd: str = ""


@dataclass
class Message:
    id: int
    conversation_id: str
    role: str
    content: str
    created_at: str = ""
    # BL-068: JSON token-usage payload captured when the reply was written
    # ("" = nothing reported). Rendered in the bubble meta line.
    usage_json: str = ""
    # Exact runtime journal run for this terminal bubble ("" = none).
    # Never guessed from "latest run in conversation".
    run_id: str = ""


@dataclass
class Job:
    """Detached long-running work (not a chat turn).

    Phone-friendly handle: status / progress / stop later. Launch is still
    only from fixed profiles or predefined action-style templates — never a
    free-form shell string from chat (Red Lines).
    """

    id: str
    agent_id: str
    title: str
    # queued | running | succeeded | failed | cancelled | stalled
    status: str = "queued"
    progress: str = ""
    # ISO UTC of last progress/heartbeat write
    heartbeat_at: str = ""
    created_at: str = ""
    updated_at: str = ""
    # Optional link back to the chat that requested the job
    conversation_id: str = ""
    error: str = ""
    # Fixed template id when launched as a named job (empty = agent profile run)
    template_id: str = ""


@dataclass
class TurnResult:
    """Outcome of one headless CLI turn."""

    ok: bool
    reply: str
    agent_session_id: str = ""
    duration_s: float = 0.0
    exit_code: int | None = None
    error: str = ""
    # Typed failure class (a runtime FailureKind value). Empty on success.
    # Never a bare "timeout" — the class names the actual cause (C9). The
    # service consumes this field; it never scrapes `error` text.
    failure_class: str = ""
    warm: bool = False  # True when served by a persistent warm session
    # BL-068: token usage reported by the CLI (stream-json `result` event).
    # Defaults keep every existing path unchanged. `usage_source` separates
    # reported numbers ("cli") from estimates so an estimate is never
    # silently summed into a total. Cost is list-price equivalent, NOT billed
    # spend — captured but never shown as money by default (CLD consult).
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_creation_tokens: int = 0
    context_tokens: int = 0     # model context window, when reported
    # Context fill = last model call's input + cache tokens (usage.iterations).
    context_used_tokens: int = 0
    cost_list_usd: float = 0.0
    usage_source: str = ""      # "cli" | "estimate" | ""
    # BL-099: model id from the CLI's result event (e.g. modelUsage key).
    # Empty when the CLI does not report it. Shown in bubble meta prefix.
    model_id: str = ""
    # D10: other non-haiku modelUsage keys on this turn (subagents), sorted.
    helper_models: list[str] = field(default_factory=list)
    # Phase 1 telemetry. Normalized object (null = unknown). List price, when
    # the CLI sent one, lives only inside this object — never a top-level key
    # the bubble would render as a bill.
    telemetry: dict | None = None

    def usage_payload(self) -> dict:
        """JSON-safe usage dict for persistence; empty when nothing reported.

        List-price cost is not a top-level key: a $ badge under every phone
        reply would read as real money (product trap #1 in the BL-068
        consult). When the CLI reported a cost it is kept inside
        ``telemetry`` for the API, and the chat header does not render it.

        BL-099: model_id is included when present — no schema migration
        needed (usage_json is already a free-form JSON column).
        D10: helper_models is the same optional extra key.
        """
        if not self.usage_source:
            return {}
        payload = {
            "usage_source": self.usage_source,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cache_read_tokens": self.cache_read_tokens,
            "cache_creation_tokens": self.cache_creation_tokens,
            "context_tokens": self.context_tokens,
        }
        if self.context_used_tokens:
            payload["context_used_tokens"] = self.context_used_tokens
        if self.model_id:
            payload["model_id"] = self.model_id
        if self.helper_models:
            payload["helper_models"] = list(self.helper_models)
        if self.telemetry:
            payload["telemetry"] = self.telemetry
        return payload


@dataclass
class SessionReopen:
    """Existing-session reopen (BL-162): load only, never replay a turn."""

    ok: bool
    conversation: Conversation | None = None
    reason: str = ""  # "" | not_found | unavailable
    retry: bool = False
    back: bool = False
    replayed: bool = False


@dataclass
class ActionDef:
    """One predefined action (Red Lines v2, AB-D28a).

    Defined ONLY in server-side config.yaml (operator-trusted). Fixed argv,
    zero user-supplied arguments. UI confirm tap required. Every invocation
    audit-logged.
    """

    id: str
    label: str
    command: list[str]       # full argv — no user input interpolated
    description: str = ""
    confirm_text: str = ""   # shown in the confirm dialog; empty = use label
    category: str = "general"  # grouping key for the UI
    timeout: float = 30.0    # seconds before the subprocess is killed


@dataclass
class JobDef:
    """One long-run job template (operator-trusted, config.yaml only).

    Same Red Line as actions: fixed argv, zero user-supplied arguments, no
    shell. Unlike actions, jobs are detached — the phone holds a job id and
    can check progress later (hours-scale work).
    """

    id: str
    label: str
    command: list[str]
    description: str = ""
    # Unattended/background lease: jobs keep an absolute wall because no
    # operator is present to Stop them. idle_timeout is diagnostic only
    # (quiet-for on the job heartbeat) — silence does not kill the job.
    timeout: float = 3600.0
    idle_timeout: float = 300.0
    cwd: str = ""
