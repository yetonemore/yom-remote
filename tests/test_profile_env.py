"""A profile may pass an allowlisted non-secret env into its own process only."""
from __future__ import annotations

import os
from pathlib import Path

import pytest

from agent_bridge.config import load_config
from agent_bridge.models import AgentProfile
from agent_bridge.procs import profile_process_env

SPAWN_SITES = (
    "src/agent_bridge/runner.py",
    "src/agent_bridge/warm.py",
    "src/agent_bridge/acp_warm.py",
)


def _write(tmp_path: Path, body: str) -> None:
    (tmp_path / "config.yaml").write_text(body, encoding="utf-8")


def test_profile_env_loads_an_allowlisted_sender(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("BRIDGE_DATA_DIR", raising=False)
    _write(
        tmp_path,
        """
agents:
  - id: planner
    label: Planner
    kind: grok
    env:
      YOMBOT_SEAT_SENDER: planner
  - id: coordinator
    label: Coordinator
    kind: grok
    env:
      YOMBOT_SEAT_SENDER: coordinator
""",
    )
    cfg = load_config()
    assert cfg.agent("planner").env == {"YOMBOT_SEAT_SENDER": "planner"}
    assert cfg.agent("coordinator").env == {"YOMBOT_SEAT_SENDER": "coordinator"}


def test_profile_env_refuses_a_name_that_is_not_allowlisted(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _write(
        tmp_path,
        """
agents:
  - id: planner
    label: Planner
    kind: grok
    env:
      EDITOR: vim
""",
    )
    with pytest.raises(ValueError, match="not allowlisted") as raised:
        load_config()
    assert "vim" not in str(raised.value)


def test_profile_env_refuses_a_secret_name_without_echoing_a_value(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _write(
        tmp_path,
        """
agents:
  - id: planner
    label: Planner
    kind: grok
    env:
      YOMBOT_GATEWAY_TOKEN: super-secret-value
""",
    )
    with pytest.raises(ValueError, match="looks like a secret") as raised:
        load_config()
    assert "super-secret-value" not in str(raised.value)


def test_profile_env_refuses_a_token_shaped_value_without_echoing_it(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    secret = "sk-" + ("a" * 20)
    _write(
        tmp_path,
        f"""
agents:
  - id: planner
    label: Planner
    kind: grok
    env:
      YOMBOT_SEAT_SENDER: "{secret}"
""",
    )
    with pytest.raises(ValueError, match="looks like a secret") as raised:
        load_config()
    assert secret not in str(raised.value)


def test_profile_env_refuses_a_long_hex_value(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    secret = "a" * 32
    _write(
        tmp_path,
        f"""
agents:
  - id: planner
    label: Planner
    kind: grok
    env:
      YOMBOT_SEAT_SENDER: {secret}
""",
    )
    with pytest.raises(ValueError, match="looks like a secret") as raised:
        load_config()
    assert secret not in str(raised.value)


def test_profile_process_env_stays_on_that_profile(monkeypatch):
    monkeypatch.setenv("YOMBOT_SEAT_SENDER", "from-the-bridge")
    planner = AgentProfile(
        id="planner", label="Planner", kind="grok", env={"YOMBOT_SEAT_SENDER": "planner"},
    )
    coordinator = AgentProfile(
        id="coordinator", label="Coordinator", kind="grok", env={"YOMBOT_SEAT_SENDER": "coordinator"},
    )
    plain = AgentProfile(id="grok", label="Grok", kind="grok")
    planner_env = profile_process_env(planner)
    coordinator_env = profile_process_env(coordinator)
    plain_env = profile_process_env(plain)
    assert planner_env["YOMBOT_SEAT_SENDER"] == "planner"
    assert coordinator_env["YOMBOT_SEAT_SENDER"] == "coordinator"
    assert plain_env["YOMBOT_SEAT_SENDER"] == "from-the-bridge"
    assert planner_env["AGENT_BRIDGE_CHILD"] == "1"
    assert "YOMBOT_SEAT_SENDER" not in planner_env or planner_env["YOMBOT_SEAT_SENDER"] != "coordinator"
    monkeypatch.delenv("YOMBOT_SEAT_SENDER")
    # The bridge process is not updated by building a child environment.
    assert "YOMBOT_SEAT_SENDER" not in __import__("os").environ


def test_profile_process_env_does_not_change_the_bridge_process(monkeypatch):
    monkeypatch.delenv("YOMBOT_SEAT_SENDER", raising=False)
    profile = AgentProfile(
        id="planner", label="Planner", kind="grok", env={"YOMBOT_SEAT_SENDER": "planner"},
    )
    env = profile_process_env(profile)
    env["YOMBOT_SEAT_SENDER"] = "changed"
    assert __import__("os").environ.get("YOMBOT_SEAT_SENDER") is None
    again = profile_process_env(profile)
    assert again["YOMBOT_SEAT_SENDER"] == "planner"


def test_spawn_sites_pass_profile_env():
    root = Path(__file__).resolve().parents[1]
    for rel in SPAWN_SITES:
        text = (root / rel).read_text(encoding="utf-8")
        assert "profile_process_env(" in text
        assert "conversation_id=" in text
        assert "child_env(" not in text


def test_conversation_id_is_per_spawn_and_not_inherited(monkeypatch):
    """Mutation target: keeping a stale conversation id, or passing a bad one, fails this."""
    monkeypatch.setenv("AGENT_BRIDGE_CONVERSATION_ID", "stale-chat")
    monkeypatch.setenv("AGENT_BRIDGE_PROFILE_ID", "stale-profile")
    profile = AgentProfile(id="grk-g46", label="Grok", kind="grok")
    bare = profile_process_env(profile)
    assert bare.get("AGENT_BRIDGE_CONVERSATION_ID") is None
    assert bare["AGENT_BRIDGE_PROFILE_ID"] == "grk-g46"
    held = profile_process_env(profile, conversation_id="28ed867aa7dd")
    assert held["AGENT_BRIDGE_CONVERSATION_ID"] == "28ed867aa7dd"
    assert held["AGENT_BRIDGE_PROFILE_ID"] == "grk-g46"
    assert os.environ["AGENT_BRIDGE_CONVERSATION_ID"] == "stale-chat"
    assert os.environ["AGENT_BRIDGE_PROFILE_ID"] == "stale-profile"
    rejected = profile_process_env(profile, conversation_id="bad id")
    assert rejected.get("AGENT_BRIDGE_CONVERSATION_ID") is None


def test_profile_config_cannot_set_the_conversation_id(tmp_path, monkeypatch):
    """Mutation target: allowlisting the conversation id as profile config fails this."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("BRIDGE_DATA_DIR", raising=False)
    monkeypatch.delenv("BRIDGE_CONFIG_FILE", raising=False)
    _write(
        tmp_path,
        """
agents:
  - id: grk-g46
    label: Grok
    kind: grok
    env:
      AGENT_BRIDGE_CONVERSATION_ID: 28ed867aa7dd
""",
    )
    with pytest.raises(ValueError, match="not allowlisted") as raised:
        load_config()
    assert "28ed867aa7dd" not in str(raised.value)
