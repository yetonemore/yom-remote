"""BL-050: predefined actions framework — hermetic, no real subprocesses."""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

import pytest

from agent_bridge.actions import ActionRunner, ActionResult
from agent_bridge.config import BridgeConfig, _parse_actions
from agent_bridge.models import ActionDef
from agent_bridge.store import ConversationStore


# -- config parsing -----------------------------------------------------------


def test_parse_actions_valid():
    raw = [
        {"id": "restart", "label": "Restart service",
         "command": ["systemctl", "restart", "agent-bridge"],
         "description": "Restart the bridge", "category": "ops"},
        {"id": "echo", "label": "Echo", "command": ["echo", "hello"]},
    ]
    actions = _parse_actions(raw)
    assert len(actions) == 2
    assert actions[0].id == "restart"
    assert actions[0].command == ["systemctl", "restart", "agent-bridge"]
    assert actions[0].category == "ops"
    assert actions[1].confirm_text == ""


def test_parse_actions_skips_malformed():
    raw = [
        {"id": "", "command": ["echo"]},       # empty id
        {"id": "x", "command": []},             # empty command
        {"label": "no id"},                      # no id at all
        "not a dict",                            # wrong type
    ]
    assert _parse_actions(raw) == []


def test_parse_actions_defaults():
    raw = [{"id": "test", "label": "Test", "command": ["echo", "hi"]}]
    actions = _parse_actions(raw)
    assert actions[0].category == "general"
    assert actions[0].timeout == 30.0
    assert actions[0].description == ""


# -- ActionRunner -------------------------------------------------------------


@pytest.fixture
async def store(tmp_path):
    s = ConversationStore(str(tmp_path / "test.db"))
    await s.init()
    yield s
    await s.close()


@pytest.fixture
def runner(store):
    return ActionRunner(store)


@pytest.mark.asyncio
async def test_action_runs_echo(runner):
    """A simple echo command should succeed and capture output."""
    action = ActionDef(id="py", label="Py", command=[sys.executable, "-c", "print('hello world')"])
    result = await runner.run(action)
    assert result.ok is True
    assert result.exit_code == 0
    assert "hello world" in result.output
    assert result.duration_s >= 0


@pytest.mark.asyncio
async def test_action_command_not_found(runner):
    """A command not on PATH should fail gracefully."""
    action = ActionDef(id="nope", label="Nope",
                       command=["nonexistent_command_xyz"])
    result = await runner.run(action)
    assert result.ok is False
    lowered = result.output.lower()
    assert "not found" in lowered or "cannot find" in lowered or "failed to start" in lowered


@pytest.mark.skipif(os.name != "nt", reason="Windows .cmd wrapper compatibility")
@pytest.mark.asyncio
async def test_action_runs_cmd_wrapper(runner, tmp_path):
    """CDX F3: predefined actions must still run a fixed .cmd wrapper."""
    wrapper = tmp_path / "wrap.cmd"
    wrapper.write_text("@echo WRAPPER_OK\n", encoding="utf-8")
    action = ActionDef(id="wrap", label="Wrap", command=[str(wrapper)])
    result = await runner.run(action)
    assert result.ok is True, result.output
    assert "WRAPPER_OK" in result.output


@pytest.mark.parametrize("name", ["npm", "npx"])
@pytest.mark.asyncio
async def test_action_runs_bare_npm_style_wrapper(runner, tmp_path, monkeypatch, name):
    """CDX F3: predefined actions must still run bare npm/npx PATH wrappers."""
    shim_dir = tmp_path / "bin"
    shim_dir.mkdir()
    if os.name == "nt":
        shim = shim_dir / f"{name}.cmd"
        shim.write_text(f"@echo {name.upper()}_OK\n", encoding="utf-8")
        monkeypatch.setenv("PATHEXT", ".COM;.EXE;.BAT;.CMD;.VBS;.JS;.MSC")
    else:
        shim = shim_dir / name
        shim.write_text(f"#!/bin/sh\necho {name.upper()}_OK\n", encoding="utf-8")
        shim.chmod(0o755)
    monkeypatch.setenv("PATH", str(shim_dir) + os.pathsep + os.environ.get("PATH", ""))
    action = ActionDef(id=name, label=name, command=[name])
    result = await runner.run(action)
    assert result.ok is True, result.output
    assert f"{name.upper()}_OK" in result.output


@pytest.mark.asyncio
async def test_action_timeout(runner):
    """A command that exceeds the timeout should be killed."""
    action = ActionDef(
        id="slow", label="Slow",
        command=[sys.executable, "-c", "import time; time.sleep(10)"],
        timeout=0.5,
    )
    result = await runner.run(action)
    assert result.ok is False
    assert "timed out" in result.output.lower()


@pytest.mark.asyncio
async def test_action_audit_logged(runner, store):
    """Every invocation must be audit-logged regardless of outcome."""
    action = ActionDef(id="py", label="Py", command=[sys.executable, "-c", "print('logged')"])
    await runner.run(action)
    log = await store.list_audit_log()
    assert len(log) == 1
    assert log[0]["action_id"] == "py"
    assert log[0]["ok"] is True


@pytest.mark.asyncio
async def test_action_failed_audit_logged(runner, store):
    """A failed command (non-zero exit) is logged with ok=False."""
    action = ActionDef(
        id="fail", label="Fail",
        command=[sys.executable, "-c", "raise SystemExit(1)"],
    )
    result = await runner.run(action)
    assert result.ok is False
    assert result.exit_code == 1
    log = await store.list_audit_log()
    assert len(log) == 1
    assert log[0]["ok"] is False


# -- store audit log ----------------------------------------------------------


@pytest.mark.asyncio
async def test_audit_log_list_filter(store):
    await store.log_action("a1", True, 0, "ok", 0.1)
    await store.log_action("a2", False, 1, "err", 0.2)
    await store.log_action("a1", True, 0, "ok2", 0.1)

    all_rows = await store.list_audit_log()
    assert len(all_rows) == 3

    a1_rows = await store.list_audit_log(action_id="a1")
    assert len(a1_rows) == 2
    assert all(r["action_id"] == "a1" for r in a1_rows)


@pytest.mark.asyncio
async def test_audit_log_limit(store):
    for i in range(10):
        await store.log_action("x", True, 0, f"msg-{i}", 0.01)
    rows = await store.list_audit_log(limit=3)
    assert len(rows) == 3
