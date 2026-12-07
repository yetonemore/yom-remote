"""Qoder (and Claude) headless replies are the answer, never the raw stream.

The room dry round stored qodercli stream-json because the pre-reap flush
saved stdout before the parser ran. These fixtures are that shape: the
cr30 take, and a direct room-mode qodercli run.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

FIXTURES = Path(__file__).parent / "fixtures"


def _load(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def _result_text(raw: str) -> str:
    for line in raw.splitlines():
        event = json.loads(line)
        if event.get("type") == "result":
            return str(event.get("result") or "").strip()
    raise AssertionError("fixture has no result event")


def _without_result(raw: str) -> str:
    kept = []
    for line in raw.splitlines():
        if not line.strip():
            continue
        if json.loads(line).get("type") == "result":
            continue
        kept.append(line)
    return "\n".join(kept) + "\n"


@pytest.mark.parametrize(
    "name",
    ["qoder_room_stream_cr30.jsonl", "qoder_room_stream_offline.jsonl"],
)
def test_parser_returns_the_result_text_not_the_stream(name):
    from agent_bridge.runner import _extract_stream_json_reply

    raw = _load(name)
    expected = _result_text(raw)
    reply, _sid, _usage, err, cls = _extract_stream_json_reply(raw, "", None)
    assert err == ""
    assert cls == ""
    assert reply == expected
    assert not reply.lstrip().startswith('{"type":')
    assert "qodercli_version" not in reply
    assert "qmodel_latest" not in reply


@pytest.mark.parametrize(
    "name",
    ["qoder_room_stream_cr30.jsonl", "qoder_room_stream_offline.jsonl"],
)
def test_pre_reap_flush_stores_the_answer_for_qoder(name):
    from agent_bridge.runner import extract_terminal_reply

    raw = _load(name)
    reply = extract_terminal_reply(raw, "qoder")
    assert reply == _result_text(raw)
    assert reply.strip() != raw.strip()
    # Claude uses the same stream-json parser and the same early flush.
    assert extract_terminal_reply(raw, "claude") == reply


def test_grok_plain_text_is_still_the_early_reply():
    from agent_bridge.runner import extract_terminal_reply

    assert extract_terminal_reply("plain grok text", "grok") == "plain grok text"


@pytest.mark.parametrize(
    "name",
    ["qoder_room_stream_cr30.jsonl", "qoder_room_stream_offline.jsonl"],
)
def test_stream_without_a_result_event_is_a_failure_not_a_dump(name):
    from agent_bridge.runtime.failures import F
    from agent_bridge.runner import _extract_stream_json_reply, extract_terminal_reply

    raw = _without_result(_load(name))
    reply, _sid, _usage, err, cls = _extract_stream_json_reply(raw, "", None)
    assert reply == ""
    assert cls == F.ADAPTER_FAILURE
    assert "without a result envelope" in err
    assert "qodercli_version" not in err
    assert not err.lstrip().startswith('{"type":')
    assert extract_terminal_reply(raw, "qoder") == ""


def test_unparsed_type_dump_is_not_a_reply():
    from agent_bridge.runtime.failures import F
    from agent_bridge.runner import _extract_stream_json_reply, extract_terminal_reply

    dump = '{"type":"system","subtype":"init" this is not json\n'
    reply, _sid, _usage, err, cls = _extract_stream_json_reply(dump, "", None)
    assert reply == ""
    assert cls == F.ADAPTER_FAILURE
    assert err
    assert extract_terminal_reply(dump, "qoder") == ""


def test_result_text_that_is_itself_a_stream_is_not_a_reply():
    from agent_bridge.runtime.failures import F
    from agent_bridge.runner import _extract_stream_json_reply

    inner = "\n".join([
        '{"type":"system","subtype":"init"}',
        '{"type":"result","result":"nested"}',
    ])
    stdout = "\n".join([
        '{"type":"system","subtype":"init","session_id":"s"}',
        json.dumps({"type": "result", "result": inner, "session_id": "s"}),
    ])
    reply, _sid, _usage, err, cls = _extract_stream_json_reply(stdout, "", None)
    assert reply == ""
    assert cls == F.ADAPTER_FAILURE
    assert "raw event stream" in err


def test_plain_text_fallback_still_succeeds():
    from agent_bridge.runner import _extract_stream_json_reply

    reply, _sid, _usage, err, cls = _extract_stream_json_reply(
        "plain text reply, no json\n", "", None
    )
    assert err == ""
    assert cls == ""
    assert reply == "plain text reply, no json"


@pytest.mark.asyncio
async def test_persist_then_reap_does_not_store_the_qoder_stream():
    from agent_bridge.runner import persist_then_reap

    raw = _load("qoder_room_stream_cr30.jsonl")
    stored: list[str] = []

    class _Handle:
        def __init__(self) -> None:
            self.reaped = False

        def reap_on_completion(self) -> None:
            self.reaped = True

    handle = _Handle()

    async def persist(reply: str) -> None:
        assert handle.reaped is False
        stored.append(reply)

    await persist_then_reap(handle, raw, "qoder", persist)
    assert stored == [_result_text(raw)]
    assert handle.reaped is True

    stored.clear()
    broken = _without_result(raw)
    await persist_then_reap(handle, broken, "qoder", persist)
    assert stored == []
    assert handle.reaped is True
