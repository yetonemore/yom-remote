"""Configuration loader — reads config.yaml and .env for Agent-Bridge.

Mirrors the Control-Conference config approach (stdlib .env loader, YAML for
structured config) so agents moving between the two projects feel at home.
"""

from __future__ import annotations

import logging
import os
import platform
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

import yaml

from agent_bridge.models import ActionDef, AgentProfile, JobDef
from agent_bridge.room import RoomConfig, parse_room

log = logging.getLogger("agent_bridge.config")

# Names a profile may pass into its own agent process. Nothing else.
# Values are non-secrets: a seat id, not a credential.
PROFILE_ENV_ALLOWLIST = frozenset({"YOMBOT_SEAT_SENDER"})
_SECRET_NAME_MARKS = ("TOKEN", "SECRET", "PASSWORD", "PASSWD", "CREDENTIAL", "PRIVATE")
_SAFE_ENV_VALUE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,63}$")
_SECRET_VALUE_MARKS = ("bearer", "sk-", "ghp_", "github_pat_", "xox", "akia", "-----")

DEFAULT_PROFILES = [
    AgentProfile(id="grok", label="Grok Build", kind="grok", permission_mode="default"),
    AgentProfile(id="claude", label="Claude Code", kind="claude", permission_mode="default"),
]


@dataclass
class BridgeConfig:
    provider_mode: str = "mock"  # mock | live
    auth_token: str = "change-me"
    host: str = "127.0.0.1"
    port: int = 8765
    public_url: str = ""
    # Friendly machine label shown in the UI (chat header, settings, cards).
    # Empty -> fall back to the OS hostname (often ugly, e.g. WORKSTATION).
    machine_name: str = ""
    data_dir: str = "data"
    tg_bot_token: str = ""
    tg_allowed_chat_ids: list[int] = field(default_factory=list)
    agents: list[AgentProfile] = field(default_factory=list)
    # BL-050: predefined actions (Red Lines v2, AB-D28a). Operator-defined
    # in config.yaml; fixed argv, zero user args, confirm-tap, audit-logged.
    actions: list[ActionDef] = field(default_factory=list)
    # Detached long-run job templates (fixed argv only). Empty = jobs off.
    jobs: list[JobDef] = field(default_factory=list)
    # BL-052: read-only workspace file browser (Red Lines v2, AB-D28b).
    # Roots are the agent cwd fields from config.yaml — auto-populated.
    # Empty list = file browser disabled.
    workspace_roots: list[str] = field(default_factory=list)
    # Warm sessions: idle seconds before a hot CLI process is reaped.
    # warm_max_sessions: hard cap on hot processes (LRU-evicted beyond it).
    # BL-141: default 0 = NO cap — the idle reaper already bounds resource
    # use, and the old cap of 3 only forced active conversations onto slow
    # headless fallback. Operators on tight machines can set a cap again via
    # BRIDGE_WARM_MAX_SESSIONS (any value > 0 re-enables LRU eviction).
    warm_idle_s: float = 900.0
    warm_max_sessions: int = 0  # 0 = unlimited
    # BL-140: origins allowed to call the authenticated machine API from a
    # frontend fleet shell (CORS). Empty keeps the same-origin default.
    cors_origins: list[str] = field(default_factory=list)
    # CLD audit §2.3: when the bridge sits behind a reverse proxy, set this
    # to the proxy IP so the rate limiter reads X-Forwarded-For correctly.
    # Empty = disabled (default for direct LAN / Tailscale MagicDNS setups).
    trusted_proxy: str = ""
    # BL-053: gateway uplink (AB-D29). When set, the bridge connects to the
    # central gateway via WebSocket and speaks machine-api v1. Empty = standalone.
    gateway_url: str = ""
    machine_key: str = ""
    # AB-D60: streamed web pass-through on the uplink. off (default) refuses
    # every web frame so OSS / standalone bridges stay chat-RPC only.
    # full lets YOMG drive this process's ASGI app. Read once at startup.
    uplink_web: str = "off"
    # Notifications contract v1. Off sends nothing. machine_id must match the
    # gateway's machine id; empty uses a slug of the machine label.
    notify_uplink: bool = False
    notify_machine_id: str = ""
    # I-12: explicit stop of an orphan child by stored pid + creation time.
    # Default off — children survive host death, which is the current behavior.
    # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE is not used. See orphan_stop.py.
    orphan_child_stop: bool = False
    # I-18: daemon thread beats the serving loop every 1s. A beat later than
    # loop_lag_threshold_s writes logs/loop-lag-<utc>.log (one file per stall).
    loop_lag_dump: bool = True
    loop_lag_threshold_s: float = 3.0
    # BL-173 P4: loopback Hermes dashboard for HQ pages (kanban). Empty token
    # is fine in tests; live token stays in env, never committed.
    hermes_hq_base_url: str = "http://127.0.0.1:9119"
    hermes_hq_token: str = ""
    hq_enabled: bool = False
    # BL-011: per-conversation rate limit. Max turns allowed within the window
    # before new turns are rejected. 0 = unlimited. Default 10/60s (GOOSE
    # audit H-3): once authenticated, a client must not be able to flood the
    # bridge with turn requests and exhaust CLI process slots.
    rate_limit_max_turns: int = 10
    rate_limit_window_s: float = 60.0
    # Conference room mode. Paths and the card. Recipes stay in code.
    # Absent from YAML means these defaults (scratch cwd, built-in card,
    # no isolation dirs, so agy and qoder are not room-capable yet).
    room: RoomConfig = field(default_factory=RoomConfig)

    @property
    def db_path(self) -> str:
        # Prefer absolute so recovery / doctor never split-brain on cwd (BL-061).
        return str(Path(self.data_dir).resolve() / "bridge.db")

    @property
    def display_name(self) -> str:
        """Machine label for the UI — configured name, else OS hostname."""
        return self.machine_name or platform.node() or "unknown"

    def agent(self, agent_id: str) -> Optional[AgentProfile]:
        """Exact id first, so an old chat still opens.

        A roster alias such as ``grk`` finds the one enabled profile that
        belongs to that surface (``grk-g46``). Several enabled matches are
        not guessed. An unknown id stays unknown.
        """
        if not agent_id:
            return None
        for a in self.agents:
            if a.id == agent_id:
                return a
        from agent_bridge.surface_roster import resolve_surface

        row = resolve_surface(agent_id)
        if row is None:
            return None
        ids = {row.surface_id, *row.aliases}
        matches = [a for a in self.agents if a.id in ids]
        enabled = [a for a in matches if a.enabled]
        if len(enabled) == 1:
            return enabled[0]
        if enabled:
            return None
        if len(matches) == 1:
            return matches[0]
        return None

    def enabled_agents(self) -> list[AgentProfile]:
        return [a for a in self.agents if a.enabled]

    def job(self, job_id: str) -> Optional[JobDef]:
        for j in self.jobs:
            if j.id == job_id:
                return j
        return None


