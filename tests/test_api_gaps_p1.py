"""P1 headless gaps G7–G12. Hosted routes stay on the shared helpers."""

from __future__ import annotations

import asyncio
import json
import re
import time
from datetime import datetime, timezone

from fastapi.testclient import TestClient

from agent_bridge.models import Channel
from agent_bridge.session_index import ExternalSession
from agent_bridge.store import ConversationStore
from agent_bridge.web import routes
from agent_bridge.web import surface_shared
from agent_bridge.web.app import create_app
from agent_bridge.web.markup import context_fill_view, usage_meta

TOKEN = "test-token"
_NEW_ROUTES = (
    ("GET", "/api/v1/conversations/x/messages/1/events"),
    ("GET", "/api/v1/conversations/x/runtime"),
    ("GET", "/api/v1/search/chats"),
    ("GET", "/api/v1/search/chats?q="),
    ("GET", "/api/v1/agents/grok/sessions"),
    ("POST", "/api/v1/agents/grok/sessions/sid/resume"),
    ("GET", "/api/v1/conversations/x/export"),
    ("GET", "/api/v1/conversations/x/export?format=json"),
    ("GET", "/api/v1/snippets"),
    ("POST", "/api/v1/snippets"),
    ("GET", "/api/v1/snippets/abc"),
    ("PATCH", "/api/v1/snippets/abc"),
    ("DELETE", "/api/v1/snippets/abc"),
)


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


class _Frozen(datetime):
    @classmethod
    def now(cls, tz=None):
        return datetime(2026, 10, 9, 3, 4, 5, tzinfo=timezone.utc)


class _FakeAdapter:
    def __init__(self, sessions):
        self._sessions = sessions

    def list_sessions(self, profile, limit=20):
        return self._sessions[:limit]


def _ext(sid="abc123def456", **kw):
    defaults = dict(
        kind="grok", session_id=sid, cwd="/proj", preview="fix the tests",
        updated_at="2026-07-29T03:00:00Z", turns=4,
    )
    defaults.update(kw)
    return ExternalSession(**defaults)


def test_p1_routes_require_auth(config):
    with _client(config) as client:
        for method, path in _NEW_ROUTES:
            response = client.request(method, path)
            assert response.status_code == 401, path
            assert response.json()["error"] == "authentication required"


def test_events_match_hosted_and_reject_unknown(config):
    with _client(config) as client:
        _auth(client)
        made = client.post("/api/v1/conversations", json={"agent_id": "grok"})
        conv_id = made.json()["id"]
        sent = client.post(
            f"/api/v1/conversations/{conv_id}/messages", json={"text": "hello events"}
        )
        assert sent.status_code == 202
        _wait_idle(client, conv_id)
        page = client.get(f"/c/{conv_id}").text
        match = re.search(
            rf'/c/{re.escape(conv_id)}/messages/(\d+)/events', page
        )
        assert match, page
        msg_id = match.group(1)
        hosted = client.get(f"/c/{conv_id}/messages/{msg_id}/events")
        assert hosted.status_code == 200
        body = client.get(
            f"/api/v1/conversations/{conv_id}/messages/{msg_id}/events"
        )
        assert body.status_code == 200
        assert isinstance(body.json(), list)
        for event in body.json():
            assert event["summary"] in hosted.text

        other = client.post("/api/v1/conversations", json={"agent_id": "grok"}).json()["id"]
        crossed = client.get(
            f"/api/v1/conversations/{other}/messages/{msg_id}/events"
        )
        assert crossed.status_code == 404
        assert crossed.json()["error"] == "no events for this message"
        missing = client.get("/api/v1/conversations/missing/messages/1/events")
        assert missing.status_code == 404
        assert missing.json()["error"] == "conversation not found"
        bad = client.get(
            f"/api/v1/conversations/{conv_id}/messages/not-a-number/events"
        )
        assert bad.status_code == 400
        assert bad.json()["error"] == "invalid message id"
        hosted_missing = client.get(f"/c/{conv_id}/messages/999999/events")
        assert hosted_missing.status_code == 404
        assert "No events for this message" in hosted_missing.text


