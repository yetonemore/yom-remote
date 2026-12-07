"""Runner — argv construction and mock/service turn behaviour."""

from __future__ import annotations

import json

import pytest

from agent_bridge.config import BridgeConfig
from agent_bridge.models import AgentProfile
from agent_bridge.runner import AgentRunner, build_turn_args


def _profile(**kw) -> AgentProfile:
    base = dict(id="grok", label="Grok Build", kind="grok")
    base.update(kw)
    return AgentProfile(**base)


def test_grok_first_turn_generates_session():
    args, sid = build_turn_args(_profile(), "hello world", "")
    assert args[:3] == ["grok", "-p", "hello world"]
    assert "--output-format" in args and "plain" in args
    assert "--session-id" in args
    assert "--resume" not in args
    assert sid  # fresh uuid


def test_grok_resume_uses_existing_session():
    args, sid = build_turn_args(_profile(), "again", "abc-123")
    assert sid == "abc-123"
    assert "--resume" in args
    assert "--session-id" not in args


def test_claude_args_with_model_and_permission():
    p = _profile(id="claude", kind="claude", model="sonnet",
                 permission_mode="dontAsk", extra_args=["--verbose"])
    args, sid = build_turn_args(p, "hi", "")
    assert args[0] == "claude"
    # Track B A6: headless stream-json (LIVE-VERIFIED on Server 2026-08-18).
    assert ["--output-format", "stream-json"] == args[3:5]
    assert "--model" in args and "sonnet" in args
    assert "--permission-mode" in args and "dontAsk" in args
    assert args[-1] == "--verbose"
    # --verbose is required by claude for stream-json but never duplicated.
    assert args.count("--verbose") == 1


def test_qoder_first_turn_and_resume():
    p = _profile(id="qoder", kind="qoder", permission_mode="dont_ask")
    args, sid = build_turn_args(p, "hi", "")
    assert args[:3] == ["qodercli", "-p", "hi"]
    # Track B A6: headless stream-json (LIVE-VERIFIED on Server 2026-08-18).
    assert ["--output-format", "stream-json"] == args[3:5]
    assert "--session-id" in args and "--resume" not in args
    assert "dont_ask" in args
    assert sid

    args2, sid2 = build_turn_args(p, "again", sid)
    assert sid2 == sid
    assert "--resume" in args2 and "--session-id" not in args2


def test_qoder_executable_mapping(config):
    from agent_bridge.models import AgentProfile
    runner = AgentRunner(config)
    p = AgentProfile(id="q", label="Q", kind="qoder")
    assert runner.executable_for(p) == "qodercli"


def test_prompt_is_single_argv_element_no_shell():
    evil = 'hello"; rm -rf / #'
    args, _ = build_turn_args(_profile(), evil, "")
    assert args[2] == evil  # untouched, single element


def test_generic_placeholder_substitution():
    p = _profile(kind="generic", command=["mytool", "--ask", "{prompt}"])
    args, sid = build_turn_args(p, "question?", "keep-sid")
    assert args == ["mytool", "--ask", "question?"]
    assert sid == "keep-sid"


def test_unknown_kind_raises():
    with pytest.raises(ValueError):
        build_turn_args(_profile(kind="wat"), "x", "")


def test_codex_first_turn_exec_json():
    p = _profile(id="codex", kind="codex", permission_mode="dontAsk", model="o3")
    args, sid = build_turn_args(p, "hello", "")
    assert args[0:2] == ["codex", "exec"]
    assert "--json" in args
    assert "--skip-git-repo-check" in args
    assert "-m" in args and "o3" in args
    assert "--dangerously-bypass-approvals-and-sandbox" in args
    assert args[-1] == "-"
    assert "hello" not in args
    assert "resume" not in args
    assert sid == ""


def test_codex_resume_uses_session_id():
    p = _profile(id="codex", kind="codex", permission_mode="")
    args, sid = build_turn_args(p, "again", "thread-abc")
    assert args[:8] == [
        "codex", "--ask-for-approval", "never", "--sandbox", "read-only",
        "exec", "resume", "thread-abc",
    ]
    assert "--dangerously-bypass-approvals-and-sandbox" not in args
    assert args[-1] == "-"
    assert "again" not in args
    assert sid == "thread-abc"


def test_codex_prompt_not_on_argv():
    evil = 'hello"; rm -rf / #'
    args, _ = build_turn_args(_profile(kind="codex"), evil, "")
    assert args[-1] == "-"
    assert evil not in args


