"""A profile can pin its working folder and a standing instructions file.

The folder field already existed. The instructions file is prepended once,
on a live turn, and is not applied in mock mode. No CSS and no layout.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from agent_bridge.config import load_config
from agent_bridge.models import AgentProfile, TurnResult
from agent_bridge.runner import check_live_cwd, with_profile_instructions


def test_yaml_profile_keeps_cwd_and_instructions_file(tmp_path, monkeypatch):
    monkeypatch.delenv("BRIDGE_CONFIG_FILE", raising=False)
    work = tmp_path / "coordinator-work"
    work.mkdir()
    card = tmp_path / "coordinator.md"
    card.write_text("# Coordinator\nCARD-COORDINATOR\n", encoding="utf-8")
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        "agents:\n"
        "  - id: coordinator\n"
        "    label: Coordinator\n"
        "    kind: grok\n"
        f"    cwd: {work}\n"
        f"    instructions_file: {card}\n",
        encoding="utf-8",
    )
    loaded = load_config(str(config_path))
    profile = loaded.agent("coordinator")
    assert profile is not None
    assert profile.cwd == str(work)
    assert profile.instructions_file == str(card)
    assert check_live_cwd(profile) == ""


def test_with_profile_instructions_empty_relative_missing_and_blank(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    bare = AgentProfile(id="coordinator", label="Coordinator", kind="grok", cwd=str(work))
    assert with_profile_instructions(bare, "hello") == "hello"

    card = work / "card.md"
    card.write_text("CARD-COORDINATOR\n", encoding="utf-8")
    relative = AgentProfile(
        id="coordinator", label="Coordinator", kind="grok",
        cwd=str(work), instructions_file="card.md",
    )
    framed = with_profile_instructions(relative, "hello")
    assert "=== BEGIN PROFILE INSTRUCTIONS ===" in framed
    assert "CARD-COORDINATOR" in framed
    assert framed.endswith("hello")
    assert framed.index("CARD-COORDINATOR") < framed.index("hello")

    missing = AgentProfile(
        id="coordinator", label="Coordinator", kind="grok",
        cwd=str(work), instructions_file="missing.md",
    )
    with pytest.raises(FileNotFoundError):
        with_profile_instructions(missing, "hello")

    empty = work / "empty.md"
    empty.write_text("  \n", encoding="utf-8")
    blank = AgentProfile(
        id="coordinator", label="Coordinator", kind="grok",
        cwd=str(work), instructions_file=str(empty),
    )
    with pytest.raises(ValueError):
        with_profile_instructions(blank, "hello")


class _CaptureRunner:
    mock_mode = False

    def __init__(self):
        self.prompts: list[str] = []

    def available(self, profile):
        return True

    async def run_turn(self, profile, prompt, agent_session_id="", on_proc=None, **kwargs):
        self.prompts.append(prompt)
        ready = kwargs.get("on_reply_ready")
        if ready is not None:
            await ready("heard")
        return TurnResult(ok=True, reply="heard", agent_session_id=agent_session_id or "sid")


async def test_live_turn_prepends_instructions_and_stores_the_raw_bubble(service, tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    card = tmp_path / "coordinator.md"
    card.write_text("CARD-COORDINATOR\n", encoding="utf-8")
    service.config.agents.append(
        AgentProfile(
            id="coordinator",
            label="Coordinator",
            kind="grok",
            cwd=str(work),
            instructions_file=str(card),
            permission_mode="dontAsk",
        )
    )
    runner = _CaptureRunner()
    service.runner = runner
    conv = await service.start_conversation("coordinator", "web")
    result = await service.send(conv.id, "owner says hello")
    assert result.ok
    assert len(runner.prompts) == 1
    prompt = runner.prompts[0]
    assert "=== BEGIN PROFILE INSTRUCTIONS ===" in prompt
    assert "CARD-COORDINATOR" in prompt
    assert "owner says hello" in prompt
    assert prompt.index("CARD-COORDINATOR") < prompt.index("owner says hello")
    messages = await service.store.list_messages(conv.id)
    users = [m.content for m in messages if m.role == "user"]
    assert users == ["owner says hello"]
    assert "CARD-COORDINATOR" not in users[0]


async def test_mock_mode_does_not_prepend_instructions(service, tmp_path):
    card = tmp_path / "coordinator.md"
    card.write_text("CARD-COORDINATOR\n", encoding="utf-8")
    profile = service.config.agent("grok")
    assert profile is not None
    profile.instructions_file = str(card)
    conv = await service.start_conversation("grok", "web")
    result = await service.send(conv.id, "hello")
    assert result.ok
    messages = await service.store.list_messages(conv.id)
    assert [(m.role, m.content) for m in messages] == [
        ("user", "hello"),
        ("agent", "[mock:grok] hello"),
    ]
    assert all("CARD-COORDINATOR" not in m.content for m in messages)


async def test_missing_instructions_fail_before_the_runner(service, tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    service.config.agents.append(
        AgentProfile(
            id="coordinator",
            label="Coordinator",
            kind="grok",
            cwd=str(work),
            instructions_file=str(tmp_path / "missing.md"),
        )
    )
    runner = _CaptureRunner()
    service.runner = runner
    conv = await service.start_conversation("coordinator", "web")
    result = await service.send(conv.id, "owner says hello")
    assert not result.ok
    assert runner.prompts == []
    messages = await service.store.list_messages(conv.id)
    users = [m.content for m in messages if m.role == "user"]
    assert users == ["owner says hello"]
