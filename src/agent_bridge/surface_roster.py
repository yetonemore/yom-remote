"""CLI surface metadata for Yom Remote.

BRIDGE_SURFACE_ROSTER can select an operator-owned JSON registry.
Otherwise the package uses identity/surfaces.json.

An id matches a ``surface_id`` first, then an alias. An unknown id is not
mapped to a guess. The model recorded on a run is the one the CLI reports.
When the CLI reports nothing, the profile's configured model is stored.
A roster alias does not drop that model or replace the profile's label.
The roster default is used only when the profile names no model and the
roster still has one.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Optional

_CACHE: Optional["Roster"] = None
_TEXT_MAX = 200


@dataclass(frozen=True)
class SurfaceRow:
    surface_id: str
    agent_code: str
    surface_runtime: str
    aliases: tuple[str, ...]
    default_model_identifier: Optional[str]
    configured_tool_slug: Optional[str]
    model_status: str


@dataclass(frozen=True)
class Roster:
    surfaces: tuple[SurfaceRow, ...]
    by_id: dict[str, SurfaceRow]
    offered: dict[str, str]
    absent: frozenset[str]
    source: str


def packaged_roster_path() -> Path:
    return Path(__file__).resolve().parent / "identity" / "surfaces.json"


def roster_search_paths() -> list[Path]:
    """Harness file first, then the pinned copy."""
    paths: list[Path] = []
    explicit = os.environ.get("BRIDGE_SURFACE_ROSTER", "").strip()
    if explicit:
        paths.append(Path(explicit))
    paths.append(packaged_roster_path())
    return paths


def reset_roster_cache() -> None:
    global _CACHE
    _CACHE = None


def load_roster(*, path: Optional[Path] = None, force: bool = False) -> Roster:
    global _CACHE
    if path is not None:
        _CACHE = _parse(Path(path).read_text(encoding="utf-8"), source=str(path))
        return _CACHE
    if _CACHE is not None and not force:
        return _CACHE
    for candidate in roster_search_paths():
        if candidate.is_file():
            _CACHE = _parse(candidate.read_text(encoding="utf-8"), source=str(candidate))
            return _CACHE
    _CACHE = Roster((), {}, {}, frozenset(), source="")
    return _CACHE


def resolve_surface(agent_id: str) -> Optional[SurfaceRow]:
    """Match ``surface_id`` first, then aliases. Unknown ids stay unknown."""
    text = (agent_id or "").strip()
    if not text:
        return None
    roster = load_roster()
    return roster.by_id.get(text)


def picker_label(profile) -> str:
    """Machine-card name. The profile label wins over a roster alias."""
    label = str(getattr(profile, "label", "") or "").strip()
    if label:
        return label
    fallback = str(getattr(profile, "id", "") or "")
    row = resolve_surface(fallback)
    if (
        row is not None
        and row.default_model_identifier
        and row.model_status != "unavailable"
    ):
        return row.default_model_identifier
    return fallback


def profile_model(profile) -> str:
    """Configured model slug on the profile. An alias does not clear it."""
    return str(getattr(profile, "model", "") or "").strip()


def profile_surface(profile, *, live: bool, room=None) -> dict:
    """One row of the machine card sent to the local API and the gateway.

    ``room_capable`` is true only when a recipe exists and its scratch
    directory, card file (if set), and agy/qoder isolation directory are
    on disk. Each call checks again. Callers that omit ``room`` use the
    safe defaults, so agy and qoder report false.
    """
    from agent_bridge.room import RoomConfig, surface_room_capable

    settings = room if room is not None else RoomConfig()
    return {
        "id": profile.id,
        "label": picker_label(profile),
        "model": profile_model(profile),
        "kind": profile.kind,
        "live": bool(live),
        "room_capable": surface_room_capable(profile, settings),
    }


def launch_model(profile) -> str:
    """Model flag to pass to the CLI. Same string the profile configures."""
    return profile_model(profile)


def build_run_identity(
    profile,
    reported_model: str = "",
    previous: Optional[dict] = None,
) -> dict:
    """One harness record for a run.

    A CLI report wins. Otherwise the profile's configured model is
    ``configured``. A roster alias does not drop it. The roster default
    is used only when the profile names no model. The timestamp is the
    run's first stamp and is kept when a later report arrives.
    """
    row = resolve_surface(str(getattr(profile, "id", "") or ""))
    reported = (reported_model or "").strip()
    prior = previous if isinstance(previous, dict) else {}
    if reported:
        model_identifier = _identifier_for_report(reported)
        model_source = "reported" if model_identifier else None
    elif (
        prior.get("model_source") == "reported"
        and isinstance(prior.get("model_identifier"), str)
        and prior.get("model_identifier")
    ):
        model_identifier = prior["model_identifier"]
        model_source = "reported"
    else:
        model_identifier = _configured_identifier(profile, row)
        model_source = "configured" if model_identifier else None
    stamp = prior.get("timestamp") if _has_zone(prior.get("timestamp")) else _now_stamp()
    return {
        "agent_code": row.agent_code if row is not None else None,
        "surface_runtime": row.surface_runtime if row is not None else None,
        "model_identifier": model_identifier,
        "model_source": model_source,
        "timestamp": stamp,
        "surface_id": row.surface_id if row is not None else None,
    }


def _configured_identifier(profile, row: Optional[SurfaceRow]) -> Optional[str]:
    """Display name for the profile's model. Empty model may use the roster."""
    model = profile_model(profile)
    if model:
        return _identifier_for_report(model)
    if (
        row is not None
        and row.default_model_identifier
        and row.model_status != "unavailable"
    ):
        return row.default_model_identifier
    return None