def test_runtime_view_uses_hosted_turn_runtime_and_bubble_fill(config):
    usage = {
        "usage_source": "cli",
        "model_id": "grok-4.5",
        "context_used_tokens": 50,
        "context_tokens": 200,
        "input_tokens": 10,
        "output_tokens": 1200,
    }

    async def seed() -> str:
        store = ConversationStore(config.db_path)
        await store.init()
        conv = await store.create_conversation(
            "grok", Channel.WEB.value, "fill check"
        )
        await store.add_message(
            conv.id, "agent", "reported",
            usage_json=json.dumps(usage),
        )
        await store.close()
        return conv.id

    conv_id = asyncio.run(seed())
    config.agents[0].warm = True
    with _client(config) as client:
        _auth(client)
        page = client.get(f"/c/{conv_id}").text
        assert "grok-4.5" in page
        assert "25% ctx" in page
        assert "cold, starts on next message" in page
        view = client.get(f"/api/v1/conversations/{conv_id}/runtime").json()
        assert view["model"] == "grok-4.5"
        assert view["warm"] is True
        assert view["warm_hot"] is False
        assert view["warm_state"] == "cold"
        assert view["context_fill"]["fill_pct"] == 25
        assert view["context_fill"]["context_used_tokens"] == 50
        assert view["context_fill"]["over_capacity"] is False
        assert view["turn"] == client.get(f"/c/{conv_id}/turn").json()
        assert view["runtime"] == client.get(f"/c/{conv_id}/runtime").json()
        service = client.app.state.service
        service.is_warm = lambda _cid: True
        hot_page = client.get(f"/c/{conv_id}").text
        hot = client.get(f"/api/v1/conversations/{conv_id}/runtime").json()
        assert "process live" in hot_page
        assert hot["warm_state"] == "hot"
        assert hot["warm_hot"] is True
        missing = client.get("/api/v1/conversations/missing/runtime")
        assert missing.status_code == 404
        assert missing.json()["error"] == "conversation not found"


def test_context_fill_over_capacity_matches_bubble():
    raw = {
        "usage_source": "cli",
        "input_tokens": 300,
        "context_tokens": 100,
        "output_tokens": 4,
        "model_id": "grok-4.5",
    }
    view = context_fill_view(raw)
    assert view["fill_pct"] is None
    assert view["over_capacity"] is True
    assert "ctx n/a" in str(usage_meta(json.dumps(raw)))


def test_search_edges_and_same_rows_as_hosted(config):
    with _client(config) as client:
        _auth(client)
        first = client.post(
            "/api/v1/conversations", json={"agent_id": "grok", "title": "ノート α"}
        ).json()["id"]
        second = client.post(
            "/api/v1/conversations", json={"agent_id": "grok", "title": "Grocery"}
        ).json()["id"]
        client.post(
            f"/api/v1/conversations/{second}/messages",
            json={"text": "ξ-token-unique in the body"},
        )
        _wait_idle(client, second)

        blank = client.get("/api/v1/search/chats", params={"q": "   "})
        assert blank.status_code == 200
        assert blank.json()["q"] == ""
        ids = {row["id"] for row in blank.json()["results"]}
        assert first in ids and second in ids
        hosted_all = client.get("/search/chats").text
        assert f"/c/{first}" in hosted_all
        assert f"/c/{second}" in hosted_all

        uni = client.get("/api/v1/search/chats", params={"q": "ノート"}).json()
        assert [row["id"] for row in uni["results"]] == [first]
        assert "ノート" in uni["results"][0]["snippet"]
        hosted_uni = client.get("/search/chats", params={"q": "ノート"}).text
        assert f"/c/{first}" in hosted_uni
        assert f"/c/{second}" not in hosted_uni

        body_hit = client.get("/api/v1/search/chats", params={"q": "ξ-token-unique"}).json()
        assert [row["id"] for row in body_hit["results"]] == [second]
        assert "ξ-token-unique" in body_hit["results"][0]["snippet"]
        assert body_hit["results"][0]["title"] == "Grocery"

        none = client.get("/api/v1/search/chats", params={"q": "no-such-chat-zz"}).json()
        assert none["results"] == []
        bad = client.get("/api/v1/search/chats", params={"limit": "0"})
        assert bad.status_code == 400
        assert bad.json()["error"] == "invalid limit"
        assert client.get("/api/v1/search/chats", params={"limit": "nope"}).status_code == 400

        client.post(f"/api/v1/conversations/{first}/archive")
        archived = client.get("/api/v1/search/chats", params={"q": "ノート"}).json()
        assert archived["results"] == []
        assert f"/c/{first}" not in client.get("/search/chats", params={"q": "ノート"}).text

        third = client.post(
            "/api/v1/conversations", json={"agent_id": "grok", "title": "Third"}
        ).json()["id"]
        original = routes.CONV_PAGE
        try:
            routes.CONV_PAGE = 1
            capped = client.get(
                "/api/v1/search/chats", params={"q": "", "limit": "50"}
            ).json()
            assert [row["id"] for row in capped["results"]] == [third]
            hosted_cap = client.get("/search/chats").text
            assert f"/c/{third}" in hosted_cap
            assert f"/c/{second}" not in hosted_cap
        finally:
            routes.CONV_PAGE = original


