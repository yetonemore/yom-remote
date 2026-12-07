"""Tests for SSE streaming (BL-032): event bus + stream endpoint."""

from __future__ import annotations

import asyncio
import json

import pytest

from agent_bridge.events import TurnEventBus


# ---- TurnEventBus unit tests ----


def test_subscribe_and_publish():
    bus = TurnEventBus()
    q = bus.subscribe("c1")
    assert q is not None
    bus.publish("c1", "chunk", "hello")
    event = q.get_nowait()
    assert event == {"type": "chunk", "data": "hello"}


def test_publish_no_subscribers_is_noop():
    bus = TurnEventBus()
    bus.publish("c1", "chunk", "hello")  # should not raise


def test_unsubscribe():
    bus = TurnEventBus()
    q = bus.subscribe("c1")
    bus.unsubscribe("c1", q)
    bus.publish("c1", "chunk", "hello")
    assert q.empty()


def test_unsubscribe_unknown_is_noop():
    bus = TurnEventBus()
    q = asyncio.Queue()
    bus.unsubscribe("c1", q)  # should not raise


def test_subscriber_cap():
    bus = TurnEventBus()
    queues = []
    for _ in range(4):
        q = bus.subscribe("c1")
        assert q is not None
        queues.append(q)
    # 5th subscriber is rejected
    assert bus.subscribe("c1") is None


def test_multiple_subscribers_all_receive():
    bus = TurnEventBus()
    q1 = bus.subscribe("c1")
    q2 = bus.subscribe("c1")
    bus.publish("c1", "chunk", "data")
    assert q1.get_nowait() == {"type": "chunk", "data": "data"}
    assert q2.get_nowait() == {"type": "chunk", "data": "data"}


def test_full_queue_drops_event():
    bus = TurnEventBus()
    q = bus.subscribe("c1")
    # Fill the queue (maxsize=256)
    for i in range(256):
        bus.publish("c1", "chunk", f"msg{i}")
    # This one should be dropped silently
    bus.publish("c1", "chunk", "overflow")
    assert q.qsize() == 256


def test_has_subscribers():
    bus = TurnEventBus()
    assert not bus.has_subscribers("c1")
    q = bus.subscribe("c1")
    assert bus.has_subscribers("c1")
    bus.unsubscribe("c1", q)
    assert not bus.has_subscribers("c1")


def test_separate_conversations_isolated():
    bus = TurnEventBus()
    q1 = bus.subscribe("c1")
    q2 = bus.subscribe("c2")
    bus.publish("c1", "chunk", "for-c1")
    assert not q1.empty()
    assert q2.empty()


# ---- SSE endpoint integration tests ----


def _make_config(tmp_path, token="test-token", mode="mock"):
    from agent_bridge.config import BridgeConfig
    from agent_bridge.models import AgentProfile
    return BridgeConfig(
        data_dir=str(tmp_path / "data"),
        auth_token=token,
        provider_mode=mode,
        agents=[
            AgentProfile(id="mock1", kind="mock", label="Mock",
                         cwd=str(tmp_path)),
        ],
    )


def test_stream_endpoint_returns_sse_content_type(tmp_path):
    from starlette.testclient import TestClient
    from agent_bridge.web.app import create_app

    config = _make_config(tmp_path)
    with TestClient(create_app(config)) as client:
        client.post("/auth", data={"token": "test-token"})
        # No turn running — should get done immediately
        resp = client.get("/c/nonexistent/stream")
        assert resp.status_code == 200
        assert "text/event-stream" in resp.headers["content-type"]


def test_stream_endpoint_done_when_no_turn(tmp_path):
    from starlette.testclient import TestClient
    from agent_bridge.web.app import create_app

    config = _make_config(tmp_path)
    with TestClient(create_app(config)) as client:
        client.post("/auth", data={"token": "test-token"})
        resp = client.get("/c/nonexistent/stream")
        assert "event: done" in resp.text


def test_stream_endpoint_requires_auth(tmp_path):
    """Unauthenticated requests should be rejected."""
    from starlette.testclient import TestClient
    from agent_bridge.web.app import create_app

    config = _make_config(tmp_path, token="secret-token")
    with TestClient(create_app(config)) as client:
        # No auth cookie — PWA fix (ae491e2): login shell returns 200
        # so Chrome Android can install. Auth is still required — the
        # response is the login form, not the stream.
        resp = client.get("/c/test/stream")
        assert resp.status_code == 200
        assert "Enter access token" in resp.text


# ---- Service-level chunk publishing ----


@pytest.mark.asyncio
async def test_service_publishes_done_event(tmp_path):
    """After a turn completes, the event bus emits 'done'."""
    from agent_bridge.config import BridgeConfig
    from agent_bridge.models import AgentProfile
    from agent_bridge.runner import AgentRunner
    from agent_bridge.service import ChatService
    from agent_bridge.store import ConversationStore

    config = BridgeConfig(
        data_dir=str(tmp_path / "data"),
        auth_token="t",
        provider_mode="mock",
        agents=[
            AgentProfile(id="m", kind="mock", label="M", cwd=str(tmp_path)),
        ],
    )
    store = ConversationStore(config.db_path)
    await store.init()
    runner = AgentRunner(config)
    service = ChatService(config, store, runner)

    conv = await service.start_conversation("m", "web")
    # Subscribe before the turn
    q = service.events.subscribe(conv.id)
    assert q is not None

    result = await service.send(conv.id, "hello")
    assert result.ok

    # Should have received a "done" event
    event = q.get_nowait()
    assert event["type"] == "done"

    service.events.unsubscribe(conv.id, q)
    await service.aclose()
    await store.close()


@pytest.mark.asyncio
async def test_warm_chunk_callback_publishes(tmp_path):
    """Warm turns publish chunk events to the bus."""
    from agent_bridge.config import BridgeConfig
    from agent_bridge.models import AgentProfile, TurnResult
    from agent_bridge.runner import AgentRunner
    from agent_bridge.service import ChatService
    from agent_bridge.store import ConversationStore

    config = BridgeConfig(
        data_dir=str(tmp_path / "data"),
        auth_token="t",
        provider_mode="live",
        agents=[
            AgentProfile(id="c", kind="claude", label="C",
                         cwd=str(tmp_path), warm=True),
        ],
    )
    store = ConversationStore(config.db_path)
    await store.init()
    runner = AgentRunner(config)
    service = ChatService(config, store, runner)

    # Monkeypatch warm.run_turn to simulate chunk streaming
    async def fake_warm(conv_id, profile, prompt, sid, on_chunk=None,
                        on_activity=None):
        if on_chunk:
            on_chunk("Hello ")
            on_chunk("world!")
        return TurnResult(ok=True, reply="Hello world!",
                          agent_session_id="s1", warm=True)

    service.warm.run_turn = fake_warm

    conv = await service.start_conversation("c", "web")
    q = service.events.subscribe(conv.id)

    result = await service.send(conv.id, "hi")
    assert result.ok

    # Collect events
    events = []
    while not q.empty():
        events.append(q.get_nowait())

    chunks = [e for e in events if e["type"] == "chunk"]
    dones = [e for e in events if e["type"] == "done"]
    assert len(chunks) == 2
    assert chunks[0]["data"] == "Hello "
    assert chunks[1]["data"] == "world!"
    assert len(dones) == 1

    service.events.unsubscribe(conv.id, q)
    await service.aclose()
    await store.close()
