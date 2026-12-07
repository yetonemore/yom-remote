"""Config loading — env overrides, YAML agents, chat-id parsing."""

from __future__ import annotations

from pathlib import Path

import pytest

from agent_bridge.config import (
    BridgeConfig,
    _parse_chat_ids,
    load_config,
)


def test_defaults(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)  # no config.yaml / .env in cwd
    for var in ("BRIDGE_PROVIDER_MODE", "BRIDGE_AUTH_TOKEN", "BRIDGE_PORT",
                "BRIDGE_TG_BOT_TOKEN", "BRIDGE_TG_ALLOWED_CHAT_IDS",
                "BRIDGE_DATA_DIR", "BRIDGE_HOST", "BRIDGE_PUBLIC_URL"):
        monkeypatch.delenv(var, raising=False)
    cfg = load_config()
    assert cfg.provider_mode == "mock"
    assert cfg.auth_token == "change-me"
    assert cfg.port == 8765
    assert cfg.tg_allowed_chat_ids == []
    # falls back to default grok+claude profiles
    ids = [a.id for a in cfg.agents]
    assert ids == ["grok", "claude"]
    assert cfg.agent("grok").timeout == 0
    assert cfg.agent("claude").timeout == 0


@pytest.mark.parametrize("kind", ["grok", "claude", "qoder", "agy", "codex", "hermes", "goose"])
@pytest.mark.parametrize("mode", [None, ""])
def test_public_profiles_do_not_implicitly_bypass_permissions(kind, mode, tmp_path, monkeypatch):
    from agent_bridge.config import _parse_agents
    from agent_bridge.runner import build_turn_args
    from agent_bridge.acp_warm import build_acp_args, _grok_permission_restricted
    from agent_bridge.procs import profile_process_env

    row = {"id": kind, "kind": kind}
    if mode is not None:
        row["permission_mode"] = mode
    profile = _parse_agents([row])[0]
    argv, _ = build_turn_args(profile, "hello", "")
    assert not any(flag in argv for flag in (
        "--dangerously-skip-permissions", "--dangerously-bypass-approvals-and-sandbox",
        "--yolo", "--accept-hooks",
    ))
    if kind in {"grok", "goose", "hermes"}:
        assert "--always-approve" not in build_acp_args(profile)
        assert _grok_permission_restricted(profile)
    if kind == "hermes":
        assert "--accept-hooks" not in build_acp_args(profile)
        inherited = {"HERMES_YOLO_MODE": "1", "HERMES_ACCEPT_HOOKS": "1"}
        assert "HERMES_YOLO_MODE" not in profile_process_env(profile, inherited)
    if kind == "goose":
        assert profile_process_env(profile, {"GOOSE_MODE": "auto"})["GOOSE_MODE"] == "approve"
    if kind == "codex":
        assert argv[argv.index("--sandbox") + 1] == "read-only"
        assert argv[argv.index("--ask-for-approval") + 1] == "never"
        from agent_bridge.codex_warm import _approval_mode_for, _sandbox_for
        from openai_codex import ApprovalMode, Sandbox
        assert _approval_mode_for(profile) == ApprovalMode.deny_all
        assert _sandbox_for(profile) == Sandbox.read_only


def test_fallback_profiles_restrict_warm_permissions(tmp_path, monkeypatch):
    from agent_bridge.acp_warm import build_acp_args
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("BRIDGE_CONFIG_FILE", raising=False)
    cfg = load_config()
    assert "--always-approve" not in build_acp_args(cfg.agent("grok"))
    assert cfg.agent("claude").permission_mode == "default"


@pytest.mark.parametrize("mode,host", [("live", "127.0.0.1"), ("mock", "0.0.0.0")])
def test_ui_mock_helper_refuses_unsafe_launch(mode, host, tmp_path, monkeypatch):
    import runpy
    import sys
    from agent_bridge import cli, runner
    from agent_bridge.web import app

    helper = Path(__file__).resolve().parents[1] / "scripts/ui-check/slow_mock_app.py"
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("BRIDGE_PROVIDER_MODE", mode)
    monkeypatch.setenv("BRIDGE_HOST", host)
    monkeypatch.delenv("BRIDGE_CONFIG_FILE", raising=False)
    monkeypatch.setattr(sys, "argv", [str(helper), "serve"])
    monkeypatch.setattr(cli, "main", lambda argv: 0)
    monkeypatch.setattr(app, "create_app", app.create_app)
    monkeypatch.setattr(runner.AgentRunner, "run_turn", runner.AgentRunner.run_turn)
    with pytest.raises(SystemExit) as exit_info:
        runpy.run_path(str(helper))
    assert exit_info.value.code == 2