def load_config(
    config_path: Optional[str] = None, env_path: Optional[str] = None
) -> BridgeConfig:
    """Load bridge config from YAML + .env overrides.

    Explicit paths win; otherwise BRIDGE_CONFIG_FILE / BRIDGE_ENV_FILE env vars
    are honoured (set by the CLI so uvicorn --reload workers load the same
    config), then the conventional ./config.yaml and ./.env.
    """
    cfg = BridgeConfig()

    env_file = env_path or os.environ.get("BRIDGE_ENV_FILE") or ".env"
    _load_dotenv(Path(env_file))

    cfg.provider_mode = os.environ.get("BRIDGE_PROVIDER_MODE", "mock").strip().lower()
    cfg.auth_token = os.environ.get("BRIDGE_AUTH_TOKEN", "change-me")
    cfg.host = os.environ.get("BRIDGE_HOST", "127.0.0.1")
    try:
        cfg.port = int(os.environ.get("BRIDGE_PORT", cfg.port))
    except ValueError:
        pass  # keep the default — same lenience as the warm settings below
    cfg.public_url = os.environ.get("BRIDGE_PUBLIC_URL", "").rstrip("/")
    cfg.machine_name = os.environ.get("BRIDGE_MACHINE_NAME", "").strip()
    cfg.trusted_proxy = os.environ.get("BRIDGE_TRUSTED_PROXY", "").strip()
    cfg.gateway_url = os.environ.get("BRIDGE_GATEWAY_URL", "").strip()
    cfg.machine_key = os.environ.get("BRIDGE_MACHINE_KEY", "").strip()
    uplink_web = os.environ.get("BRIDGE_UPLINK_WEB", "off").strip().lower()
    if uplink_web not in ("off", "full"):
        log.warning("BRIDGE_UPLINK_WEB=%r is not off or full; using off", uplink_web)
        uplink_web = "off"
    cfg.uplink_web = uplink_web
    if "BRIDGE_NOTIFY_UPLINK" in os.environ:
        cfg.notify_uplink = _as_bool(os.environ.get("BRIDGE_NOTIFY_UPLINK"), False)
    if "BRIDGE_NOTIFY_MACHINE_ID" in os.environ:
        cfg.notify_machine_id = os.environ.get("BRIDGE_NOTIFY_MACHINE_ID", "").strip().lower()
    cfg.orphan_child_stop = os.environ.get(
        "BRIDGE_ORPHAN_CHILD_STOP", ""
    ).strip().lower() in {"1", "true", "yes", "on"}
    if "BRIDGE_LOOP_LAG_DUMP" in os.environ:
        cfg.loop_lag_dump = _as_bool(os.environ.get("BRIDGE_LOOP_LAG_DUMP"), True)
    if "BRIDGE_LOOP_LAG_THRESHOLD_S" in os.environ:
        try:
            cfg.loop_lag_threshold_s = float(os.environ["BRIDGE_LOOP_LAG_THRESHOLD_S"])
        except ValueError:
            pass
    cfg.hermes_hq_base_url = (
        os.environ.get("HERMES_HQ_BASE_URL", cfg.hermes_hq_base_url).strip()
        or cfg.hermes_hq_base_url
    )
    cfg.hermes_hq_token = os.environ.get("HERMES_HQ_TOKEN", "").strip()
    if "BRIDGE_HQ_ENABLED" in os.environ:
        cfg.hq_enabled = _as_bool(os.environ.get("BRIDGE_HQ_ENABLED"), False)
    cfg.data_dir = os.environ.get("BRIDGE_DATA_DIR", "data")
    cfg.tg_bot_token = os.environ.get("BRIDGE_TG_BOT_TOKEN", "").strip()
    cfg.tg_allowed_chat_ids = _parse_chat_ids(
        os.environ.get("BRIDGE_TG_ALLOWED_CHAT_IDS", "")
    )
    try:
        cfg.warm_idle_s = float(os.environ.get("BRIDGE_WARM_IDLE_S", cfg.warm_idle_s))
    except ValueError:
        pass
    try:
        cfg.warm_max_sessions = int(
            os.environ.get("BRIDGE_WARM_MAX_SESSIONS", cfg.warm_max_sessions)
        )
    except ValueError:
        pass
    cfg.cors_origins = [
        x.strip().rstrip("/")
        for x in os.environ.get("BRIDGE_CORS_ORIGINS", "").split(",")
        if x.strip()
    ]

    config_file = config_path or os.environ.get("BRIDGE_CONFIG_FILE")
    path = Path(config_file) if config_file else Path("config.yaml")
    if not path.exists():
        path = Path("config.example.yaml")
        # GOOSE audit L-3: silently serving example config hides operator
        # mistakes (missing file, wrong cwd) — say it out loud.
        if path.exists():
            log.warning(
                "config.yaml not found — falling back to %s "
                "(agents/profiles are the example defaults)", path,
            )

    config_root = Path.cwd()
    if path.exists():
        config_root = path.resolve().parent
        with open(path, "r", encoding="utf-8") as f:
            raw = yaml.safe_load(f) or {}
        cfg.agents = _parse_agents(raw.get("agents", []))
        cfg.actions = _parse_actions(raw.get("actions", []))
        cfg.jobs = _parse_jobs(raw.get("jobs", []) or [])
        if "room" in raw:
            cfg.room = parse_room(raw.get("room"))
        # P1-7: workspace_roots is an explicit allowlist (AB-D28b), not auto-derived
        # from agent cwd fields. Operator must explicitly list allowed directories.
        cfg.workspace_roots = raw.get("workspace_roots", []) or []
        notify = raw.get("notify") if isinstance(raw.get("notify"), dict) else {}
        if "BRIDGE_NOTIFY_UPLINK" not in os.environ and "uplink" in notify:
            cfg.notify_uplink = _as_bool(notify.get("uplink"), False)
        if (
            "BRIDGE_NOTIFY_MACHINE_ID" not in os.environ
            and str(notify.get("machine_id") or "").strip()
        ):
            cfg.notify_machine_id = str(notify.get("machine_id")).strip().lower()
        hq = raw.get("hermes_hq", {}) or {}
        if isinstance(hq, dict) and hq.get("base_url") and "HERMES_HQ_BASE_URL" not in os.environ:
            cfg.hermes_hq_base_url = str(hq.get("base_url") or "").strip()
        if isinstance(hq, dict) and hq.get("token") and "HERMES_HQ_TOKEN" not in os.environ:
            cfg.hermes_hq_token = str(hq.get("token") or "").strip()
        if "BRIDGE_HQ_ENABLED" not in os.environ:
            if "hq_enabled" in raw:
                cfg.hq_enabled = _as_bool(raw.get("hq_enabled"), False)
            elif isinstance(hq, dict) and "enabled" in hq:
                cfg.hq_enabled = _as_bool(hq.get("enabled"), False)
        paths = raw.get("paths", {}) or {}
        # .env wins over YAML for data_dir if explicitly set; else YAML value.
        if "BRIDGE_DATA_DIR" not in os.environ and paths.get("data_dir"):
            cfg.data_dir = paths["data_dir"]
        if "BRIDGE_LOOP_LAG_DUMP" not in os.environ and "loop_lag_dump" in raw:
            cfg.loop_lag_dump = _as_bool(raw.get("loop_lag_dump"), True)
        if (
            "BRIDGE_LOOP_LAG_THRESHOLD_S" not in os.environ
            and raw.get("loop_lag_threshold_s") not in (None, "")
        ):
            try:
                cfg.loop_lag_threshold_s = float(raw.get("loop_lag_threshold_s"))
            except (TypeError, ValueError):
                pass

    # BL-061: pin data_dir absolute against the config file's directory (or
    # cwd when no YAML). Stops recovery writing a different bridge.db if the
    # starter's cwd drifts from the project root.
    data = Path(cfg.data_dir)
    if not data.is_absolute():
        cfg.data_dir = str((config_root / data).resolve())
    else:
        cfg.data_dir = str(data.resolve())

    if not cfg.agents:
        cfg.agents = list(DEFAULT_PROFILES)

    # BL-117: phone-editable nickname in data/settings.json wins over env.
    # Empty file/field keeps BRIDGE_MACHINE_NAME / hostname fallback.
    try:
        from agent_bridge.settings_store import get_machine_name

        stored = get_machine_name(cfg.data_dir)
        if stored:
            cfg.machine_name = stored
    except Exception:  # noqa: BLE001 — never block serve on settings I/O
        log.exception("settings.json machine_name load failed")

    return cfg


