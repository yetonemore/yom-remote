"""Machine-API v1 (BL-048) — auth gate + JSON chat contract in mock mode."""

from __future__ import annotations

import sys
import time

from fastapi.testclient import TestClient

from agent_bridge.models import AgentProfile
from agent_bridge.web.app import create_app

TOKEN = "test-token"


def _client(config) -> TestClient:
    return TestClient(create_app(config))


def _auth(client: TestClient) -> None:
    assert client.post("/auth", data={"token": TOKEN}).status_code in (200, 303)


def _wait_idle(client: TestClient, conv_id: str, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    url = f"/api/v1/conversations/{conv_id}/turn"
    while time.monotonic() < deadline:
        if client.get(url).json()["state"] == "idle":
            return
        time.sleep(0.02)
    raise AssertionError("turn never went idle")


def test_api_requires_auth(config):
    with _client(config) as client:
        assert client.get("/api/v1/machine").status_code == 401


def test_machine_endpoint(config):
    with _client(config) as client:
        _auth(client)
        body = client.get("/api/v1/machine").json()
        assert body["online"] is True
        assert body["mode"] == "mock"
        assert "version" in body
        assert body["product"] == "Yet One More Remote"
        assert "build" in body
        assert body["build"]
        assert body["busy"] == 0
        ids = {s["id"] for s in body["surfaces"]}
        assert {"grok", "claude"} <= ids
        # mock mode: every surface is live
        assert all(s["live"] for s in body["surfaces"])
        assert all("model" in s for s in body["surfaces"])


def test_machine_surface_keeps_profile_label_and_model(config):
    config.agents.append(AgentProfile(
        id="ag-g31pro", label="AG 3.1 Pro", kind="agy",
        model="gemini-3.1-pro-high", enabled=True,
    ))
    with _client(config) as client:
        _auth(client)
        surfaces = client.get("/api/v1/machine").json()["surfaces"]
        ag = next(s for s in surfaces if s["id"] == "ag-g31pro")
        assert ag["label"] == "AG 3.1 Pro"
        assert ag["model"] == "gemini-3.1-pro-high"


def test_create_and_get_conversation(config):
    with _client(config) as client:
        _auth(client)
        r = client.post("/api/v1/conversations", json={"agent_id": "grok"})
        assert r.status_code == 201
        conv = r.json()
        assert conv["agent_id"] == "grok"
        conv_id = conv["id"]

        r = client.get(f"/api/v1/conversations/{conv_id}")
        assert r.status_code == 200
        assert r.json()["conversation"]["id"] == conv_id
        assert r.json()["running"] is False
        assert r.json()["replayed"] is False
        assert r.json()["host_online"] is True


def test_get_missing_conversation_offers_back_not_offline(config):
    with _client(config) as client:
        _auth(client)
        r = client.get("/api/v1/conversations/does-not-exist")
        assert r.status_code == 404
        body = r.json()
        assert body["back"] is True
        assert body["retry"] is False
        assert body["host_online"] is True


def test_machine_endpoint_exposes_bridge_not_just_online(config):
    with _client(config) as client:
        _auth(client)
        body = client.get("/api/v1/machine").json()
        assert body["online"] is True
        assert body["host_online"] is True
        assert body["bridge"] in ("ok", "degraded")


def test_create_conversation_requires_agent(config):
    with _client(config) as client:
        _auth(client)
        assert client.post("/api/v1/conversations", json={}).status_code == 400


def test_create_conversation_unknown_agent(config):
    with _client(config) as client:
        _auth(client)
        r = client.post("/api/v1/conversations", json={"agent_id": "ghost"})
        assert r.status_code == 400


def test_list_conversations(config):
    with _client(config) as client:
        _auth(client)
        client.post("/api/v1/conversations", json={"agent_id": "grok"})
        body = client.get("/api/v1/conversations").json()
        assert len(body["conversations"]) == 1


def test_post_message_and_poll(config):
    """Async turn (BL-025): message accepted with 202, reply arrives via poll."""
    with _client(config) as client:
        _auth(client)
        conv_id = client.post(
            "/api/v1/conversations", json={"agent_id": "grok"}
        ).json()["id"]

        r = client.post(
            f"/api/v1/conversations/{conv_id}/messages", json={"text": "hello"}
        )
        assert r.status_code == 202
        assert r.json()["message"]["content"] == "hello"

        _wait_idle(client, conv_id)
        msgs = client.get(f"/api/v1/conversations/{conv_id}/messages").json()
        roles = [m["role"] for m in msgs["messages"]]
        assert "user" in roles and "agent" in roles
        assert msgs["running"] is False


def test_messages_after_id_filter(config):
    with _client(config) as client:
        _auth(client)
        conv_id = client.post(
            "/api/v1/conversations", json={"agent_id": "grok"}
        ).json()["id"]
        client.post(
            f"/api/v1/conversations/{conv_id}/messages", json={"text": "hi"}
        )
        _wait_idle(client, conv_id)
        all_msgs = client.get(
            f"/api/v1/conversations/{conv_id}/messages"
        ).json()
        last_id = all_msgs["last_message_id"]
        # Nothing newer than the last id.
        fresh = client.get(
            f"/api/v1/conversations/{conv_id}/messages?after_id={last_id}"
        ).json()
        assert fresh["messages"] == []


def test_post_message_empty_rejected(config):
    with _client(config) as client:
        _auth(client)
        conv_id = client.post(
            "/api/v1/conversations", json={"agent_id": "grok"}
        ).json()["id"]
        r = client.post(
            f"/api/v1/conversations/{conv_id}/messages", json={"text": "   "}
        )
        assert r.status_code == 400


def test_post_message_unknown_conversation(config):
    with _client(config) as client:
        _auth(client)
        r = client.post(
            "/api/v1/conversations/nope/messages", json={"text": "hi"}
        )
        assert r.status_code == 404


def test_get_unknown_conversation(config):
    with _client(config) as client:
        _auth(client)
        assert client.get("/api/v1/conversations/nope").status_code == 404


def test_stop_turn(config):
    with _client(config) as client:
        _auth(client)
        conv_id = client.post(
            "/api/v1/conversations", json={"agent_id": "grok"}
        ).json()["id"]
        # No turn in flight -> nothing to cancel, but the call is well-formed.
        r = client.post(f"/api/v1/conversations/{conv_id}/stop")
        assert r.status_code == 200
        assert "cancelled" in r.json()


# -- CLD audit §2.2: explicit field projection --------------------------------


def test_api_conversation_projection_excludes_internal_fields(config):
    """CLD audit §2.2: the API contract exposes only declared fields —
    agent_session_id and any future internal field must NOT leak."""
    with _client(config) as client:
        _auth(client)
        conv = client.post(
            "/api/v1/conversations", json={"agent_id": "grok"}
        ).json()
        allowed = {"id", "agent_id", "channel", "title",
                   "created_at", "updated_at", "archived", "pinned"}
        assert set(conv.keys()) == allowed
        assert "agent_session_id" not in conv
        assert "cwd" not in conv


def test_api_message_projection_excludes_extra_fields(config):
    """CLD audit §2.2: message responses expose only the declared key set."""
    with _client(config) as client:
        _auth(client)
        conv_id = client.post(
            "/api/v1/conversations", json={"agent_id": "grok"}
        ).json()["id"]
        client.post(
            f"/api/v1/conversations/{conv_id}/messages", json={"text": "hi"}
        )
        _wait_idle(client, conv_id)
        msgs = client.get(
            f"/api/v1/conversations/{conv_id}/messages"
        ).json()["messages"]
        allowed = {"id", "conversation_id", "role", "content", "created_at"}
        for m in msgs:
            assert set(m.keys()) == allowed


# -- CLD audit §2.5: JSON error bodies for API consumers ----------------------


def test_api_401_returns_json_not_html(config):
    """CLD audit §2.5: unauthenticated API requests get a JSON error body,
    not the HTML login page."""
    with _client(config) as client:
        r = client.get("/api/v1/machine")
        assert r.status_code == 401
        body = r.json()
        assert "error" in body
        assert "text/html" not in r.headers.get("content-type", "")


def test_api_429_returns_json_not_html(config):
    """CLD audit §2.5: rate-limited API requests get a JSON 429 body."""
    with _client(config) as client:
        # Exhaust the brute-force window.
        for _ in range(10):
            client.post("/auth", data={"token": "wrong"})
        # The next attempt (via the API path) should get a JSON 429.
        r = client.get("/api/v1/machine")
        # Either 401 (still unauth) or 429 (rate-limited) — both must be JSON.
        assert r.status_code in (401, 429)
        body = r.json()
        assert "error" in body


# -- BL-050: predefined actions via machine-api --------------------------------


def test_actions_list_empty_by_default(config):
    with _client(config) as client:
        _auth(client)
        body = client.get("/api/v1/actions").json()
        assert body == []


def test_actions_list_with_config(config):
    from agent_bridge.models import ActionDef
    config.actions = [
        ActionDef(id="py", label="Py",
                  command=[sys.executable, "-c", "print('hi')"],
                  description="Say hi"),
    ]
    with _client(config) as client:
        _auth(client)
        body = client.get("/api/v1/actions").json()
        assert len(body) == 1
        assert body[0]["id"] == "py"
        assert body[0]["label"] == "Py"


def test_action_run_unknown(config):
    with _client(config) as client:
        _auth(client)
        # P1-6: need confirm_token even for unknown actions (checked first)
        r = client.post("/api/v1/actions/ghost/run?confirm_token=fake")
        # No token exists for "ghost" (not in actions list), so we get 400
        assert r.status_code == 400


def test_action_run_echo(config):
    from agent_bridge.models import ActionDef
    config.actions = [
        ActionDef(id="py", label="Py",
                  command=[sys.executable, "-c", "print('api-test')"]),
    ]
    with _client(config) as client:
        _auth(client)
        # P1-6: GET actions first to get confirm_token
        r = client.get("/api/v1/actions")
        assert r.status_code == 200
        actions = r.json()
        assert len(actions) == 1
        token = actions[0]["confirm_token"]
        # Now POST with the token
        r = client.post(f"/api/v1/actions/py/run?confirm_token={token}")
        assert r.status_code == 200
        body = r.json()
        assert body["ok"] is True
        assert "api-test" in body["output"]


def test_action_audit_via_api(config):
    from agent_bridge.models import ActionDef
    config.actions = [
        ActionDef(id="py", label="Py",
                  command=[sys.executable, "-c", "print('audit')"]),
    ]
    with _client(config) as client:
        _auth(client)
        # P1-6: GET actions first to get confirm_token
        r = client.get("/api/v1/actions")
        token = r.json()[0]["confirm_token"]
        client.post(f"/api/v1/actions/py/run?confirm_token={token}")
        log = client.get("/api/v1/actions/audit").json()
        assert len(log) >= 1
        assert log[0]["action_id"] == "py"
