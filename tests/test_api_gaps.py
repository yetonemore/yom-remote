"""P0 headless gaps G1–G6. Hosted routes stay on the shared helpers."""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from agent_bridge.web import chat_shared
from agent_bridge.web.api import API_CAPABILITIES, API_REVISION
from agent_bridge.web.app import create_app
from agent_bridge.web.idempotency import IDEMPOTENCY_MAX, IdempotencyStore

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


class _Live:
    def done(self) -> bool:
        return False


def test_meta_requires_auth_and_lists_p0(config):
    with _client(config) as client:
        denied = client.get("/api/v1/meta")
        assert denied.status_code == 401
        assert "error" in denied.json()
        _auth(client)
        body = client.get("/api/v1/meta").json()
        assert body["api"] == "v1"
        assert body["api_revision"] == API_REVISION == 3
        assert body["bridge_version"]
        assert body["build"]
        assert body["uplink_web"] in ("off", "full")
        limits = body["limits"]
        assert limits["attach_count"] == 5
        assert limits["attach_bytes"] == 16 * 1024 * 1024
        assert limits["request_bytes"] == 80 * 1024 * 1024
        assert limits["page_size"] == 200
        caps = set(body["capabilities"])
        for name in (
            "meta", "messages.stream", "messages.attach", "messages.before_id",
            "messages.btw", "conversations.cwd", "conversations.rename",
            "conversations.pin", "conversations.unpin", "conversations.archive",
            "conversations.unarchive", "conversations.delete",
            "messages.events", "conversations.runtime", "search.chats",
            "agents.sessions", "conversations.export", "snippets",
            "settings",
        ):
            assert name in caps
        assert set(API_CAPABILITIES) == caps


def test_create_cwd_allowlist_and_hosted_page_sees_it(config):
    root = Path(config.data_dir).parent
    folder = root / "work"
    folder.mkdir()
    config.workspace_roots = [str(root)]
    with _client(config) as client:
        _auth(client)
        bad = client.post("/api/v1/conversations", json={
            "agent_id": "grok", "cwd": "/tmp/not-a-real-bridge-root",
        })
        assert bad.status_code == 400
        assert "error" in bad.json()
        bad_trav = client.post("/api/v1/conversations", json={
            "agent_id": "grok", "cwd": "../..",
        })
        assert bad_trav.status_code == 400
        assert "error" in bad_trav.json()
        assert client.get("/api/v1/conversations").json()["conversations"] == []
        made = client.post("/api/v1/conversations", json={
            "agent_id": "grok", "cwd": str(folder), "title": "in folder",
        })
        assert made.status_code == 201
        assert "cwd" not in made.json()
        conv_id = made.json()["id"]
        page = client.get(f"/c/{conv_id}")
        assert page.status_code == 200
        assert str(folder.resolve()) in page.text


def test_message_btw_and_busy(config):
    with _client(config) as client:
        _auth(client)
        conv_id = client.post("/api/v1/conversations", json={"agent_id": "grok"}).json()["id"]
        service = client.app.state.service
        service._active_turns[conv_id] = _Live()
        try:
            busy = client.post(
                f"/api/v1/conversations/{conv_id}/messages", json={"text": "nope"}
            )
            assert busy.status_code == 409
            assert busy.json()["running"] is True
            # grok headless can queue BTW; force the hosted refusal path.
            service.capabilities_for = lambda _cid, _profile=None: {"can_btw": False}
            refused = client.post(
                f"/api/v1/conversations/{conv_id}/messages",
                json={"text": "side", "btw": True},
            )
            assert refused.status_code == 409
            assert "cannot queue" in refused.json()["error"]
            service.capabilities_for = lambda _cid, _profile=None: {"can_btw": True}
            queued = client.post(
                f"/api/v1/conversations/{conv_id}/messages",
                json={"text": "side question", "btw": "1"},
            )
            assert queued.status_code == 202
            assert queued.json()["message"]["content"] == "side question"
            _wait_idle(client, conv_id)
        finally:
            service._active_turns.pop(conv_id, None)


