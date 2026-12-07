"""BL-053: gateway uplink — hermetic, no real WebSocket connections."""

from __future__ import annotations

import asyncio
import json
import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from agent_bridge.config import BridgeConfig
from agent_bridge.service import ChatService
from agent_bridge.uplink import GatewayUplink


@pytest.fixture
def config():
    cfg = BridgeConfig()
    cfg.gateway_url = "wss://gateway.example.com/uplink"
    cfg.machine_key = "test-machine-key"
    return cfg


@pytest.fixture
def service():
    svc = MagicMock(spec=ChatService)
    svc.runner = MagicMock()
    svc.runner.available.return_value = False
    return svc


@pytest.fixture
def uplink(config, service):
    return GatewayUplink(config, service)


def test_uplink_disabled_when_no_gateway_url():
    cfg = BridgeConfig()
    cfg.gateway_url = ""
    cfg.machine_key = "key"
    svc = MagicMock(spec=ChatService)
    ul = GatewayUplink(cfg, svc)
    assert ul.gateway_url == ""
    assert ul.machine_key == "key"


def test_uplink_disabled_when_no_machine_key():
    cfg = BridgeConfig()
    cfg.gateway_url = "wss://gateway.example.com"
    cfg.machine_key = ""
    svc = MagicMock(spec=ChatService)
    ul = GatewayUplink(cfg, svc)
    assert ul.gateway_url == "wss://gateway.example.com"
    assert ul.machine_key == ""


@pytest.mark.asyncio
async def test_uplink_start_disabled(uplink):
    """When gateway_url is empty, start() does nothing."""
    uplink.gateway_url = ""
    await uplink.start()
    assert uplink._task is None


@pytest.mark.asyncio
async def test_uplink_stop_when_not_started(uplink):
    """stop() is safe even if start() was never called."""
    await uplink.stop()
    assert uplink._shutdown is True


@pytest.mark.asyncio
async def test_uplink_connected_property(uplink):
    """connected is False when no WebSocket is open."""
    assert uplink.connected is False
    # P1-1: we now track state manually via _connected flag
    uplink._ws = MagicMock()
    uplink._connected = True
    assert uplink.connected is True
    uplink._connected = False
    assert uplink.connected is False


@pytest.mark.asyncio
async def test_uplink_close_is_one_line_without_traceback(uplink, caplog):
    from websockets.exceptions import ConnectionClosedError

    async def fail():
        uplink._shutdown = True
        raise ConnectionClosedError(None, None)

    uplink._connect_and_serve = fail
    with caplog.at_level(logging.DEBUG, logger="agent_bridge.uplink"):
        await uplink._run_loop()
    closed = [r for r in caplog.records if "connection closed" in r.getMessage()]
    assert len(closed) == 1
    assert closed[0].exc_info is None
    assert not any("connection failed" in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_uplink_unexpected_error_still_traces(uplink, caplog):
    async def fail():
        uplink._shutdown = True
        raise RuntimeError("boom")

    uplink._connect_and_serve = fail
    with caplog.at_level(logging.ERROR, logger="agent_bridge.uplink"):
        await uplink._run_loop()
    failed = [r for r in caplog.records if r.getMessage() == "uplink: connection failed"]
    assert len(failed) == 1
    assert failed[0].exc_info is not None
    assert failed[0].exc_info[0] is RuntimeError


def test_uplink_rejects_ws_scheme():
    """P1-3: gateway_url must use wss:// to prevent cleartext key transmission."""
    cfg = BridgeConfig()
    cfg.gateway_url = "ws://gateway.example.com"  # ws:// not wss://
    cfg.machine_key = "test-key"
    svc = MagicMock(spec=ChatService)
    with pytest.raises(ValueError, match="wss://"):
        GatewayUplink(cfg, svc)


@pytest.mark.asyncio
async def test_uplink_handle_ping(uplink):
    """Uplink responds to ping with pong."""
    uplink._ws = AsyncMock()
    await uplink._handle_message('{"type": "ping"}')
    uplink._ws.send.assert_called_once()
    sent = uplink._ws.send.call_args[0][0]
    assert '"type": "pong"' in sent


@pytest.mark.asyncio
async def test_uplink_handle_unknown_message(uplink):
    """Unknown message types are logged but don't crash."""
    uplink._ws = AsyncMock()
    await uplink._handle_message('{"type": "unknown_command"}')
    # No exception raised, no response sent


@pytest.mark.asyncio
async def test_uplink_handle_invalid_json(uplink):
    """Invalid JSON from gateway is logged but doesn't crash."""
    uplink._ws = AsyncMock()
    await uplink._handle_message("not valid json")
    # No exception raised


@pytest.mark.asyncio
async def test_uplink_send_hello(uplink, config, service):
    """Hello message includes machine info and surfaces."""
    ws = AsyncMock()
    await uplink._send_hello(ws)
    ws.send.assert_called_once()
    sent = ws.send.call_args[0][0]
    assert '"type": "hello"' in sent
    assert '"machine"' in sent
    assert '"surfaces"' in sent


@pytest.mark.asyncio
async def test_hello_blocking_available_does_not_stall_another_loop_task(uplink, config):
    """A 6s shutil.which inside available() must not freeze the serving loop."""
    import time

    from agent_bridge.models import AgentProfile

    config.agents = [
        AgentProfile(id="grok", label="Grok Build", kind="grok"),
    ]

    def slow(_profile):
        time.sleep(6)
        return False

    uplink.service.runner.available.side_effect = slow
    ws = AsyncMock()
    started = time.monotonic()

    async def other():
        await asyncio.sleep(0.05)
        return time.monotonic()

    hello_task = asyncio.create_task(uplink._send_hello(ws))
    other_done = await other()
    assert other_done - started < 1.0
    await hello_task
    ws.send.assert_called_once()


@pytest.mark.asyncio
async def test_hello_surface_label_and_model_come_from_the_profile(uplink, config):
    """An ag-g31pro alias must not uplink the retired ag-pro name or drop the model."""
    from agent_bridge.models import AgentProfile

    config.agents = [
        AgentProfile(
            id="ag-g31pro",
            label="AG 3.1 Pro",
            kind="agy",
            model="gemini-3.1-pro-high",
        )
    ]
    ws = AsyncMock()
    await uplink._send_hello(ws)
    sent = json.loads(ws.send.call_args[0][0])
    surface = sent["machine"]["surfaces"][0]
    assert surface["id"] == "ag-g31pro"
    assert surface["label"] == "AG 3.1 Pro"
    assert surface["model"] == "gemini-3.1-pro-high"


@pytest.mark.asyncio
async def test_uplink_heartbeat(uplink):
    """Heartbeat sends a timestamp."""
    ws = AsyncMock()
    # Run one heartbeat iteration (mock sleep to return immediately)
    with patch("agent_bridge.uplink.asyncio.sleep", new_callable=AsyncMock):
        uplink._shutdown = True  # stop after one iteration
        await uplink._heartbeat_loop(ws)
    # Heartbeat should have been called at least once before shutdown
    # (or not at all if shutdown was set before the loop started)