def test_sessions_list_and_resume_idempotent(config):
    with _client(config) as client:
        _auth(client)
        client.app.state.session_adapters = {
            "grok": _FakeAdapter([
                _ext(), _ext(sid="zzz", preview="other", active_recently=True),
            ])
        }
        listed = client.get("/api/v1/agents/grok/sessions")
        assert listed.status_code == 200
        rows = listed.json()["sessions"]
        assert rows[0]["session_id"] == "abc123def456"
        assert rows[0]["preview"] == "fix the tests"
        assert rows[0]["attached_conv_id"] == ""
        assert rows[1]["active_recently"] is True
        hosted = client.get("/agents/grok/sessions").text
        assert "fix the tests" in hosted
        assert 'name="session_id" value="abc123def456"' in hosted
        assert "may be open in a TUI" in hosted
        assert client.get("/agents/ghost/sessions").text == ""
        unknown = client.get("/api/v1/agents/ghost/sessions")
        assert unknown.status_code == 404
        assert unknown.json()["error"] == "unknown agent"

        crid = "resume-key-01"
        made = client.post(
            "/api/v1/agents/grok/sessions/cafe1234beef/resume",
            json={"title": "from the phone", "client_request_id": crid},
        )
        assert made.status_code == 201
        conv_id = made.json()["id"]
        assert made.json()["title"] == "from the phone"
        again = client.post(
            "/api/v1/agents/grok/sessions/cafe1234beef/resume",
            json={"title": "from the phone", "client_request_id": crid},
        )
        assert again.status_code == 201
        assert again.json()["id"] == conv_id
        clash = client.post(
            "/api/v1/agents/grok/sessions/cafe1234beef/resume",
            json={"title": "different", "client_request_id": crid},
        )
        assert clash.status_code == 409
        assert "client_request_id" in clash.json()["error"]
        reopen = client.post("/api/v1/agents/grok/sessions/cafe1234beef/resume", json={})
        assert reopen.status_code == 200
        assert reopen.json()["id"] == conv_id
        chats = client.get("/api/v1/conversations").json()["conversations"]
        assert [row["id"] for row in chats if row["id"] == conv_id] == [conv_id]
        bad_agent = client.post("/api/v1/agents/ghost/sessions/cafe1234beef/resume", json={})
        assert bad_agent.status_code == 400
        assert "Unknown agent" in bad_agent.json()["error"]
        blank = client.post("/api/v1/agents/grok/sessions/%20%20/resume", json={})
        assert blank.status_code == 400
        assert "session_id" in blank.json()["error"]
        short = client.post(
            "/api/v1/agents/grok/sessions/cafe1234beef/resume",
            json={"client_request_id": "short"},
        )
        assert short.status_code == 400
        assert short.json()["error"] == "invalid client_request_id"


def test_export_formats_match_hosted_markdown(config, monkeypatch):
    monkeypatch.setattr(surface_shared, "datetime", _Frozen)
    with _client(config) as client:
        _auth(client)
        conv_id = client.post(
            "/api/v1/conversations", json={"agent_id": "grok", "title": "Export me"}
        ).json()["id"]
        client.post(
            f"/api/v1/conversations/{conv_id}/messages",
            json={"text": "hello grok for export"},
        )
        _wait_idle(client, conv_id)
        hosted = client.get(f"/c/{conv_id}/export")
        api_md = client.get(f"/api/v1/conversations/{conv_id}/export", params={"format": "md"})
        assert hosted.status_code == 200
        assert hosted.text == api_md.text
        assert api_md.headers["content-type"] == "text/markdown; charset=utf-8"
        assert api_md.headers["content-disposition"] == (
            f'attachment; filename="agent-bridge-{conv_id}.md"'
        )
        assert "hello grok for export" in api_md.text
        assert "**user** ·" in api_md.text
        api_json = client.get(
            f"/api/v1/conversations/{conv_id}/export", params={"format": "JSON"}
        )
        assert api_json.headers["content-type"] == "application/json; charset=utf-8"
        assert api_json.headers["content-disposition"] == (
            f'attachment; filename="agent-bridge-{conv_id}.json"'
        )
        doc = json.loads(api_json.text)
        assert doc["title"] == "Export me"
        assert doc["exported_at"] == "2026-10-09T03:04:05Z"
        assert any(row["content"] == "hello grok for export" for row in doc["messages"])
        assert "hello grok for export" in api_md.text
        bad = client.get(f"/api/v1/conversations/{conv_id}/export", params={"format": "xml"})
        assert bad.status_code == 400
        assert bad.json()["error"] == "format must be md or json"
        missing = client.get("/api/v1/conversations/missing/export")
        assert missing.status_code == 404
        assert missing.json()["error"] == "conversation not found"
        assert client.get("/c/missing/export", follow_redirects=False).status_code == 303