def test_env_overrides(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("BRIDGE_PROVIDER_MODE", "LIVE")
    monkeypatch.setenv("BRIDGE_AUTH_TOKEN", "s3cret")
    monkeypatch.setenv("BRIDGE_PORT", "9000")
    monkeypatch.setenv("BRIDGE_TG_BOT_TOKEN", "42:token")
    monkeypatch.setenv("BRIDGE_TG_ALLOWED_CHAT_IDS", "111, 222; 333, junk")
    cfg = load_config()
    assert cfg.provider_mode == "live"
    assert cfg.auth_token == "s3cret"
    assert cfg.port == 9000
    assert cfg.tg_bot_token == "42:token"
    assert cfg.tg_allowed_chat_ids == [111, 222, 333]


def test_yaml_agents(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("BRIDGE_DATA_DIR", raising=False)
    (tmp_path / "config.yaml").write_text(
        """
agents:
  - id: grok
    label: Grok Build
    kind: grok
    permission_mode: dontAsk
    timeout: 300
  - id: echo
    label: Echo
    kind: generic
    command: ["cmd", "/c", "echo", "{prompt}"]
    enabled: false
paths:
  data_dir: my-data
""",
        encoding="utf-8",
    )
    cfg = load_config()
    assert [a.id for a in cfg.agents] == ["grok", "echo"]
    grok = cfg.agent("grok")
    assert grok.timeout == 300
    assert grok.permission_mode == "dontAsk"
    echo = cfg.agent("echo")
    assert echo.command == ["cmd", "/c", "echo", "{prompt}"]
    assert not echo.enabled
    assert [a.id for a in cfg.enabled_agents()] == ["grok"]
    # BL-061: data_dir resolved absolute against the config file's directory.
    assert Path(cfg.data_dir).is_absolute()
    assert cfg.data_dir == str((tmp_path / "my-data").resolve())
    assert cfg.db_path == str((tmp_path / "my-data" / "bridge.db").resolve())


def test_plan_grok_rejects_always_approve_at_load(tmp_path, monkeypatch):
    """A plan profile cannot be loaded if its argv carries --always-approve."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("BRIDGE_DATA_DIR", raising=False)
    monkeypatch.delenv("BRIDGE_CONFIG_FILE", raising=False)
    (tmp_path / "config.yaml").write_text(
        """
agents:
  - id: grk-plan
    kind: grok
    permission_mode: plan
    warm: true
    extra_args: ["--always-approve"]
""",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="cannot be launched with --always-approve"):
        load_config()


def test_default_grok_rejects_always_approve_at_load(tmp_path, monkeypatch):
    """default prompts. It must not also claim --always-approve."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("BRIDGE_DATA_DIR", raising=False)
    monkeypatch.delenv("BRIDGE_CONFIG_FILE", raising=False)
    (tmp_path / "config.yaml").write_text(
        """
agents:
  - id: grk-default
    kind: grok
    permission_mode: default
    warm: true
    extra_args: ["--always-approve"]
""",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="permission_mode 'default'"):
        load_config()


def test_default_grok_rejects_always_approve_in_command(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("BRIDGE_DATA_DIR", raising=False)
    monkeypatch.delenv("BRIDGE_CONFIG_FILE", raising=False)
    (tmp_path / "config.yaml").write_text(
        """
agents:
  - id: grk-default
    kind: grok
    permission_mode: default
    command: ["grok", "--always-approve", "agent"]
""",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="cannot be launched with --always-approve"):
        load_config()


def test_default_grok_without_always_approve_loads(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("BRIDGE_DATA_DIR", raising=False)
    monkeypatch.delenv("BRIDGE_CONFIG_FILE", raising=False)
    (tmp_path / "config.yaml").write_text(
        """
agents:
  - id: grk-default
    kind: grok
    permission_mode: default
    warm: true
""",
        encoding="utf-8",
    )
    cfg = load_config()
    assert cfg.agent("grk-default").permission_mode == "default"
    assert cfg.agent("grk-default").warm is True


def test_dontask_grok_with_always_approve_still_loads(tmp_path, monkeypatch):
    """Unattended modes keep --always-approve. Load must not refuse them."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("BRIDGE_DATA_DIR", raising=False)
    monkeypatch.delenv("BRIDGE_CONFIG_FILE", raising=False)
    (tmp_path / "config.yaml").write_text(
        """
agents:
  - id: grk-open
    kind: grok
    permission_mode: dontAsk
    extra_args: ["--always-approve"]
""",
        encoding="utf-8",
    )
    cfg = load_config()
    assert cfg.agent("grk-open").permission_mode == "dontAsk"
    assert "--always-approve" in cfg.agent("grk-open").extra_args


def test_plan_grok_without_always_approve_loads(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("BRIDGE_DATA_DIR", raising=False)
    monkeypatch.delenv("BRIDGE_CONFIG_FILE", raising=False)
    (tmp_path / "config.yaml").write_text(
        """
agents:
  - id: grk-plan
    kind: grok
    permission_mode: plan
    warm: true
""",
        encoding="utf-8",
    )
    cfg = load_config()
    assert cfg.agent("grk-plan").permission_mode == "plan"
    assert cfg.agent("grk-plan").warm is True


def test_missing_agent_timeout_defaults_to_no_wall(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("BRIDGE_DATA_DIR", raising=False)
    (tmp_path / "config.yaml").write_text(
        """
agents:
  - id: grok
    kind: grok
""",
        encoding="utf-8",
    )
    cfg = load_config()
    assert cfg.agent("grok").timeout == 0


def test_config_file_env_var(tmp_path, monkeypatch):
    """BRIDGE_CONFIG_FILE lets reload workers find the CLI-chosen config (C1)."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("BRIDGE_DATA_DIR", raising=False)
    custom = tmp_path / "elsewhere" / "custom.yaml"
    custom.parent.mkdir()
    custom.write_text(
        """
agents:
  - id: solo
    label: Solo
    kind: mock
""",
        encoding="utf-8",
    )
    monkeypatch.setenv("BRIDGE_CONFIG_FILE", str(custom))
    cfg = load_config()
    assert [a.id for a in cfg.agents] == ["solo"]
    # explicit path still wins over the env var
    (tmp_path / "direct.yaml").write_text(
        "agents:\n  - id: direct\n    kind: mock\n", encoding="utf-8"
    )
    cfg2 = load_config(config_path=str(tmp_path / "direct.yaml"))
    assert [a.id for a in cfg2.agents] == ["direct"]


def test_loop_lag_dump_defaults_on_and_yaml_can_disable_it(tmp_path, monkeypatch):
    from agent_bridge.config import BridgeConfig

    fresh = BridgeConfig()
    assert fresh.loop_lag_dump is True
    assert fresh.loop_lag_threshold_s == 3.0

    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("BRIDGE_LOOP_LAG_DUMP", raising=False)
    monkeypatch.delenv("BRIDGE_LOOP_LAG_THRESHOLD_S", raising=False)
    monkeypatch.delenv("BRIDGE_CONFIG_FILE", raising=False)
    (tmp_path / "config.yaml").write_text(
        "loop_lag_dump: false\nloop_lag_threshold_s: 7.5\nagents: []\n",
        encoding="utf-8",
    )
    cfg = load_config(config_path=str(tmp_path / "config.yaml"))
    assert cfg.loop_lag_dump is False
    assert cfg.loop_lag_threshold_s == 7.5


def test_dotenv_loader(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("BRIDGE_AUTH_TOKEN", raising=False)
    (tmp_path / ".env").write_text(
        "# comment\nBRIDGE_AUTH_TOKEN='from-dotenv'\n\nBADLINE\n",
        encoding="utf-8",
    )
    cfg = load_config()
    assert cfg.auth_token == "from-dotenv"


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("", []),
        ("123", [123]),
        ("1,2;3", [1, 2, 3]),
        (" 1 , x , -5 ", [1, -5]),
    ],
)
def test_parse_chat_ids(raw, expected):
    assert _parse_chat_ids(raw) == expected


def test_agent_lookup():
    cfg = BridgeConfig()
    assert cfg.agent("nope") is None