def test_codex_executable_mapping(config):
    runner = AgentRunner(config)
    p = AgentProfile(id="c", label="C", kind="codex")
    assert runner.executable_for(p) == "codex"


def test_parse_codex_jsonl_session_and_text():
    from agent_bridge.runner import parse_codex_jsonl

    raw = (
        '{"type":"thread.started","thread_id":"tid-12345678"}\n'
        '{"type":"item","item":{"text":"hello from codex"}}\n'
    )
    reply, sid = parse_codex_jsonl(raw, "")
    assert sid == "tid-12345678"
    assert "hello from codex" in reply


def test_agy_first_turn_no_claude_session_flags():
    """agy rejects --session-id/--resume; first turn invents no uuid."""
    p = _profile(id="agy", kind="agy", permission_mode="")
    args, sid = build_turn_args(p, "hello", "")
    assert args[:3] == ["agy", "-p", "hello"]
    assert ["--output-format", "stream-json"] == args[3:5]
    assert "--session-id" not in args
    assert "--resume" not in args
    assert "--conversation" not in args
    assert "--dangerously-skip-permissions" not in args
    assert args[args.index("--print-timeout") + 1] == "168h"
    assert sid == ""


def test_agy_print_timeout_overrides_host_elapsed_caps():
    """Issue #25: leftover 30m/60m extra_args must not remain on argv."""
    from agent_bridge.runner import AGY_PRINT_TIMEOUT

    p = _profile(
        id="agy",
        kind="agy",
        extra_args=["--print-timeout", "30m", "--print-timeout=60m"],
    )
    args, _ = build_turn_args(p, "hi", "")
    assert args.count("--print-timeout") == 1
    assert args[args.index("--print-timeout") + 1] == AGY_PRINT_TIMEOUT
    assert "30m" not in args
    assert "60m" not in args
    assert "--print-timeout=60m" not in args


def test_agy_resume_uses_conversation_flag():
    p = _profile(id="agy", kind="agy", model="gemini-x")
    args, sid = build_turn_args(p, "again", "conv-abc")
    assert sid == "conv-abc"
    assert args[:3] == ["agy", "-p", "again"]
    assert "--conversation" in args and "conv-abc" in args
    assert "--resume" not in args and "--session-id" not in args
    assert "--model" in args and "gemini-x" in args
    assert "--dangerously-skip-permissions" not in args


def test_agy_request_review_omits_skip_permissions():
    p = _profile(id="agy", kind="agy", permission_mode="request-review")
    args, _ = build_turn_args(p, "hi", "")
    assert "--dangerously-skip-permissions" not in args


def test_agy_parse_json_reply_and_conversation_id():
    from agent_bridge.runner import parse_agy_json

    raw = (
        '{"conversation_id":"cid-1","status":"SUCCESS",'
        '"response":"Hello from AG\\n"}'
    )
    reply, cid, err = parse_agy_json(raw, "")
    assert err == ""
    assert cid == "cid-1"
    assert reply == "Hello from AG"


def test_agy_parse_json_non_success_status():
    from agent_bridge.runner import parse_agy_json

    raw = '{"conversation_id":"c2","status":"ERROR","response":"nope","error":"boom"}'
    reply, cid, err = parse_agy_json(raw, "fallback")
    assert cid == "c2"
    assert reply == "nope"
    assert "boom" in err


def test_agy_parse_stream_result_is_completion_authority():
    """Issue #32: init/step_update telemetry must not hide a terminal result."""
    from agent_bridge.runner import parse_agy_stream

    raw = "\n".join([
        '{"event":"init","conversation_id":"91ccd6bb-dc90-47a6-8170-cc7beb0ffeea"}',
        '{"event":"step_update","step_update":{"step_type":"user_input","state":"DONE"}}',
        '{"event":"result","result":{"status":"SUCCESS","response":"Hello from AGY",'
        '"conversation_id":"91ccd6bb-dc90-47a6-8170-cc7beb0ffeea"}}',
    ])
    reply, cid, err, complete = parse_agy_stream(raw, "")
    assert complete is True
    assert err == ""
    assert reply == "Hello from AGY"
    assert cid == "91ccd6bb-dc90-47a6-8170-cc7beb0ffeea"


def test_agy_parse_stream_without_result_is_incomplete_not_dump():
    """Issue #32: stream activity without a result is a safe failure, not JSON."""
    from agent_bridge.runner import parse_agy_stream

    raw = "\n".join([
        '{"event":"init","conversation_id":"cid-stream"}',
        '{"event":"step_update","step_update":{"step_type":"user_input","state":"DONE"}}',
        '{"event":"native_output","native_output":{"text":"process_alive true"}}',
    ])
    reply, cid, err, complete = parse_agy_stream(raw, "fallback")
    assert complete is False
    assert cid == "cid-stream"
    assert "Retry" in err
    assert "process_alive" not in err
    assert "native_output" not in (reply or "")
    assert "native_output" not in err