def test_multipart_multi_megabyte_and_validation(config):
    payload = b"m" * (2 * 1024 * 1024 + 17)
    with _client(config) as client:
        _auth(client)
        conv_id = client.post("/api/v1/conversations", json={"agent_id": "grok"}).json()["id"]
        missing = client.post(
            "/api/v1/conversations/missing/messages",
            data={"text": "x"},
            files=[("files", ("notes.txt", b"hi", "text/plain"))],
        )
        assert missing.status_code == 404
        rejected = client.post(
            f"/api/v1/conversations/{conv_id}/messages",
            data={"text": "no"},
            files=[("files[]", ("evil.exe", b"MZ", "application/octet-stream"))],
        )
        assert rejected.status_code == 400
        assert "not allowed" in rejected.json()["error"]
        sent = client.post(
            f"/api/v1/conversations/{conv_id}/messages",
            data={"text": "see file", "btw": ""},
            files=[("files", ("notes.txt", payload, "text/plain"))],
        )
        assert sent.status_code == 202
        assert "Attached files" in sent.json()["message"]["content"]
        uploads = Path(config.data_dir) / "uploads" / conv_id
        saved = list(uploads.iterdir())
        assert len(saved) == 1
        assert saved[0].read_bytes() == payload
        assert saved[0].name.endswith("_notes.txt")
        _wait_idle(client, conv_id)


def test_before_id_paging_edges(config):
    with _client(config) as client:
        _auth(client)
        conv_id = client.post("/api/v1/conversations", json={"agent_id": "grok"}).json()["id"]
        for text in ("one", "two", "three"):
            assert client.post(
                f"/api/v1/conversations/{conv_id}/messages", json={"text": text}
            ).status_code == 202
            _wait_idle(client, conv_id)
        latest = client.get(f"/api/v1/conversations/{conv_id}/messages").json()
        ids = [m["id"] for m in latest["messages"]]
        assert ids == sorted(ids)
        # Poll gained has_more (additive, shared-UI review #3); False when complete.
        assert latest["has_more"] is False
        last = latest["last_message_id"]
        page = client.get(
            f"/api/v1/conversations/{conv_id}/messages",
            params={"before_id": last, "limit": 2},
        ).json()
        assert [m["id"] for m in page["messages"]] == ids[-3:-1]
        assert page["has_more"] is True
        assert page["messages"][0]["id"] < page["messages"][1]["id"]
        older = client.get(
            f"/api/v1/conversations/{conv_id}/messages",
            params={"before_id": page["messages"][0]["id"], "limit": 50},
        ).json()
        assert older["messages"]
        assert older["messages"][-1]["id"] < page["messages"][0]["id"]
        empty = client.get(
            f"/api/v1/conversations/{conv_id}/messages",
            params={"before_id": ids[0]},
        ).json()
        assert empty["messages"] == []
        assert empty["has_more"] is False
        huge = client.get(
            f"/api/v1/conversations/{conv_id}/messages",
            params={"before_id": last + 100, "limit": 2},
        ).json()
        assert [m["id"] for m in huge["messages"]] == ids[-2:]
        assert huge["has_more"] is True
        assert client.get(
            f"/api/v1/conversations/{conv_id}/messages",
            params={"before_id": last, "limit": 0},
        ).status_code == 400
        assert client.get(
            f"/api/v1/conversations/{conv_id}/messages",
            params={"before_id": last, "limit": 10000},
        ).status_code == 400
        both = client.get(
            f"/api/v1/conversations/{conv_id}/messages",
            params={"before_id": last, "after_id": 1},
        )
        assert both.status_code == 400
        assert client.get(
            "/api/v1/conversations/missing/messages", params={"before_id": 1}
        ).status_code == 404


def test_conversation_management(config):
    with _client(config) as client:
        _auth(client)
        conv_id = client.post(
            "/api/v1/conversations", json={"agent_id": "grok", "title": "start"}
        ).json()["id"]
        assert client.post(
            f"/api/v1/conversations/{conv_id}/rename", json={"title": "   "}
        ).status_code == 400
        renamed = client.post(
            f"/api/v1/conversations/{conv_id}/rename",
            json={"title": "  renamed title  "},
        )
        assert renamed.status_code == 200
        assert renamed.json()["title"] == "renamed title"
        pinned = client.post(f"/api/v1/conversations/{conv_id}/pin")
        assert pinned.json()["pinned"] is True
        assert client.post(f"/api/v1/conversations/{conv_id}/unpin").json()["pinned"] is False
        archived = client.post(f"/api/v1/conversations/{conv_id}/archive")
        assert archived.json()["archived"] is True
        restored = client.post(f"/api/v1/conversations/{conv_id}/unarchive")
        assert restored.json()["archived"] is False
        assert client.post("/api/v1/conversations/missing/pin").status_code == 404
        assert client.delete(f"/api/v1/conversations/{conv_id}").status_code == 204
        assert client.get(f"/api/v1/conversations/{conv_id}").status_code == 404
        gone = client.delete(f"/api/v1/conversations/{conv_id}")
        assert gone.status_code == 404
        assert gone.json()["error"]


