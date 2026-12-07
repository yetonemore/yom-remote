"""Roster resolution, picker names, and the harness record on a run."""

from __future__ import annotations

import json
from datetime import datetime

from agent_bridge.config import BridgeConfig
from agent_bridge.models import AgentProfile, TurnResult
from agent_bridge.runner import build_turn_args
from agent_bridge.runtime.registry import RuntimeRegistry
from agent_bridge.service import ChatService
from agent_bridge.surface_roster import (
    build_run_identity,
    launch_model,
    load_roster,
    packaged_roster_path,
    picker_label,
    profile_surface,
    reset_roster_cache,
    resolve_surface,
)


def _profile(agent_id, label, **kw) -> AgentProfile:
    base = dict(id=agent_id, label=label, kind="mock", enabled=True, model="")
    base.update(kw)
    return AgentProfile(**base)


def _cfg(*profiles) -> BridgeConfig:
    return BridgeConfig(agents=list(profiles))


def test_packaged_roster_resolves_old_ids(monkeypatch):
    monkeypatch.setenv("BRIDGE_SURFACE_ROSTER", str(packaged_roster_path()))
    reset_roster_cache()
    try:
        assert packaged_roster_path().is_file()
        assert resolve_surface("grk").surface_id == "grk"
        assert resolve_surface("grk-g46").surface_id == "grk"
        assert resolve_surface("agy-pro").surface_id == "ag-pro"
        assert resolve_surface("hermes-coordinator").surface_id == "hermes-coordinator"
        assert resolve_surface("not-a-surface") is None
        assert "gemini-3.1-pro-high" in load_roster().absent
    finally:
        reset_roster_cache()


def test_exact_profile_wins_and_aliases_do_not_guess():
    disabled_grok = _profile("grok", "Grok Build", kind="grok", enabled=False)
    live_grok = _profile("grk-g46", "Grok 4.7", kind="grok", model="grok-4.7")
    dead = _profile(
        "agy-pro", "AG 3.1 Pro", kind="agy",
        model="gemini-3.1-pro-high", enabled=False,
    )
    live_ag = _profile(
        "ag-g31pro", "AG 3.1 Pro", kind="agy", model="gemini-3.1-pro-high",
    )
    cfg = _cfg(disabled_grok, live_grok, dead, live_ag)
    assert cfg.agent("grk-g46").id == "grk-g46"
    assert cfg.agent("grk").id == "grk-g46"
    assert cfg.agent("grok").id == "grok"
    assert cfg.agent("grok").enabled is False
    assert cfg.agent("ag-pro").id == "ag-g31pro"
    assert cfg.agent("no-such") is None

    both = _cfg(
        _profile("grk-g46", "A", enabled=True),
        _profile("grok", "B", enabled=True),
    )
    assert both.agent("grk") is None
    assert both.agent("grok").id == "grok"


def test_profile_row_keeps_label_and_model_when_alias_is_unavailable():
    """Uplink name and dispatch model come from the profile, not the alias row."""
    ag = _profile("ag-g31pro", "AG 3.1 Pro", kind="agy", model="gemini-3.1-pro-high")
    assert picker_label(ag) == "AG 3.1 Pro"
    card = profile_surface(ag, live=True)
    assert card == {
        "id": "ag-g31pro",
        "label": "AG 3.1 Pro",
        "model": "gemini-3.1-pro-high",
        "kind": "agy",
        "live": True,
        "room_capable": False,
    }
    assert launch_model(ag) == "gemini-3.1-pro-high"
    args, _sid = build_turn_args(ag, "hello", "")
    assert args[args.index("--model") + 1] == "gemini-3.1-pro-high"

    ident = build_run_identity(ag)
    assert ident["surface_id"] == "ag-pro"
    assert ident["model_identifier"] == "gemini-3.1-pro-high"
    assert ident["model_source"] == "configured"
    assert ident["agent_code"] == "AG"

    # Roster default "Grok 4.7" must not replace a profile wired to 4.6.
    server = _profile("grk-g46", "Grok 4.6", kind="grok", model="grok-4.6")
    assert picker_label(server) == "Grok 4.6"
    assert profile_surface(server, live=False)["model"] == "grok-4.6"
    hub_ident = build_run_identity(server)
    assert hub_ident["model_identifier"] == "grok-4.6"
    assert hub_ident["model_source"] == "configured"
    assert hub_ident["surface_id"] == "grk"

    # A slug the roster names still uses that display name.
    laptop = _profile("grk-g46", "Grok 4.7", kind="grok", model="grok-4.7")
    assert picker_label(laptop) == "Grok 4.7"
    assert build_run_identity(laptop)["model_identifier"] == "Grok 4.7"

    # A label on the profile is kept. An empty label may use a wired roster default.
    assert picker_label(_profile("cld-opus", "Claude Opus 5.5")) == "Claude Opus 5.5"
    assert picker_label(_profile("ag-g38flash", "AG 3.8 Flash")) == "AG 3.8 Flash"
    assert picker_label(_profile("hermes", "Hermes")) == "Hermes"
    assert picker_label(_profile("custom-box", "Keep me")) == "Keep me"
    assert picker_label(_profile("grk-g46", "", kind="grok")) == "Grok 4.7"


