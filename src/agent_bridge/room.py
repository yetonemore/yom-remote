"""Room mode: one isolated turn for a Conference round.

The recipe is per kind and lives here. Paths and the room card come from
config, not from this table. A kind with no proven deny-class mode and no
proven way to skip user instruction files while keeping the login is not
room-capable. The turn uses the surface's binary and model pin, and replaces
cwd, permission mode, and extra args for that turn only.

Hello advertises ``room.version``. Gateways that do not know the field ignore
it. A gateway must not send ``room: true`` unless this version is present.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from pathlib import Path

from agent_bridge.models import AgentProfile

ROOM_PROTOCOL_VERSION = 1
DEFAULT_ROOM_CWD = "~/conference-room-cwd"

# Used when config names neither card text nor a card file.
# Working rules only. Conference handles identity in its own code.
# This card does not name a harness, model, or vendor, and it does
# not tell the participant to sign or name themselves.
DEFAULT_ROOM_CARD = (
    "You are a participant in a moderated brainstorm. "
    "Answer the question in plain text. "
    "Do not use tools, read or write files, run commands, or send messages."
)

# Kinds with a proven recipe (cr20, Server, 2026-11-13). Anything else is refused.
ROOM_RECIPE_KINDS = frozenset({"claude", "grok", "agy", "qoder"})

# Argv tokens a room recipe must never emit. Empty agy permission mode is
# refused separately: the runner treats it as --dangerously-skip-permissions.
FORBIDDEN_ARGV = frozenset({
    "--dangerously-skip-permissions",
    # Claude help: this flag enables the bypass above. It is a bypass too.
    "--allow-dangerously-skip-permissions",
    "--dangerously-bypass-approvals-and-sandbox",
    "--always-approve",
    "--bare",
    "--yolo",
    "bypassPermissions",
    "bypass_permissions",
})

# Modes that are themselves a bypass. Claude ``dontAsk`` and Qoder ``dont_ask``
# are deny-class and are not in this set. An empty mode is refused for every
# room recipe because the agy runner treats it as skip-permissions.
BYPASS_MODES = frozenset({
    "bypasspermissions",
    "bypass_permissions",
    "dangerously-skip-permissions",
    "dangerously-bypass-approvals-and-sandbox",
    "danger",
})

# agy runner ``_AGY_SKIP_PERMS``. Any of these makes it append
# ``--dangerously-skip-permissions``. ``request-review`` is outside the set.
AGY_SKIP_MODES = frozenset({
    "",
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


class RoomTurnRefused(Exception):
    """The turn must not start. ``code`` is the machine-readable reason."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass
