"""HQ room loopback hook. No socket and no port 8765."""
from __future__ import annotations

import os
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from agent_bridge.config import BridgeConfig
from agent_bridge.models import AgentProfile
from agent_bridge.notify_uplink import hq_room_finished_event, project_event
from agent_bridge.web.app import create_app

SECRET = "hook-secret-local"


def _config(tmp_path) -> BridgeConfig:
    return BridgeConfig(
        provider_mode="mock",
        auth_token="phone-token",
        host="127.0.0.1",
        data_dir=str(tmp_path / "data"),
        agents=[
            AgentProfile(id="grok", label="Grok", kind="grok", permission_mode="dontAsk"),
        ],
        notify_uplink=True,
        notify_machine_id="server",
    )


def _app(tmp_path, *, notify: bool = True):
    cfg = _config(tmp_path)
    cfg.notify_uplink = notify
    app = create_app(cfg, skip_auth=False)
    frames: list[dict] = []

    async def capture(payload):
        frames.append(payload)

    class _Socket:
        async def close(self):
            return None

    app.state.uplink._ws_send = capture
    app.state.uplink._ws = _Socket()
    return app, frames


def _secret(tmp_path, monkeypatch, mode: int = 0o600) -> None:
    path = tmp_path / "hook.secret"
    path.write_text(SECRET + "\n", encoding="utf-8")
    os.chmod(path, mode)
    monkeypatch.setenv("BRIDGE_HQ_ROOM_NOTIFY_SECRET_FILE", str(path))
    if os.name == "nt" and mode == 0o600:
        # Windows chmod cannot represent POSIX owner-only permissions.
        monkeypatch.setattr("agent_bridge.web.hq_room_notify.read_secret", lambda: SECRET)


def _client(app, host: str = "127.0.0.1") -> TestClient:
    return TestClient(app, client=(host, 50000))


def test_loopback_hook_queues_one_hq_room_event(tmp_path, monkeypatch):
    _secret(tmp_path, monkeypatch)
    app, frames = _app(tmp_path)
    with _client(app) as client:
        first = client.post(
            "/internal/hq/round-finished",
            json={"round_id": "yb-round-1"},
            headers={"Authorization": f"Bearer {SECRET}"},
        )
        second = client.post(
            "/internal/hq/round-finished",
            json={"round_id": "yb-round-1"},
            headers={"Authorization": f"Bearer {SECRET}"},
        )
    assert first.status_code == 200
    assert first.json() == {"ok": True, "id": "server:yb-round-1:turn_finished"}
    assert second.status_code == 200
    assert len(frames) == 1
    frame = frames[0]
    assert frame["type"] == "notify.event"
    event = frame["payload"]
    assert event["kind"] == "turn_finished"
    assert event["machine_id"] == "server"
    assert event["chat_title"] == "HQ room"
    assert event["path"] == "/hq/room"
    assert event["conversation_id"] == "hq-room"
    assert event["id"] == "server:yb-round-1:turn_finished"
    assert "reply" not in event


def test_hook_rejects_non_loopback_forwarded_and_bad_secret(tmp_path, monkeypatch):
    _secret(tmp_path, monkeypatch)
    app, frames = _app(tmp_path)
    with _client(app, host="10.1.2.3") as client:
        refused = client.post(
            "/internal/hq/round-finished",
            json={"round_id": "yb-round-1"},
            headers={"Authorization": f"Bearer {SECRET}"},
        )
    assert refused.status_code == 403
    assert frames == []

    with _client(app) as client:
        forwarded = client.post(
            "/internal/hq/round-finished",
            json={"round_id": "yb-round-1"},
            headers={
                "Authorization": f"Bearer {SECRET}",
                "X-Forwarded-For": "10.1.2.3",
            },
        )
        wrong = client.post(
            "/internal/hq/round-finished",
            json={"round_id": "yb-round-1"},
            headers={"Authorization": "Bearer phone-token"},
        )
        bad_id = client.post(
            "/internal/hq/round-finished",
            json={"round_id": "not an id"},
            headers={"Authorization": f"Bearer {SECRET}"},
        )
    assert forwarded.status_code == 403
    assert wrong.status_code == 401
    assert bad_id.status_code == 400
    assert frames == []


def test_world_readable_secret_is_refused(tmp_path, monkeypatch):
    _secret(tmp_path, monkeypatch, mode=0o644)
    app, frames = _app(tmp_path)
    with _client(app) as client:
        response = client.post(
            "/internal/hq/round-finished",
            json={"round_id": "yb-round-1"},
            headers={"Authorization": f"Bearer {SECRET}"},
        )
    assert response.status_code == 401
    assert frames == []


def test_flag_off_does_not_queue(tmp_path, monkeypatch):
    _secret(tmp_path, monkeypatch)
    app, frames = _app(tmp_path, notify=False)
    with _client(app) as client:
        response = client.post(
            "/internal/hq/round-finished",
            json={"round_id": "yb-round-1"},
            headers={"Authorization": f"Bearer {SECRET}"},
        )
    assert response.status_code == 503
    assert frames == []


def test_hq_path_is_explicit_and_chat_paths_still_work():
    now = datetime(2026, 11, 7, 15, 0, tzinfo=timezone.utc)
    event = hq_room_finished_event(machine_id="Server", round_id="yb-round-9", now=now)
    assert event is not None
    assert event["path"] == "/hq/room"
    assert event["id"] == "server:yb-round-9:turn_finished"
    assert event["machine_id"] == "server"
    assert project_event({**event, "conversation_id": "abc", "path": "/hq/room"}) is None
    assert project_event({**event, "path": "/evil"}) is None
    chat = project_event({
        "id": "laptop:run1:turn_finished",
        "kind": "turn_finished",
        "machine_id": "laptop",
        "conversation_id": "abc123",
        "run_id": "run1",
        "chat_title": "Ship notes",
        "ts": "2026-10-24T02:30:00Z",
        "path": "/c/abc123",
    })
    assert chat is not None
    assert chat["path"] == "/c/abc123"
