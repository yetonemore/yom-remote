"""Hermetic fixtures for the 2026-09-15 runtime recovery batch.

Covers remaining BL-148 / BL-162 / BL-149 / BL-150 and the shipped #32
telemetry/terminal-authority behaviour on this 3658ecc-based train.
No real CLIs, no network, no provider processes.
"""

from __future__ import annotations

from fastapi.testclient import TestClient

from agent_bridge.models import Channel
from agent_bridge.runtime.text import append_visible_text
from agent_bridge.web.app import create_app

TOKEN = "test-token"


def _auth(client: TestClient) -> None:
    assert client.post("/auth", data={"token": TOKEN}).status_code in (200, 303)


def test_append_visible_text_keeps_tokens_splits_progress():
    parts: list[str] = []
    assert append_visible_text(parts, "Hel") == "Hel"
    assert append_visible_text(parts, "lo world") == "lo world"
    assert "".join(parts) == "Hello world"

    parts = []
    append_visible_text(parts, "GRK: probing Laptop.")
    streamed = append_visible_text(parts, "GRK: still looking.")
    assert "".join(parts) == "GRK: probing Laptop.\n\nGRK: still looking."
    assert streamed == "\n\nGRK: still looking."


def test_health_degraded_when_db_probe_fails(config, monkeypatch):
    with TestClient(create_app(config)) as client:
        service = client.app.state.service
        monkeypatch.setattr(service.store, "probe_db_sync", lambda timeout_s=1.0: False)
        r = client.get("/health")
        assert r.status_code == 200
        body = r.json()
        assert body["host_online"] is True
        assert body["db_ok"] is False
        assert body["loop_ok"] is True
        assert body["ok"] is False
        assert body["bridge"] == "degraded"
        assert body["version"]
        assert body["commit"]
        assert "mode" not in body


def test_html_reopen_unavailable_is_503_retry_back(config):
    with TestClient(create_app(config)) as client:
        _auth(client)
        service = client.app.state.service
        service.note_db_ok(False)
        r = client.get("/c/any-id", follow_redirects=False)
        assert r.status_code == 503
        assert "text/html" in r.headers.get("content-type", "")
        text = r.text.lower()
        assert "temporarily unavailable" in text
        assert "still online" in text
        assert "retry" in text
        assert 'href="/"' in r.text
        assert 'href="/c/any-id"' in r.text


def test_api_reopen_unavailable_is_503_json(config):
    with TestClient(create_app(config)) as client:
        _auth(client)
        service = client.app.state.service
        service.note_db_ok(False)
        r = client.get("/api/v1/conversations/any-id")
        assert r.status_code == 503
        body = r.json()
        assert body["retry"] is True
        assert body["back"] is True
        assert body["host_online"] is True
        assert body["bridge"] == "degraded"


async def test_availability_idle_bridge_is_ok_not_offline(service):
    snap = service.availability_snapshot()
    assert snap["host_online"] is True
    assert snap["bridge"] == "ok"
    assert snap["ok"] is True


async def test_send_then_reopen_keeps_exactly_one_terminal(service):
    conv = await service.start_conversation("grok", Channel.WEB.value)
    await service.send(conv.id, "hello")
    await service.reopen_session(conv.id)
    await service.reopen_session(conv.id)
    messages = await service.store.list_messages(conv.id)
    agents = [m for m in messages if m.role == "agent"]
    users = [m for m in messages if m.role == "user"]
    assert len(users) == 1
    assert len(agents) == 1


def test_health_loop_ok_on_live_app_loop(config):
    with TestClient(create_app(config)) as client:
        body = client.get("/health").json()
        assert body["host_online"] is True
        assert body["db_ok"] is True
        assert body["loop_ok"] is True
        assert body["ok"] is True
        assert body["bridge"] == "ok"
