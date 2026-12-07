"""CLI — version, agents, doctor in mock mode (no server started)."""

from __future__ import annotations

from agent_bridge import __version__
from agent_bridge.cli import main


def test_version(capsys):
    assert main(["version"]) == 0
    assert __version__ in capsys.readouterr().out


def test_agents_lists_profiles(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("BRIDGE_PROVIDER_MODE", raising=False)
    assert main(["agents"]) == 0
    out = capsys.readouterr().out
    assert "grok" in out and "claude" in out
    assert "mock" in out


def test_doctor_flags_default_token(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    for var in ("BRIDGE_AUTH_TOKEN", "BRIDGE_TG_BOT_TOKEN",
                "BRIDGE_TG_ALLOWED_CHAT_IDS", "BRIDGE_PROVIDER_MODE"):
        monkeypatch.delenv(var, raising=False)
    assert main(["doctor"]) == 1  # default token → issue
    out = capsys.readouterr().out
    assert "change-me" in out
    assert "ISSUES FOUND" in out


def test_doctor_ok_with_token(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("BRIDGE_AUTH_TOKEN", "real-token")
    monkeypatch.delenv("BRIDGE_TG_BOT_TOKEN", raising=False)
    monkeypatch.delenv("BRIDGE_PROVIDER_MODE", raising=False)
    assert main(["doctor"]) == 0
    assert "OK" in capsys.readouterr().out


def test_doctor_live_flags_empty_cwd(tmp_path, monkeypatch, capsys):
    """S3/C5: live mode with empty agent cwd must fail doctor."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("BRIDGE_AUTH_TOKEN", "real-token")
    monkeypatch.setenv("BRIDGE_PROVIDER_MODE", "live")
    monkeypatch.delenv("BRIDGE_TG_BOT_TOKEN", raising=False)
    assert main(["doctor"]) == 1
    out = capsys.readouterr().out
    assert "cwd is empty" in out
    assert "ISSUES FOUND" in out


def test_doctor_live_flags_missing_cwd_dir(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("BRIDGE_AUTH_TOKEN", "real-token")
    monkeypatch.setenv("BRIDGE_PROVIDER_MODE", "live")
    monkeypatch.delenv("BRIDGE_TG_BOT_TOKEN", raising=False)
    (tmp_path / "config.yaml").write_text(
        "agents:\n"
        "  - id: grok\n"
        "    kind: grok\n"
        "    cwd: Z:/does/not/exist\n",
        encoding="utf-8",
    )
    assert main(["doctor"]) == 1
    assert "cwd does not exist" in capsys.readouterr().out


def test_doctor_live_flags_qoder_dont_ask(tmp_path, monkeypatch, capsys):
    """Unattended qoder + dont_ask is deny-class — doctor must hard-fail."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("BRIDGE_AUTH_TOKEN", "real-token")
    monkeypatch.setenv("BRIDGE_PROVIDER_MODE", "live")
    monkeypatch.delenv("BRIDGE_TG_BOT_TOKEN", raising=False)
    (tmp_path / "config.yaml").write_text(
        "agents:\n"
        "  - id: qoder\n"
        "    kind: qoder\n"
        f"    cwd: {tmp_path.as_posix()}\n"
        "    permission_mode: dont_ask\n",
        encoding="utf-8",
    )
    assert main(["doctor"]) == 1
    out = capsys.readouterr().out
    assert "may deny tools or require approval" in out
    assert "SECURITY.md" in out
    assert "This is intentional for safe defaults" in out


def test_doctor_live_allows_codex_dontask(tmp_path, monkeypatch, capsys):
    """Codex dontAsk maps to sandbox bypass — must not be treated as deny."""
    from agent_bridge.cli import phone_deny_class_warning

    assert phone_deny_class_warning("codex", "dontAsk", "codex") is None
    assert phone_deny_class_warning("qoder", "dont_ask", "qoder") is not None
    assert phone_deny_class_warning("claude", "dontAsk", "claude") is not None
    assert phone_deny_class_warning("grok", "bypassPermissions", "grok") is None


def test_serve_refuses_default_token_on_public_bind(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("BRIDGE_AUTH_TOKEN", raising=False)
    spy_called = []
    import uvicorn

    monkeypatch.setattr(uvicorn, "run", lambda *args, **kwargs: spy_called.append((args, kwargs)))
    ret = main(["serve", "--host", "0.0.0.0"])
    assert ret == 2
    assert len(spy_called) == 0
def test_doctor_flags_missing_action_command(tmp_path, monkeypatch, capsys):
    """Missing action executable must fail doctor (Server request-restart.sh class)."""
    from agent_bridge.cli import main

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("BRIDGE_AUTH_TOKEN", "real-token")
    monkeypatch.delenv("BRIDGE_PROVIDER_MODE", raising=False)
    monkeypatch.delenv("BRIDGE_TG_BOT_TOKEN", raising=False)
    missing = (tmp_path / "no-such-request-restart.sh").as_posix()
    (tmp_path / "config.yaml").write_text(
        "actions:\n"
        "  - id: bridge-restart\n"
        "    label: Restart Bridge\n"
        f"    command: [{missing!r}]\n",
        encoding="utf-8",
    )
    assert main(["doctor"]) == 1
    out = capsys.readouterr().out
    assert "command not found" in out
    assert missing in out
    assert "ISSUES FOUND" in out


def test_doctor_flags_missing_restart_script_arg(tmp_path, monkeypatch, capsys):
    """Restart-like argv must not hide a missing absolute script behind a real python."""
    import sys
    from agent_bridge.cli import main

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("BRIDGE_AUTH_TOKEN", "real-token")
    monkeypatch.delenv("BRIDGE_PROVIDER_MODE", raising=False)
    monkeypatch.delenv("BRIDGE_TG_BOT_TOKEN", raising=False)
    missing = (tmp_path / "missing-restart.sh").resolve()
    exe = sys.executable
    (tmp_path / "config.yaml").write_text(
        "actions:\n"
        "  - id: bridge-restart\n"
        "    label: Restart Bridge\n"
        f"    command: [{exe!r}, {str(missing)!r}]\n",
        encoding="utf-8",
    )
    assert main(["doctor"]) == 1
    out = capsys.readouterr().out
    assert "restart path missing" in out
    assert "ISSUES FOUND" in out


def test_doctor_ok_when_restartctl_python_exists(tmp_path, monkeypatch, capsys):
    import sys
    from agent_bridge.cli import main

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("BRIDGE_AUTH_TOKEN", "real-token")
    monkeypatch.delenv("BRIDGE_PROVIDER_MODE", raising=False)
    monkeypatch.delenv("BRIDGE_TG_BOT_TOKEN", raising=False)
    logs = tmp_path / "logs"
    logs.mkdir()
    exe = sys.executable
    (tmp_path / "config.yaml").write_text(
        "actions:\n"
        "  - id: bridge-restart\n"
        "    label: Restart Bridge\n"
        f"    command: [{exe!r}, '-m', 'agent_bridge.restartctl', 'request', "
        f"'--logs-dir', {str(logs)!r}]\n",
        encoding="utf-8",
    )
    assert main(["doctor"]) == 0
    out = capsys.readouterr().out
    assert "OK" in out
    assert "command not found" not in out


def test_pair_prints_one_time_code_without_writing_plaintext(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("BRIDGE_AUTH_TOKEN", "real-token")
    monkeypatch.setenv("BRIDGE_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.delenv("BRIDGE_PROVIDER_MODE", raising=False)
    monkeypatch.delenv("BRIDGE_TG_BOT_TOKEN", raising=False)

    assert main(["pair"]) == 0
    out = capsys.readouterr().out
    pin_lines = [line.strip() for line in out.splitlines() if line.strip().isdigit()]
    assert pin_lines and len(pin_lines[0]) == 8
    pin = pin_lines[0]
    pairing_file = tmp_path / "data" / ".pairing"
    assert pairing_file.exists()
    assert pin not in pairing_file.read_text(encoding="utf-8")
    assert "pairing code" in out.lower()


def test_pair_revoke_drops_device_tokens(tmp_path, monkeypatch, capsys):
    from agent_bridge.pairing import PairingStore

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("BRIDGE_AUTH_TOKEN", "real-token")
    monkeypatch.setenv("BRIDGE_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.delenv("BRIDGE_PROVIDER_MODE", raising=False)
    monkeypatch.delenv("BRIDGE_TG_BOT_TOKEN", raising=False)

    store = PairingStore(str(tmp_path / "data"))
    store.issue_device_token("Pixel")
    assert main(["pair", "--revoke"]) == 0
    assert store.device_count() == 0
    assert "revoked" in capsys.readouterr().out.lower()