def parse_profile_env(raw, profile_id: str) -> dict[str, str]:
    """Return a profile's env map, or raise without echoing a secret value.

    Only allowlisted names are accepted. A name or value that looks like a
    token or a secret is refused even if someone later adds that name.
    """
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError(f"agent {profile_id}: env must be a map of names to values")
    out: dict[str, str] = {}
    for name, value in raw.items():
        key = name if isinstance(name, str) else str(name)
        _reject_profile_env_entry(profile_id, key, value)
        out[key] = value
    return out


def _reject_profile_env_entry(profile_id: str, name: str, value) -> None:
    upper = name.upper()
    if (
        any(mark in upper for mark in _SECRET_NAME_MARKS)
        or upper == "KEY"
        or upper.endswith("_KEY")
    ):
        raise ValueError(f"agent {profile_id}: env name {name!r} looks like a secret")
    if name not in PROFILE_ENV_ALLOWLIST:
        raise ValueError(f"agent {profile_id}: env name {name!r} is not allowlisted")
    if not isinstance(value, str) or not _SAFE_ENV_VALUE.fullmatch(value):
        raise ValueError(
            f"agent {profile_id}: env {name} must be a plain word, not a secret"
        )
    lowered = value.lower()
    if any(mark in lowered for mark in _SECRET_VALUE_MARKS):
        raise ValueError(f"agent {profile_id}: env {name} looks like a secret")
    if len(value) >= 32 and all(char in "0123456789abcdefABCDEF" for char in value):
        raise ValueError(f"agent {profile_id}: env {name} looks like a secret")