def test_idempotency_replay_conflict_and_memory_only(config, tmp_path):
    with _client(config) as client:
        _auth(client)
        crid = "idem-key-1"
        first = client.post("/api/v1/conversations", json={
            "agent_id": "grok", "title": "once", "client_request_id": crid,
        })
        second = client.post("/api/v1/conversations", json={
            "agent_id": "grok", "title": "once", "client_request_id": crid,
        })
        assert first.status_code == second.status_code == 201
        assert first.json()["id"] == second.json()["id"]
        assert len(client.get("/api/v1/conversations").json()["conversations"]) == 1
        clash = client.post("/api/v1/conversations", json={
            "agent_id": "claude", "title": "once", "client_request_id": crid,
        })
        assert clash.status_code == 409
        short = client.post("/api/v1/conversations", json={
            "agent_id": "grok", "client_request_id": "short",
        })
        assert short.status_code == 400
        conv_id = first.json()["id"]
        posted = client.post(
            f"/api/v1/conversations/{conv_id}/messages",
            json={"text": "hello", "client_request_id": "msg-key-01"},
        )
        again = client.post(
            f"/api/v1/conversations/{conv_id}/messages",
            json={"text": "hello", "client_request_id": "msg-key-01"},
        )
        assert posted.status_code == again.status_code == 202
        assert posted.json()["message"]["id"] == again.json()["message"]["id"]
        _wait_idle(client, conv_id)
        roles = [
            m["role"] for m in client.get(
                f"/api/v1/conversations/{conv_id}/messages"
            ).json()["messages"] if m["content"] == "hello" or m["role"] == "user"
        ]
        assert roles.count("user") == 1
    other = tmp_path / "other-data"
    config.data_dir = str(other)
    with _client(config) as fresh:
        _auth(fresh)
        made = fresh.post("/api/v1/conversations", json={
            "agent_id": "grok", "title": "once", "client_request_id": crid,
        })
        assert made.status_code == 201
        assert made.json()["id"] != first.json()["id"]


def test_idempotency_store_is_bounded():
    store = IdempotencyStore(max_entries=2)
    store.put("a", "1", 200, {"n": 1})
    store.put("b", "2", 200, {"n": 2})
    store.put("c", "3", 200, {"n": 3})
    assert store.get("a") is None
    assert store.get("c")[0] == "3"
    assert IDEMPOTENCY_MAX == 256


@pytest.mark.asyncio
async def test_api_stream_events_in_order_and_heartbeat(config, monkeypatch):
    """Events come from the shared generator the hosted route also uses.

    A publisher task runs while the generator is awaited, so the test does
    not depend on the HTTP client interleaving a blocked stream.
    """
    monkeypatch.setattr(chat_shared, "SSE_HEARTBEAT_S", 0.05)
    app = create_app(config)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://bridge") as client:
            assert (await client.post("/auth", data={"token": TOKEN})).status_code in (200, 303)
            made = await client.post("/api/v1/conversations", json={"agent_id": "grok"})
            conv_id = made.json()["id"]
            missing = await client.get("/api/v1/conversations/missing/stream")
            assert missing.status_code == 404
            assert missing.headers["content-type"].startswith("application/json")
            idle = await client.get(f"/api/v1/conversations/{conv_id}/stream")
            assert idle.status_code == 200
            assert "text/event-stream" in idle.headers["content-type"]
            assert "event: done" in idle.text
        service = app.state.service
        service._active_turns[conv_id] = _Live()

        async def publish_chunks():
            await asyncio.sleep(0.01)
            service.events.publish(conv_id, "chunk", "alpha")
            service.events.publish(conv_id, "chunk", "beta\nline")
            service.events.publish(conv_id, "done", "")

        async def publish_done_after_heartbeat():
            await asyncio.sleep(0.2)
            service.events.publish(conv_id, "done", "")

        try:
            publisher = asyncio.create_task(publish_chunks())
            parts = [piece async for piece in chat_shared.iter_turn_sse(service, conv_id)]
            await publisher
            text = "".join(parts)
            assert text.index('data: "alpha"') < text.index("beta\\nline") < text.index("event: done")
            assert json.loads(text.split("data: ", 2)[1].split("\n", 1)[0]) == "alpha"

            service._active_turns[conv_id] = _Live()
            stopper = asyncio.create_task(publish_done_after_heartbeat())
            beat_parts = [piece async for piece in chat_shared.iter_turn_sse(service, conv_id)]
            await stopper
            beat = "".join(beat_parts)
            assert beat.index(": heartbeat") < beat.index("event: done")
        finally:
            service._active_turns.pop(conv_id, None)


def test_hosted_stream_still_emits_done(config):
    with _client(config) as client:
        _auth(client)
        resp = client.get("/c/does-not-exist/stream")
        assert resp.status_code == 200
        assert "event: done" in resp.text
        assert "text/event-stream" in resp.headers["content-type"]