class RoomConfig:
    """Operator paths. Missing section uses these defaults."""

    cwd: str = ""
    card: str = ""
    card_file: str = ""
    isolation: dict[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not (self.cwd or "").strip():
            self.cwd = str(Path(DEFAULT_ROOM_CWD).expanduser())


def parse_room(raw) -> RoomConfig:
    """Parse the ``room`` config section. Absent means the safe defaults."""
    if raw is None:
        return RoomConfig()
    if not isinstance(raw, dict):
        raise ValueError("room must be a map")
    cwd = str(raw.get("cwd") or "").strip() or DEFAULT_ROOM_CWD
    if cwd.startswith("-"):
        raise ValueError("room.cwd must be a directory path, not a flag")
    card = raw.get("card", "")
    if card is None:
        card = ""
    if not isinstance(card, str):
        raise ValueError("room.card must be a string")
    card_file = str(raw.get("card_file") or "").strip()
    if card_file.startswith("-"):
        raise ValueError("room.card_file must be a file path, not a flag")
    isolation_raw = raw.get("isolation") or {}
    if not isinstance(isolation_raw, dict):
        raise ValueError("room.isolation must be a map")
    isolation: dict[str, str] = {}
    for key, value in isolation_raw.items():
        name = str(key).strip()
        path = str(value or "").strip()
        if not name or not path:
            continue
        if path.startswith("-"):
            raise ValueError(
                f"room.isolation.{name} must be a directory path, not a flag"
            )
        isolation[name] = str(Path(path).expanduser())
    return RoomConfig(
        cwd=str(Path(cwd).expanduser()),
        card=card.strip(),
        card_file=str(Path(card_file).expanduser()) if card_file else "",
        isolation=isolation,
    )


def _kind(profile: AgentProfile) -> str:
    return (profile.kind or "").strip().lower()


def _isolation_path(room: RoomConfig, key: str) -> str:
    return str((room.isolation or {}).get(key) or "").strip()


def _forbidden_argv_token(token: str) -> bool:
    """True for a bypass token, including the ``--flag=value`` spelling."""
    if token in FORBIDDEN_ARGV:
        return True
    head, sep, _rest = str(token).partition("=")
    return bool(sep) and head in FORBIDDEN_ARGV


def recipe_configured(profile: AgentProfile, room: RoomConfig | None = None) -> bool:
    """True when a recipe exists and agy/qoder name an isolation path.

    This does not look at the disk. A missing directory is still configured;
    the turn then fails closed with ``room_not_ready``.
    """
    settings = room if room is not None else RoomConfig()
    kind = _kind(profile)
    if kind not in ROOM_RECIPE_KINDS:
        return False
    if kind == "agy" and not _isolation_path(settings, "agy_gemini_dir"):
        return False
    if kind == "qoder" and not _isolation_path(settings, "qoder_config_dir"):
        return False
    return True


def _is_dir(path_text: str) -> bool:
    text = (path_text or "").strip()
    if not text or text.startswith("-") or _forbidden_argv_token(text):
        return False
    try:
        return Path(text).expanduser().is_dir()
    except OSError:
        return False


def _card_file_ready(room: RoomConfig) -> bool:
    """True when no card file is set, or the file exists and is non-empty."""
    path_text = (room.card_file or "").strip()
    if not path_text:
        return True
    if path_text.startswith("-") or _forbidden_argv_token(path_text):
        return False
    path = Path(path_text).expanduser()
    try:
        if not path.is_file():
            return False
        return bool(path.read_text(encoding="utf-8").strip())
    except (OSError, UnicodeError):
        return False


def surface_room_capable(profile: AgentProfile, room: RoomConfig | None = None) -> bool:
    """True only when a recipe exists and every prerequisite is on disk.

    Prerequisites: the scratch cwd is a directory; a configured card file
    exists and is non-empty; agy/qoder isolation directories exist. Each
    call stats the disk, so creating those paths later turns the flag on
    without restarting the bridge. Listing and hello both call this. The
    gateway learns the new value on the next hello, not on a heartbeat.
    Codex, goose, hermes, and every other kind stay false.
    """
    settings = room if room is not None else RoomConfig()
    if not recipe_configured(profile, settings):
        return False
    if not _is_dir(settings.cwd):
        return False
    if not _card_file_ready(settings):
        return False
    kind = _kind(profile)
    if kind == "agy" and not _is_dir(_isolation_path(settings, "agy_gemini_dir")):
        return False
    if kind == "qoder" and not _is_dir(_isolation_path(settings, "qoder_config_dir")):
        return False
    return True


def room_card_text(room: RoomConfig) -> str:
    """Card text for this turn. A configured file that is missing is an error."""
    path_text = (room.card_file or "").strip()
    if path_text:
        path = Path(path_text).expanduser()
        if not path.is_file():
            raise RoomTurnRefused(
                "room_not_ready", f"room card file is missing: {path}"
            )
        text = path.read_text(encoding="utf-8")
        if not text.strip():
            raise RoomTurnRefused("room_not_ready", "room card file is empty")
        return text.strip()
    inline = (room.card or "").strip()
    if inline:
        return inline
    return DEFAULT_ROOM_CARD


def prepend_room_card(card: str, prompt: str) -> str:
    """Put the room card in front of the CLI prompt. The stored bubble stays raw."""
    return (
        "Conference room card. It applies to this turn only.\n"
        "=== BEGIN ROOM CARD ===\n"
        f"{card.rstrip()}\n"
        "=== END ROOM CARD ===\n\n"
        f"{prompt or ''}"
    )


def _require_safe(kind: str, permission_mode: str, extra_args: list[str]) -> None:
    mode = (permission_mode or "").strip().lower()
    if not mode or mode in BYPASS_MODES or (kind == "agy" and mode in AGY_SKIP_MODES):
        raise RoomTurnRefused(
            "room_unsupported",
            "room recipe refused an empty or bypass permission mode",
        )
    for token in extra_args:
        if _forbidden_argv_token(token):
            raise RoomTurnRefused(
                "room_unsupported",
                "room recipe refused a bypass flag",
            )


def recipe_args(kind: str, room: RoomConfig) -> tuple[str, list[str]]:
    """Return (permission_mode, extra_args) for a proven kind.

    Raises RoomTurnRefused when the kind is not capable or a required path
    is missing. Does not read the dispatch text.
    """
    kind = (kind or "").strip().lower()
    if kind == "claude":
        mode, extra = "dontAsk", ["--safe-mode"]
    elif kind == "grok":
        mode, extra = "plan", ["--system-prompt-override", room_card_text(room)]
    elif kind == "agy":
        path = _isolation_path(room, "agy_gemini_dir")
        if not path:
            raise RoomTurnRefused(
                "room_unsupported",
                "agy is not room-capable until room.isolation.agy_gemini_dir is set",
            )
        mode, extra = "request-review", [
            "--mode", "plan", "--sandbox", "--gemini_dir", path,
        ]
    elif kind == "qoder":
        path = _isolation_path(room, "qoder_config_dir")
        if not path:
            raise RoomTurnRefused(
                "room_unsupported",
                "qoder is not room-capable until room.isolation.qoder_config_dir is set",
            )
        mode, extra = "dont_ask", ["--tools", "", "--config-dir", path]
    else:
        raise RoomTurnRefused(
            "room_unsupported",
            f"kind {kind!r} is not room-capable",
        )
    _require_safe(kind, mode, extra)
    return mode, extra


def readiness_error(profile: AgentProfile, room: RoomConfig) -> RoomTurnRefused | None:
    """None when a room turn may start. Does not launch anything."""
    if not recipe_configured(profile, room):
        return RoomTurnRefused(
            "room_unsupported",
            f"surface kind {_kind(profile)!r} is not room-capable",
        )
    try:
        room_card_text(room)
        recipe_args(_kind(profile), room)
    except RoomTurnRefused as exc:
        return exc
    cwd = Path(room.cwd).expanduser()
    if not cwd.is_dir():
        return RoomTurnRefused(
            "room_not_ready",
            f"room scratch cwd is not a directory: {cwd}",
        )
    if _kind(profile) == "agy":
        path = Path(_isolation_path(room, "agy_gemini_dir")).expanduser()
        if not path.is_dir():
            return RoomTurnRefused(
                "room_not_ready",
                "agy room isolation directory does not exist",
            )
    if _kind(profile) == "qoder":
        path = Path(_isolation_path(room, "qoder_config_dir")).expanduser()
        if not path.is_dir():
            return RoomTurnRefused(
                "room_not_ready",
                "qoder room isolation directory does not exist",
            )
    return None


async def refuse_if_room(service, conv_id: str) -> None:
    """Raise RoomTurnRefused before any message is stored. Unknown conv is a 404 later."""
    conv = await service.store.get_conversation(conv_id)
    if conv is None:
        return
    profile = service.config.agent(conv.agent_id)
    if profile is None:
        return
    profile = service.profile_for_conversation(profile, conv)
    if (getattr(conv, "agent_session_id", "") or "").strip():
        raise RoomTurnRefused(
            "room_resume_refused",
            "room mode always starts a new conversation and never resumes",
        )
    prior = await service.store.list_messages(conv_id, limit=1)
    if prior:
        raise RoomTurnRefused(
            "room_resume_refused",
            "room mode always starts a new conversation and never resumes",
        )
    error = readiness_error(profile, service.config.room)
    if error is not None:
        raise error


def apply_room(profile: AgentProfile, room: RoomConfig) -> AgentProfile:
    """Copy of ``profile`` with room cwd, permission mode, and extra args.

    The caller's profile is not modified. Binary, model, id, and env stay.
    The surface instruction file is cleared so this turn does not load it.
    """
    error = readiness_error(profile, room)
    if error is not None:
        raise error
    mode, extra = recipe_args(_kind(profile), room)
    return replace(
        profile,
        cwd=str(Path(room.cwd).expanduser()),
        permission_mode=mode,
        extra_args=list(extra),
        instructions_file="",
        warm=False,
        room_turn=True,
    )


def argv_is_room_safe(argv: list[str], permission_mode: str, kind: str = "") -> bool:
    """False when a built argv, or its permission mode, is a bypass."""
    mode = (permission_mode or "").strip().lower()
    if not mode or mode in BYPASS_MODES:
        return False
    if (kind or "").strip().lower() == "agy" and mode in AGY_SKIP_MODES:
        return False
    return not any(_forbidden_argv_token(token) for token in argv)