def test_user_visible_error_strips_runtime_telemetry():
    from agent_bridge.runner import user_visible_error

    dumped = (
        '1 process_alive pid=4321\n'
        '2 native_output {"event":"step_update","step_type":"user_input"}'
    )
    shown = user_visible_error(dumped)
    assert "process_alive" not in shown
    assert "native_output" not in shown
    assert "Retry" in shown


def test_agy_reply_naming_a_column_is_kept_but_a_dump_is_not():
    """A sentence that names runtime_runs.failure_kind is a reply.

    A structured telemetry or row dump is still not phone text.
    """
    from agent_bridge.runner import parse_agy_json, user_visible_error

    prose = (
        "The runtime_runs.failure_kind column was repetition. "
        "tool_name was a web search and run_id was an example."
    )
    raw = (
        '{"conversation_id":"cid-prose","status":"SUCCESS","response":'
        + json.dumps(prose)
        + "}"
    )
    reply, cid, err = parse_agy_json(raw, "")
    assert err == ""
    assert cid == "cid-prose"
    assert "failure_kind" in reply
    assert "usable reply" not in reply

    dumped = (
        '1 process_alive pid=4321\n'
        '2 native_output {"event":"step_update","step_type":"user_input"}'
    )
    shown = user_visible_error(dumped)
    assert "process_alive" not in shown
    assert "Retry" in shown

    row = (
        '{"run_id":"abc","failure_kind":"repetition",'
        '"tool_name":"web","semantic_state":"ended"}'
    )
    hidden = user_visible_error(row)
    assert "failure_kind" not in hidden
    assert "Retry" in hidden


def test_markdown_link_naming_failure_kind_is_kept_but_prefixed_row_is_not():
    """A leading bracket is not a dump. A JSON key after a prefix still is."""
    from agent_bridge.runner import parse_agy_json, user_visible_error

    prose = (
        "[Incident report](https://example.test) explains why "
        "failure_kind was set"
    )
    raw = (
        '{"conversation_id":"cid-link","status":"SUCCESS","response":'
        + json.dumps(prose)
        + "}"
    )
    reply, cid, err = parse_agy_json(raw, "")
    assert err == ""
    assert cid == "cid-link"
    assert reply == prose
    assert "usable reply" not in reply

    shown = user_visible_error(prose)
    assert shown == prose
    assert "Retry" not in shown

    hidden = user_visible_error(
        'Record: {"run_id":"abc","failure_kind":"repetition"}'
    )
    assert "failure_kind" not in hidden
    assert "run_id" not in hidden
    assert "Retry" in hidden


def test_extract_terminal_reply_ignores_incomplete_agy_stream():
    from agent_bridge.runner import extract_terminal_reply

    raw = "\n".join([
        '{"event":"init","conversation_id":"cid-stream"}',
        '{"event":"native_output","native_output":{"text":"process_alive true"}}',
    ])
    assert extract_terminal_reply(raw, "agy") == ""


def test_stream_json_keeps_token_chunks_and_splits_prefixed_utterances():
    from agent_bridge.runner import _extract_stream_json_reply

    tokens = "\n".join([
        '{"type":"system","subtype":"init","session_id":"s1"}',
        '{"type":"assistant","message":{"content":[{"type":"text","text":"Hel"}]}}',
        '{"type":"assistant","message":{"content":[{"type":"text","text":"lo"}]}}',
        '{"type":"result","result":"","session_id":"s1"}',
    ])
    reply, sid, _usage, err, _cls = _extract_stream_json_reply(tokens, "", None)
    assert err == ""
    assert sid == "s1"
    assert reply == "Hello"

    prefixed = "\n".join([
        '{"type":"system","subtype":"init","session_id":"s2"}',
        '{"type":"assistant","message":{"content":[{"type":"text","text":"GRK: probing Laptop."}]}}',
        '{"type":"assistant","message":{"content":[{"type":"text","text":"GRK: final answer."}]}}',
        '{"type":"result","result":"","session_id":"s2"}',
    ])
    reply2, _sid2, _u2, err2, _c2 = _extract_stream_json_reply(prefixed, "", None)
    assert err2 == ""
    assert reply2 == "GRK: probing Laptop.\n\nGRK: final answer."