def _reject_plan_with_always_approve(profile: AgentProfile) -> None:
    """Reject contradictory Grok approval settings before launch."""
    if (profile.kind or "").strip().lower() != "grok":
        return
    mode = (profile.permission_mode or "").strip().lower()
    if mode not in ("plan", "default"):
        return
    argv = list(profile.extra_args) + list(profile.command)
    if "--always-approve" in argv:
        raise ValueError(
            f"agent {profile.id}: permission_mode {mode!r} cannot be launched "
            "with --always-approve"
        )


def _parse_agents(raw_agents: list) -> list[AgentProfile]:
    out: list[AgentProfile] = []
    for i, a in enumerate(raw_agents):
        if not isinstance(a, dict):
            continue
        profile = AgentProfile(
            id=str(a.get("id", f"agent-{i + 1}")),
            label=str(a.get("label", a.get("id", f"Agent {i + 1}"))),
            kind=str(a.get("kind", "mock")).strip().lower(),
            enabled=bool(a.get("enabled", True)),
            cwd=str(a.get("cwd", "") or ""),
            model=str(a.get("model", "") or ""),
            permission_mode=str(a.get("permission_mode") or "default"),
            timeout=float(a.get("timeout", 0)),
            # Missing key → 180s stall clock (progress-aware; issue #25).
            idle_timeout=float(
                a["idle_timeout"] if "idle_timeout" in a else 180
            ),
            extra_args=[str(x) for x in (a.get("extra_args") or [])],
            command=[str(x) for x in (a.get("command") or [])],
            warm=bool(a.get("warm", False)),
            instructions_file=str(a.get("instructions_file", "") or ""),
            env=parse_profile_env(a.get("env"), str(a.get("id", f"agent-{i + 1}"))),
        )
        _reject_plan_with_always_approve(profile)
        out.append(profile)
    return out


