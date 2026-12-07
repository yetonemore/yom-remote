"""Per-session capability manifest (Track B C2 / synthesis §C2).

Every active run exposes a runtime-derived capability set for the actual
surface × mode × session. All optional interactive controls default to
``false`` and are enabled only when positively proven:

1. provider/session handshake or advertised capability (strongest);
2. verified adapter/mode static table (Phase-0 wire evidence);
3. ``false``.

A visible control must never be a promise the runtime cannot honor. The
server computes and enforces capabilities; the UI only hides/disables.
"""

from __future__ import annotations

from typing import Any

CAPABILITY_FIELDS = (
    "can_stop",
    "can_followup",
    "can_btw",
    "can_steer_midrun",
    "can_answer_permission",
    "can_answer_input",
    "can_reconnect_replay",
    "has_structured_progress",
    "has_native_tail",
    "can_resume_session",
)


def default_capabilities() -> dict[str, bool]:
    """Everything false — the only safe starting point."""
    return {name: False for name in CAPABILITY_FIELDS}


# Verified mode table (Phase-0 wire + this codebase's transport truth).
# ``btw``/``followup`` are a Bridge queueing capability (the message is
# serialized behind the current turn on the same CLI session), so they depend
# on session continuity + the chat transport, not on the provider.
_MODE_TABLE: dict[tuple[str, str], dict[str, bool]] = {}


def _entry(
    kind: str,
    mode: str,
    *,
    structured: bool,
    resume: bool,
    native_tail: bool = True,
    followup: bool = True,
) -> None:
    caps = default_capabilities()
    caps["can_stop"] = True           # Bridge always owns process kill authority
    caps["can_reconnect_replay"] = True
    caps["has_structured_progress"] = structured
    caps["has_native_tail"] = native_tail
    caps["can_resume_session"] = resume
    caps["can_followup"] = followup
    caps["can_btw"] = followup
    _MODE_TABLE[(kind, mode)] = caps


# Warm surfaces — structured wire protocols (Phase-0 FULL/PARTIAL grades).
_entry("grok", "warm", structured=True, resume=True)
_entry("goose", "warm", structured=True, resume=True)
_entry("claude", "warm", structured=True, resume=True)
_entry("qoder", "warm", structured=True, resume=True)

# Codex warm (openai-codex SDK 0.147.0): shared app-server daemon, one
# thread per conversation. Stop = per-turn SDK interrupt (the daemon is
# shared, so it is never killed); thread_resume continuity is live-proven
# on both hosts (2026-09-01). The SDK consumes its wire notifications
# internally — no raw tail and no structured progress projection reach the
# runtime today, so both stay honestly false. A MISSING entry left this
# surface all-false and hid the phone Stop button entirely (issue #5 P0,
# live repro 2026-09-02, Workstation conv 976d43539bf7).
_entry("codex", "warm", structured=False, resume=True, native_tail=False)

# Hermes ACP warm (kind already spawned via acp_warm). Structured JSON-RPC
# like grok/goose. Headless `hermes chat -Q` is quiet text — resume via
# --resume, but do not claim structured progress (CDX 2026-09-18).
_entry("hermes", "warm", structured=True, resume=True)

# Headless surfaces. grok/goose headless are text (OPAQUE-BUT-LIVE); the
# claude/qoder headless stream-json upgrade is live-verified on Server before it
# is graded structured here (Track B live capability check).
_entry("grok", "headless", structured=False, resume=True)
_entry("goose", "headless", structured=False, resume=True)
_entry("hermes", "headless", structured=False, resume=True)
_entry("claude", "headless", structured=True, resume=True)
_entry("qoder", "headless", structured=True, resume=True)
_entry("codex", "headless", structured=True, resume=True)
_entry("agy", "headless", structured=True, resume=True)

# No session continuity, no structured progress — Stop only.
_entry("generic", "headless", structured=False, resume=False,
       native_tail=True, followup=False)
_entry("mock", "headless", structured=False, resume=False,
       native_tail=False, followup=False)
_entry("mock", "warm", structured=False, resume=False,
       native_tail=False, followup=False)
_entry("generic", "warm", structured=False, resume=False,
       native_tail=True, followup=False)


def mode_capabilities(kind: str, mode: str) -> dict[str, bool]:
    """Static verified table; unknown surface × mode stays all-false."""
    base = _MODE_TABLE.get((kind, mode))
    if base is None:
        return default_capabilities()
    return dict(base)


def apply_handshake(
    caps: dict[str, bool], handshake: dict[str, Any] | None
) -> dict[str, bool]:
    """Fold a session-advertised handshake into the manifest.

    Handshake facts can only CONFIRM positively-proven capabilities; they
    never enable an operator answer channel the Bridge does not implement
    (no phone approve/input UI exists for any current surface, so
    ``can_answer_permission`` / ``can_answer_input`` stay false even when a
    provider advertises an interaction protocol).
    """
    out = dict(caps)
    if not isinstance(handshake, dict) or not handshake:
        return out
    advertised = handshake.get("capabilities")
    if isinstance(advertised, list):
        names = {str(x) for x in advertised if isinstance(x, str)}
        # Advertised interrupt/cancel receipts confirm native Stop support.
        if any(n.startswith("interrupt") for n in names):
            out["can_stop"] = True
    # A handshake proves the session is live and structured on its wire.
    if handshake.get("session_id") or handshake.get("permission_mode"):
        out.setdefault("has_structured_progress", False)
    # loadSession / resume advertisement confirms session continuity.
    if handshake.get("load_session") or handshake.get("can_resume"):
        out["can_resume_session"] = True
    return out


def capabilities_for_run(
    kind: str,
    mode: str,
    handshake: dict[str, Any] | None = None,
) -> dict[str, bool]:
    caps = mode_capabilities(kind, mode)
    return apply_handshake(caps, handshake)


def project(payload: dict[str, Any] | None) -> dict[str, bool]:
    """Normalize any persisted capability dict to the canonical fields."""
    out = default_capabilities()
    if isinstance(payload, dict):
        for key in CAPABILITY_FIELDS:
            out[key] = bool(payload.get(key, False))
    return out