def test_stream_json_usage_uses_init_model_not_bigger_helper():
    """D10: headless stream-json path labels the init model, not the helper."""
    from agent_bridge.runner import _extract_stream_json_reply

    init = {
        "type": "system", "subtype": "init",
        "session_id": "s-d10", "model": "claude-opus-5-5",
    }
    assistant = {
        "type": "assistant",
        "message": {"content": [{"type": "text", "text": "ok"}]},
    }
    result = {
        "type": "result", "result": "ok", "session_id": "s-d10",
        "usage": {"input_tokens": 10, "output_tokens": 4},
        "modelUsage": {
            "claude-sonnet-5": {
                "inputTokens": 9000, "outputTokens": 8000,
                "contextWindow": 200000,
            },
            "claude-opus-5-5": {
                "inputTokens": 10, "outputTokens": 4,
                "contextWindow": 1000000,
            },
            "claude-haiku-4-5-20251001": {
                "inputTokens": 12, "outputTokens": 8,
                "contextWindow": 200000,
            },
        },
    }
    stdout = "\n".join(
        json.dumps(ev) for ev in (init, assistant, result)
    )
    reply, sid, usage, err, _cls = _extract_stream_json_reply(stdout, "", None)
    assert err == ""
    assert sid == "s-d10"
    assert reply == "ok"
    assert usage["model_id"] == "claude-opus-5-5"
    assert usage["context_tokens"] == 1000000
    assert usage["helper_models"] == ["claude-sonnet-5"]
    assert usage["input_tokens"] == 10
    assert usage["output_tokens"] == 4


def test_agy_executable_mapping(config):
    runner = AgentRunner(config)
    p = AgentProfile(id="a", label="Antigravity", kind="agy")
    assert runner.executable_for(p) == "agy"


def test_goose_first_turn_and_resume():
    p = _profile(id="goose", kind="goose", model="anthropic/claude-sonnet-4")
    args, sid = build_turn_args(p, "hi", "")
    assert args[0:2] == ["goose", "run"]
    assert "-t" in args and args[args.index("-t") + 1] == "hi"
    assert "-n" in args and args[args.index("-n") + 1] == sid
    assert "--resume" not in args
    assert "-q" in args
    assert "--model" in args and "anthropic/claude-sonnet-4" in args
    assert "--provider" in args and "openrouter" in args
    assert sid

    args2, sid2 = build_turn_args(p, "again", sid)
    assert sid2 == sid
    assert "--resume" in args2
    assert args2[args2.index("-n") + 1] == sid


async def test_mock_mode_never_spawns(config):
    runner = AgentRunner(config)
    assert runner.mock_mode
    result = await runner.run_turn(config.agent("grok"), "ping")
    assert result.ok
    assert result.reply == "[mock:grok] ping"
    assert result.agent_session_id.startswith("mock-")


async def test_mock_mode_keeps_session(config):
    runner = AgentRunner(config)
    result = await runner.run_turn(config.agent("grok"), "ping", "sid-1")
    assert result.agent_session_id == "sid-1"


async def test_live_mode_missing_cli(tmp_path):
    cfg = BridgeConfig(provider_mode="live", data_dir=str(tmp_path),
                       agents=[_profile(kind="generic",
                                        command=["definitely-not-a-cli-xyz",
                                                 "{prompt}"])])
    runner = AgentRunner(cfg)
    assert not runner.available(cfg.agents[0])
    result = await runner.run_turn(cfg.agents[0], "hi")
    assert not result.ok
    assert "not found" in result.error.lower()


async def test_live_mode_empty_cwd_refused(tmp_path, monkeypatch):
    """AB-1: empty cwd must not inherit the bridge launch directory."""
    import asyncio
    import shutil

    cfg = BridgeConfig(
        provider_mode="live",
        data_dir=str(tmp_path),
        agents=[_profile(kind="generic", command=["fake-cli", "{prompt}"], cwd="")],
    )
    runner = AgentRunner(cfg)
    monkeypatch.setattr(shutil, "which", lambda name: "/fake/bin/fake-cli")
    called = {"subprocess": False}

    async def _boom(*_a, **_kw):
        called["subprocess"] = True
        raise AssertionError("create_subprocess_exec must not be called")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _boom)
    result = await runner.run_turn(cfg.agents[0], "hi")
    assert not result.ok
    assert "cwd is not set" in result.error or "not set" in result.error
    assert not called["subprocess"]


def test_available_in_mock_mode(config):
    runner = AgentRunner(config)
    for a in config.agents:
        assert runner.available(a)
