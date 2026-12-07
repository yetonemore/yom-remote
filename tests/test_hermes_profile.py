"""Hermes role-profile argv: Coordinator is hermes -p coordinator, not a machine row."""

from agent_bridge.acp_warm import build_acp_args
from agent_bridge.models import AgentProfile
from agent_bridge.procs import hermes_argv_parts
from agent_bridge.runner import build_turn_args, parse_hermes_quiet
from agent_bridge.runtime.capabilities import mode_capabilities


def test_coordinator_profile_flag_before_acp():
    p = AgentProfile(
        id="hermes-coordinator",
        label="Coordinator",
        kind="hermes",
        extra_args=["-p", "coordinator"],
        cwd="C:/tmp",
        warm=True,
    )
    prefix, rest = hermes_argv_parts(p)
    assert prefix == ["hermes", "-p", "coordinator"]
    assert rest == []
    args = build_acp_args(p)
    assert args[:4] == ["hermes", "-p", "coordinator", "acp"]
    assert "--accept-hooks" not in args


def test_default_hermes_has_no_profile_flag():
    p = AgentProfile(id="hermes", label="Hermes", kind="hermes", cwd="C:/tmp")
    assert build_acp_args(p) == ["hermes", "acp"]


def test_headless_coordinator_prefix():
    p = AgentProfile(
        id="hermes-coordinator",
        label="Coordinator",
        kind="hermes",
        extra_args=["-p", "coordinator"],
        cwd="C:/tmp",
    )
    args, sid = build_turn_args(p, "hello", "")
    assert args[:4] == ["hermes", "-p", "coordinator", "chat"]
    assert sid == ""


def test_parse_hermes_quiet_session_line():
    reply, sid = parse_hermes_quiet(
        "session_id: abc-123\nCoordinator/HRMS: ready\n", ""
    )
    assert sid == "abc-123"
    assert "Coordinator/HRMS: ready" in reply


def test_hermes_warm_exposes_stop_and_resume():
    """ACP warm is structured; missing table hid Stop (Codex-class bug)."""
    caps = mode_capabilities("hermes", "warm")
    assert caps["can_stop"] is True
    assert caps["can_resume_session"] is True
    assert caps["has_structured_progress"] is True
    assert caps["can_followup"] is True
    assert caps["can_answer_permission"] is False


def test_hermes_headless_resume_is_not_structured():
    """Quiet chat -Q is text; do not copy structured=True just to show Stop."""
    caps = mode_capabilities("hermes", "headless")
    assert caps["can_stop"] is True
    assert caps["can_resume_session"] is True
    assert caps["has_structured_progress"] is False