def _parse_actions(raw_actions: list) -> list[ActionDef]:
    """BL-050: parse predefined actions from config.yaml.

    Each action must have an id, label, and command (list of strings).
    The command is the full argv — no user input is ever interpolated.
    """
    out: list[ActionDef] = []
    for a in raw_actions:
        if not isinstance(a, dict):
            continue
        cmd = [str(x) for x in (a.get("command") or [])]
        if not a.get("id") or not cmd:
            continue  # skip malformed entries silently
        out.append(
            ActionDef(
                id=str(a["id"]),
                label=str(a.get("label", a["id"])),
                command=cmd,
                description=str(a.get("description", "") or ""),
                confirm_text=str(a.get("confirm", "") or ""),
                category=str(a.get("category", "general") or "general"),
                timeout=float(a.get("timeout", 30)),
            )
        )
    return out


def _parse_jobs(raw_jobs: list) -> list[JobDef]:
    """Parse detached job templates from config.yaml (fixed argv only)."""
    out: list[JobDef] = []
    for j in raw_jobs:
        if not isinstance(j, dict):
            continue
        cmd = [str(x) for x in (j.get("command") or [])]
        if not j.get("id") or not cmd:
            continue
        out.append(
            JobDef(
                id=str(j["id"]),
                label=str(j.get("label", j["id"])),
                command=cmd,
                description=str(j.get("description", "") or ""),
                timeout=float(j.get("timeout", 3600)),
                idle_timeout=float(
                    j["idle_timeout"] if "idle_timeout" in j else 300
                ),
                cwd=str(j.get("cwd", "") or ""),
            )
        )
    return out


def _as_bool(value, default: bool = False) -> bool:
    """YAML bools stay bools. Strings accept 1/true/yes/on only."""
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def _parse_chat_ids(raw: str) -> list[int]:
    ids: list[int] = []
    for part in raw.replace(";", ",").split(","):
        part = part.strip()
        if not part:
            continue
        try:
            ids.append(int(part))
        except ValueError:
            continue
    return ids


def _load_dotenv(path: Path) -> None:
    """Minimal .env loader — no external dependency."""
    if not path.exists():
        return
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            key = key.strip()
            value = value.strip().strip("'\"")
            if key and key not in os.environ:
                os.environ[key] = value
