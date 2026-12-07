"""Notifications contract v1 — hermetic. No socket, no port 8765."""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path

import pytest

from agent_bridge.config import BridgeConfig, load_config
from agent_bridge.models import Channel, TurnResult
from agent_bridge.service import ChatService
from agent_bridge.uplink import GatewayUplink


class _FakeProc:
    def __init__(self):
        self.returncode = None
        self.killed = asyncio.Event()

    def kill(self):
        self.returncode = -9
        self.killed.set()


class _CancellableRunner:
    mock_mode = True

    def available(self, profile):
        return True

    async def run_turn(self, profile, prompt, agent_session_id="", on_proc=None):
        proc = _FakeProc()
        if on_proc is not None:
            on_proc(proc)
        await proc.killed.wait()
        return TurnResult(
            ok=False, reply="SHOULD-NOT-SEND", agent_session_id=agent_session_id,
            exit_code=-9, error="killed",
        )


def _capture_uplink(config, service):
    config.gateway_url = "wss://gateway.example.com/uplink"
    config.machine_key = "test-machine-key"
    uplink = GatewayUplink(config, service)
    frames = []

    async def capture(payload):
        frames.append(payload)

    uplink._ws_send = capture
    uplink._ws = object()
    uplink._connected = True
    return uplink, frames


async def _drain(service):
    if service._notify_tasks:
        await asyncio.gather(*list(service._notify_tasks))


async def test_completed_turn_sends_one_frame(service, config):
    config.notify_uplink = True
    config.machine_name = "Laptop"
    uplink, frames = _capture_uplink(config, service)
    conv = await service.start_conversation("grok", Channel.WEB.value)
    await service.store.set_title(conv.id, "Ship notes")
    result = await service.send(conv.id, "SECRET-PROMPT-do-not-leak")
    await _drain(service)

    assert result.ok
    assert uplink.connected
    assert len(frames) == 1
    frame = frames[0]
    assert frame["type"] == "notify.event"
    event = frame["payload"]
    assert list(event) == [
        "id", "kind", "machine_id", "conversation_id", "run_id",
        "chat_title", "ts", "path",
    ]
    assert event["kind"] == "turn_finished"
    assert event["machine_id"] == "laptop"
    assert event["conversation_id"] == conv.id
    assert event["chat_title"] == "Ship notes"
    assert event["path"] == f"/c/{conv.id}"
    assert event["id"] == f"laptop:{event['run_id']}:turn_finished"
    blob = json.dumps(frame)
    assert result.reply not in blob
    assert "SECRET-PROMPT-do-not-leak" not in blob
    assert "reply" not in event


async def test_automatic_title_is_not_sent_as_the_prompt(service, config):
    config.notify_uplink = True
    config.machine_name = "Laptop"
    _uplink, frames = _capture_uplink(config, service)
    conv = await service.start_conversation("grok", Channel.WEB.value)
    result = await service.send(conv.id, "the prompt itself")
    await _drain(service)
    assert result.ok
    assert len(frames) == 1
    event = frames[0]["payload"]
    assert event["chat_title"] == ""
    assert "the prompt itself" not in json.dumps(frames[0])
    assert result.reply not in json.dumps(frames[0])


async def test_cancelled_turn_sends_nothing(config, store):
    config.notify_uplink = True
    config.machine_name = "Laptop"
    service = ChatService(config, store, _CancellableRunner())
    _uplink, frames = _capture_uplink(config, service)
    conv = await service.start_conversation("grok", Channel.WEB.value)
    await store.set_agent_session(conv.id, "sid")
    turn = asyncio.create_task(service.send(conv.id, "long job"))
    for _ in range(100):
        await asyncio.sleep(0.01)
        if conv.id in service._headless_procs:
            break
    assert await service.cancel(conv.id)
    result = await turn
    await _drain(service)
    assert not result.ok
    assert result.error == "Turn cancelled."
    assert frames == []


async def test_flag_off_sends_nothing(service, config):
    assert config.notify_uplink is False
    config.machine_name = "Laptop"
    _uplink, frames = _capture_uplink(config, service)
    conv = await service.start_conversation("grok", Channel.WEB.value)
    result = await service.send(conv.id, "hello")
    await _drain(service)
    assert result.ok
    assert frames == []
    assert service._notify_tasks == set()


async def test_payload_drops_a_reply_body():
    from agent_bridge.notify_uplink import project_event

    leaked = project_event({
        "id": "laptop:run1:turn_finished",
        "kind": "turn_finished",
        "machine_id": "laptop",
        "conversation_id": "abc123",
        "run_id": "run1",
        "chat_title": "Ship notes",
        "ts": "2026-10-24T02:30:00Z",
        "path": "/c/abc123",
        "reply": "the secret reply body",
        "prompt": "the secret prompt",
    })
    assert leaked is not None
    blob = json.dumps(leaked)
    assert "secret reply" not in blob
    assert "secret prompt" not in blob
    assert "reply" not in leaked


async def test_unknown_gateway_type_does_not_break_the_uplink(config, service, caplog):
    config.notify_uplink = True
    uplink, frames = _capture_uplink(config, service)
    raw = json.dumps({"type": "error", "error": "unknown type notify.event"})
    with caplog.at_level(logging.WARNING, logger="agent_bridge.uplink"):
        await uplink._handle_message(raw)
        await uplink._handle_message(raw)
        await uplink._handle_message(json.dumps({"type": "ping"}))
    warnings = [r for r in caplog.records if "unknown" in r.getMessage()]
    assert len(warnings) == 1
    assert frames == [{"type": "pong"}]
    assert uplink._ws is not None
    assert uplink.connected


def test_flag_off_ignores_unknown_type_without_a_new_log(config, service, caplog):
    config.notify_uplink = False
    uplink, frames = _capture_uplink(config, service)

    async def run():
        with caplog.at_level(logging.DEBUG, logger="agent_bridge.uplink"):
            await uplink._handle_message(json.dumps({"type": "error", "error": "unknown type"}))
            await uplink._handle_message(json.dumps({"type": "ping"}))

    asyncio.run(run())
    assert not any("unknown" in r.getMessage() for r in caplog.records)
    assert frames == [{"type": "pong"}]


def test_example_config_defaults_notify_off(tmp_path, monkeypatch):
    monkeypatch.delenv("BRIDGE_NOTIFY_UPLINK", raising=False)
    monkeypatch.delenv("BRIDGE_NOTIFY_MACHINE_ID", raising=False)
    monkeypatch.delenv("BRIDGE_DATA_DIR", raising=False)
    example = Path(__file__).resolve().parents[1] / "config.example.yaml"
    text = example.read_text(encoding="utf-8")
    assert "notify:" in text
    assert "uplink: false" in text
    target = tmp_path / "config.yaml"
    target.write_text(
        "notify:\n  uplink: true\n  machine_id: Laptop\n",
        encoding="utf-8",
    )
    missing_env = tmp_path / "no.env"
    cfg = load_config(str(target), env_path=str(missing_env))
    assert cfg.notify_uplink is True
    assert cfg.notify_machine_id == "laptop"
    off = tmp_path / "off.yaml"
    off.write_text("notify:\n  uplink: false\n", encoding="utf-8")
    cfg_off = load_config(str(off), env_path=str(missing_env))
    assert cfg_off.notify_uplink is False