def test_snippets_crud_idempotent_and_old_route_unchanged(config):
    with _client(config) as client:
        _auth(client)
        assert client.get("/api/v1/snippets").json() == {"templates": [], "bits": []}
        crid = "snippet-key-01"
        payload = {
            "kind": "templates",
            "name": "Code review",
            "text": "Review this",
            "client_request_id": crid,
        }
        made = client.post("/api/v1/snippets", json=payload)
        assert made.status_code == 201
        snippet_id = made.json()["id"]
        assert made.json()["kind"] == "templates"
        again = client.post("/api/v1/snippets", json=payload)
        assert again.status_code == 201
        assert again.json()["id"] == snippet_id
        clash = client.post("/api/v1/snippets", json={**payload, "text": "other"})
        assert clash.status_code == 409
        old = client.get("/api/snippets").json()
        assert old["templates"] == client.get("/api/v1/snippets").json()["templates"]
        assert len(old["templates"]) == 1
        assert "kind" not in old["templates"][0]

        legacy = client.post(
            "/api/snippets",
            json={"kind": "bits", "name": "Old", "text": "from the phone"},
        )
        assert legacy.status_code == 200
        legacy_id = legacy.json()["id"]
        got = client.get(f"/api/v1/snippets/{legacy_id}")
        assert got.status_code == 200
        assert got.json()["kind"] == "bits"
        assert got.json()["text"] == "from the phone"

        patched = client.patch(
            f"/api/v1/snippets/{snippet_id}",
            json={"text": "Review again", "rev": 1},
        )
        assert patched.status_code == 200
        assert patched.json()["rev"] == 2
        assert patched.json()["name"] == "Code review"
        conflict = client.patch(
            f"/api/v1/snippets/{snippet_id}",
            json={"text": "stale", "rev": 1},
        )
        assert conflict.status_code == 409
        assert conflict.json()["current"]["rev"] == 2
        empty = client.post("/api/v1/snippets", json={"kind": "bits", "text": "  "})
        assert empty.status_code == 400
        assert "empty" in empty.json()["error"]
        removed = client.delete(f"/api/v1/snippets/{snippet_id}")
        assert removed.status_code == 200
        assert removed.json() == {"ok": True}
        gone = client.get(f"/api/v1/snippets/{snippet_id}")
        assert gone.status_code == 404
        assert gone.json()["error"] == "not found"
        assert client.delete(f"/api/v1/snippets/{snippet_id}").status_code == 404
        assert all(
            row["id"] != snippet_id
            for row in client.get("/api/snippets").json()["templates"]
        )

        path = client.app.state.config.data_dir + "/snippets.json"
        # Two kinds may share an id. The v1 id route must not guess.
        shared = {
            "templates": [{"id": "same0001", "name": "T", "text": "tee", "rev": 1}],
            "bits": [{"id": "same0001", "name": "B", "text": "bee", "rev": 1}],
        }
        # Drop the in-memory store so the next read sees this file.
        if hasattr(client.app.state, "snippets"):
            delattr(client.app.state, "snippets")
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(shared, handle)
        ambiguous = client.get("/api/v1/snippets/same0001")
        assert ambiguous.status_code == 409
        assert ambiguous.json()["error"] == "snippet id is not unique"
        chosen = client.patch(
            "/api/v1/snippets/same0001",
            json={"kind": "bits", "text": "bee two", "rev": 1},
        )
        assert chosen.status_code == 200
        assert chosen.json()["kind"] == "bits"
        assert chosen.json()["text"] == "bee two"
        assert client.get("/api/snippets").json()["templates"][0]["text"] == "tee"