def _identifier_for_report(raw: str) -> Optional[str]:
    if not raw or len(raw) > _TEXT_MAX:
        return None
    base = raw.split("[", 1)[0].strip()
    roster = load_roster()
    for row in roster.surfaces:
        slug = (row.configured_tool_slug or "").strip()
        if slug and slug == base and row.default_model_identifier:
            return row.default_model_identifier
    offered = roster.offered.get(base)
    if offered:
        return offered
    return raw


def _now_stamp() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _has_zone(value: object) -> bool:
    if not isinstance(value, str) or not value.strip():
        return False
    text = value.strip()
    probe = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        parsed = datetime.fromisoformat(probe)
    except ValueError:
        return False
    return parsed.tzinfo is not None


def _parse(text: str, source: str) -> Roster:
    data = json.loads(text)
    rows: list[SurfaceRow] = []
    by_id: dict[str, SurfaceRow] = {}
    for item in data.get("surfaces") or []:
        if not isinstance(item, dict):
            continue
        surface_id = str(item.get("surface_id") or "").strip()
        if not surface_id:
            continue
        aliases = tuple(
            str(alias).strip()
            for alias in (item.get("aliases") or [])
            if str(alias).strip()
        )
        default = item.get("default_model_identifier")
        slug = item.get("configured_tool_slug")
        row = SurfaceRow(
            surface_id=surface_id,
            agent_code=str(item.get("agent_code") or "").strip(),
            surface_runtime=str(item.get("surface_runtime") or "").strip(),
            aliases=aliases,
            default_model_identifier=str(default).strip() if isinstance(default, str) and default.strip() else None,
            configured_tool_slug=str(slug).strip() if isinstance(slug, str) and slug.strip() else None,
            model_status=str(item.get("model_status") or "").strip(),
        )
        rows.append(row)
        # surface_id wins over an alias that collides with it.
        by_id.setdefault(surface_id, row)
    for row in rows:
        for alias in row.aliases:
            by_id.setdefault(alias, row)
    offered: dict[str, str] = {}
    observed = data.get("antigravity_cli_observed") or {}
    if isinstance(observed, dict):
        for item in observed.get("offered") or []:
            if not isinstance(item, dict):
                continue
            slug = str(item.get("tool_slug") or "").strip()
            name = str(item.get("model_identifier") or "").strip()
            if slug and name:
                offered[slug] = name
        absent = frozenset(
            str(slug).strip()
            for slug in (observed.get("absent") or [])
            if str(slug).strip()
        )
    else:
        absent = frozenset()
    return Roster(tuple(rows), by_id, offered, absent, source=source)
