"""Hermetic assertions over Phase-0 live protocol fixtures.

No CLI spawn. Captured shapes live under tests/fixtures/p0_runtime/.
"""

from __future__ import annotations

import json
from pathlib import Path

FIXTURES = Path(__file__).parent / "fixtures" / "p0_runtime"


def _load(name: str) -> list:
    data = json.loads((FIXTURES / name).read_text(encoding="utf-8"))
    assert isinstance(data, list) and data
    return data


def test_grok_acp_uses_tool_call_not_agent_tool_call():
    events = _load("grok_acp_events.json")
    updates = []
    methods = set()
    for ev in events:
        methods.add(ev.get("method"))
        upd = (ev.get("params") or {}).get("update") or {}
        if "sessionUpdate" in upd:
            updates.append(upd["sessionUpdate"])
    assert "tool_call" in updates
    assert "tool_call_update" in updates
    assert "agent_tool_call" not in updates
    assert "session/request_permission" in methods
    perm = next(ev for ev in events if ev.get("method") == "session/request_permission")
    options = {opt["kind"] for opt in perm["params"]["options"]}
    assert "allow_once" in options
    assert "reject_once" in options


def test_goose_acp_session_update_names():
    events = _load("goose_acp_events.json")
    updates = []
    for ev in events:
        upd = (ev.get("params") or {}).get("update") or {}
        if "sessionUpdate" in upd:
            updates.append(upd["sessionUpdate"])
    assert "agent_message_chunk" in updates
    assert "usage_update" in updates
    assert "agent_tool_call" not in updates
    init = next(ev for ev in events if ev.get("id") == 1 and "result" in ev)
    assert init["result"]["agentInfo"]["name"] == "goose"
    modes = init.get("result", {})
    # session/new result carries modes
    session = next(ev for ev in events if isinstance(ev.get("result"), dict) and "modes" in ev["result"])
    assert session["result"]["modes"]["currentModeId"] == "auto"


def test_claude_stream_json_tool_and_permission_denied():
    events = _load("claude_stream_json_events.json")
    types = {ev.get("type") for ev in events}
    subtypes = {ev.get("subtype") for ev in events}
    assert "assistant" in types
    assert "user" in types
    assert "permission_denied" in subtypes
    tool_names = []
    for ev in events:
        for block in ev.get("content") or []:
            if isinstance(block, dict) and block.get("type") == "tool_use":
                tool_names.append(block.get("name"))
    assert "Bash" in tool_names or "Read" in tool_names
    denied = next(ev for ev in events if ev.get("subtype") == "permission_denied")
    assert denied.get("type") == "system"
    assert "tool_name" in denied


def test_qoder_stream_json_tool_use():
    events = _load("qoder_stream_json_events.json")
    init = next(ev for ev in events if ev.get("subtype") == "init")
    assert init.get("permissionMode") == "bypassPermissions"
    tool_names = []
    for ev in events:
        for block in ev.get("content") or []:
            if isinstance(block, dict) and block.get("type") == "tool_use":
                tool_names.append(block.get("name"))
    assert "Bash" in tool_names
    assert "Read" in tool_names
    result = next(ev for ev in events if ev.get("type") == "result")
    assert result.get("subtype") == "success"


def test_codex_exec_jsonl_tool_lifecycle_is_line_streamed():
    events = _load("codex_exec_events.json")
    types = [ev.get("type") for ev in events]
    assert types[0] == "thread.started"
    assert "turn.started" in types
    assert "item.started" in types
    assert "item.completed" in types
    assert "turn.completed" in types
    started = next(ev for ev in events if ev.get("type") == "item.started")
    assert started["item"]["type"] == "command_execution"
    assert started["item"]["status"] == "in_progress"
    # Live line streaming: first event arrives seconds before completion.
    first_t = events[0]["_elapsed_s"]
    last_t = events[-1]["_elapsed_s"]
    assert last_t > first_t
    assert first_t < 5.0


def test_agy_stream_json_has_mid_turn_tool_steps():
    events = _load("agy_stream_json_events.json")
    names = [ev.get("event") for ev in events]
    assert "init" in names
    assert "step_update" in names
    assert "result" in names
    tools = []
    for ev in events:
        step = ev.get("step_update") or {}
        if step.get("step_type") == "tool":
            tools.append((step.get("state"), step.get("tool_name")))
    assert any(state == "ACTIVE" for state, _ in tools)
    assert any(state == "DONE" for state, _ in tools)
    assert {name for _, name in tools} >= {"run_command", "list_dir", "view_file"}