def test_profile_model_is_launched_for_grok_and_flash():
    grok = _profile("grk-g46", "Grok 4.7", kind="grok", model="grok-4.7")
    args, _sid = build_turn_args(grok, "hello", "")
    assert args[args.index("--model") + 1] == "grok-4.7"

    flash = _profile(
        "ag-g38flash", "AG 3.8 Flash", kind="agy", model="gemini-3.8-flash-high",
    )
    args, _sid = build_turn_args(flash, "hello", "")
    assert args[args.index("--model") + 1] == "gemini-3.8-flash-high"


def test_run_identity_prefers_the_report_and_keeps_the_stamp():
    grok = _profile("grk-g46", "Grok 4.7", kind="grok", model="grok-4.7")
    first = build_run_identity(grok)
    assert first["agent_code"] == "GRK"
    assert first["surface_runtime"] == "Grok Build CLI"
    assert first["model_identifier"] == "Grok 4.7"
    assert first["model_source"] == "configured"
    assert first["surface_id"] == "grk"
    parsed = datetime.fromisoformat(first["timestamp"])
    assert parsed.tzinfo is not None

    later = build_run_identity(grok, reported_model="grok-4.7[1m]", previous=first)
    assert later["model_identifier"] == "Grok 4.7"
    assert later["model_source"] == "reported"
    assert later["timestamp"] == first["timestamp"]

    ag = _profile("ag-g31pro", "AG 3.1 Pro", kind="agy", model="gemini-3.1-pro-high")
    configured = build_run_identity(ag)
    assert configured["model_identifier"] == "gemini-3.1-pro-high"
    assert configured["model_source"] == "configured"
    assert configured["surface_id"] == "ag-pro"
    reported = build_run_identity(ag, reported_model="gemini-3.1-pro-high", previous=configured)
    assert reported["model_identifier"] == "gemini-3.1-pro-high"
    assert reported["model_source"] == "reported"

    named = build_run_identity(ag, reported_model="gemini-3.8-flash-high")
    assert named["model_identifier"] == "Gemini 3.8 Flash High"
    assert named["model_source"] == "reported"

    hermes = _profile("hermes", "Hermes", kind="hermes")
    seat = build_run_identity(hermes)
    assert seat["model_identifier"] is None
    assert seat["surface_id"] == "hermes"


def test_harness_file_wins_and_a_missing_file_still_resolves(tmp_path, monkeypatch):
    root = tmp_path / "harness"
    path = root / ".agent" / "identity" / "surfaces.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({
        "surfaces": [{
            "surface_id": "grk",
            "agent_code": "GRK",
            "surface_runtime": "From harness",
            "aliases": ["grk-g46"],
            "default_model_identifier": "Grok From Harness",
            "configured_tool_slug": "grok-4.7",
            "model_status": "configured",
        }],
    }), encoding="utf-8")
    monkeypatch.setenv("BRIDGE_SURFACE_ROSTER", str(path))
    reset_roster_cache()
    try:
        assert resolve_surface("grk-g46").surface_runtime == "From harness"
    finally:
        reset_roster_cache()

    monkeypatch.setenv("BRIDGE_SURFACE_ROSTER", str(tmp_path / "missing.json"))
    reset_roster_cache()
    try:
        row = resolve_surface("grk-g46")
        assert row is not None and row.surface_id == "grk"
        assert load_roster().source.endswith("surfaces.json")
    finally:
        reset_roster_cache()


def test_begin_and_refresh_keep_identity_on_the_run():
    grok = _profile("grk-g46", "Grok 4.7", kind="grok", model="grok-4.7")
    first = build_run_identity(grok)
    reg = RuntimeRegistry()
    snap, _sink = reg.begin("c1", run_id="r1", surface="grk-g46", kind="grok", identity=first)
    assert snap.extra["identity"]["model_source"] == "configured"
    assert snap.extra["identity"] is not first

    svc = ChatService.__new__(ChatService)
    svc.runtime = reg
    svc.config = _cfg(grok)
    ChatService._refresh_run_identity(
        svc, "c1", TurnResult(ok=True, reply="hi", model_id="grok-4.7"),
    )
    ident = reg.snapshot("c1").extra["identity"]
    assert ident["model_identifier"] == "Grok 4.7"
    assert ident["model_source"] == "reported"
    assert ident["timestamp"] == first["timestamp"]
    assert ident["surface_id"] == "grk"
