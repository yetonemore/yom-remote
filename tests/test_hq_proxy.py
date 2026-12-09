"""Tests for HQ proxy routes and capability flags (JOB 353 / HQ-PHONE-CONTRACT.md)."""

from __future__ import annotations

import http.server
import json
import socket
import threading
import time
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi.testclient import TestClient

from agent_bridge.config import BridgeConfig
from agent_bridge.hermes_hq import HermesHqClient
from agent_bridge.web.app import create_app

FAKE_TOKEN = "yombot-secret-token"


class FakeYomBotHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass  # quiet test output

    def do_GET(self):
        auth = self.headers.get("Authorization", "")
        parsed = urlparse(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query)

        self.server.received_requests.append({
            "method": "GET",
            "path": path,
            "query": qs,
            "auth": auth,
            "headers": dict(self.headers),
        })

        if path == "/api/v1/hq/seats":
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            data = {
                "default_seat": "coordinator",
                "seats": [
                    {
                        "id": "coordinator",
                        "name": "Coordinator",
                        "role": "Chief of Staff",
                        "chat_path": "/c/afe22aec204b",
                        "state": "idle",
                        "last_activity": "2026-11-07T14:29:16Z",
                        "open_tasks": 0,
                    },
                    {
                        "id": "planner",
                        "name": "Planner",
                        "role": "Security Officer",
                        "chat_path": "/c/b1234567890a",
                        "state": "working",
                        "last_activity": "2026-11-07T14:30:00Z",
                        "open_tasks": 1,
                    },
                    {
                        "id": "maintainer",
                        "name": "Maintainer",
                        "role": "Butler",
                        "chat_path": None,
                        "state": "idle",
                        "last_activity": "2026-11-07T12:00:00Z",
                        "open_tasks": 0,
                    },
                ],
            }
            self.wfile.write(json.dumps(data).encode("utf-8"))
            return

        if path == "/api/v1/hq/room":
            since = qs.get("since", [None])[0]
            messages = [
                {
                    "id": "m1",
                    "round_id": "r1",
                    "from": "owner",
                    "to": ["all"],
                    "text": "What is status?",
                    "ts": "2026-11-07T14:00:00Z",
                    "kind": "message",
                },
                {
                    "id": "m2",
                    "round_id": "r1",
                    "from": "maintainer",
                    "to": ["engineer"],
                    "text": "Pumps are quiet.",
                    "ts": "2026-11-07T14:01:00Z",
                    "kind": "message",
                },
                {
                    "id": "m3",
                    "round_id": "r1",
                    "from": "summary",
                    "to": ["all"],
                    "text": "Status is green across all seats.",
                    "ts": "2026-11-07T14:02:00Z",
                    "kind": "summary",
                },
            ]
            if since:
                found = next((i for i, m in enumerate(messages) if m["id"] == since), None)
                if found is None:
                    self.send_response(404)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(json.dumps({
                        "ok": False,
                        "error": "message not found",
                        "type": "not_found",
                    }).encode("utf-8"))
                    return
                messages = messages[found + 1:]
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"messages": messages}).encode("utf-8"))
            return

        if path == "/api/v1/hq/room/events":
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            msg = {
                "id": "m4",
                "round_id": "r2",
                "from": "coordinator",
                "to": ["all"],
                "text": "Live event message",
                "ts": "2026-11-07T14:05:00Z",
                "kind": "message",
            }
            payload = f"data: {json.dumps(msg)}\n\n".encode("utf-8")
            self.wfile.write(payload)
            self.wfile.flush()
            hold = float(getattr(self.server, "hold_sse", 0) or 0)
            if hold:
                time.sleep(hold)
            return

        self.send_response(404)
        self.end_headers()

    def do_POST(self):
        auth = self.headers.get("Authorization", "")
        parsed = urlparse(self.path)
        path = parsed.path
        length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(length).decode("utf-8") if length else ""
        parsed_body = json.loads(body) if body else {}

        self.server.received_requests.append({
            "method": "POST",
            "path": path,
            "body": parsed_body,
            "auth": auth,
            "headers": dict(self.headers),
        })

        if path == "/api/v1/hq/room":
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            resp = {"round_id": "yb-round-1234", "message_id": "msg-5678"}
            self.wfile.write(json.dumps(resp).encode("utf-8"))
            return

        self.send_response(404)
        self.end_headers()


class FakeYomBotServer:
    def __init__(self):
        self.server = http.server.HTTPServer(("127.0.0.1", 0), FakeYomBotHandler)
        self.server.received_requests = []
        self.port = self.server.server_port
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def fake_yombot():
    server = FakeYomBotServer()
    try:
        yield server
    finally:
        server.close()


def test_hq_disabled_by_default(config):
    cfg = BridgeConfig()
    assert cfg.hq_enabled is False


def test_hq_disabled_returns_404(config):
    config.hq_enabled = False
    with TestClient(create_app(config, skip_auth=True)) as client:
        r1 = client.get("/hq/api/seats")
        assert r1.status_code == 404
        assert r1.json() == {"error": "HQ disabled"}

        r2 = client.get("/hq/api/room")
        assert r2.status_code == 404

        r3 = client.post("/hq/api/room", json={"text": "hi", "to": ["all"]})
        assert r3.status_code == 404

        r4 = client.get("/hq/api/room/events")
        assert r4.status_code == 404

        # Meta capabilities should not have "hq"
        meta = client.get("/api/v1/meta").json()
        assert "hq" not in meta["capabilities"]
        assert meta["hq_enabled"] is False


def test_hq_enabled_capabilities(config):
    config.hq_enabled = True
    with TestClient(create_app(config, skip_auth=True)) as client:
        meta = client.get("/api/v1/meta").json()
        assert "hq" in meta["capabilities"]
        assert meta["hq_enabled"] is True


def test_proxy_seats_success(config, fake_yombot):
    config.hq_enabled = True
    config.hermes_hq_base_url = fake_yombot.base_url
    config.hermes_hq_token = FAKE_TOKEN

    with TestClient(create_app(config, skip_auth=True)) as client:
        resp = client.get("/hq/api/seats")
        assert resp.status_code == 200
        data = resp.json()
        assert data["default_seat"] == "coordinator"
        assert len(data["seats"]) == 3
        assert data["seats"][0]["id"] == "coordinator"

        # Check request sent to fake YOMBot
        assert len(fake_yombot.server.received_requests) == 1
        req = fake_yombot.server.received_requests[0]
        assert req["method"] == "GET"
        assert req["path"] == "/api/v1/hq/seats"
        assert req["auth"] == f"Bearer {FAKE_TOKEN}"

        # Never leak token to browser
        assert FAKE_TOKEN not in resp.text


def test_proxy_room_get_and_post(config, fake_yombot):
    config.hq_enabled = True
    config.hermes_hq_base_url = fake_yombot.base_url
    config.hermes_hq_token = FAKE_TOKEN

    with TestClient(create_app(config, skip_auth=True)) as client:
        # GET room
        resp = client.get("/hq/api/room?since=m1")
        assert resp.status_code == 200
        body = resp.json()
        assert list(body) == ["messages"]
        msgs = body["messages"]
        assert len(msgs) == 2
        assert msgs[0]["id"] == "m2"
        assert msgs[0]["from"] == "maintainer"
        assert msgs[1]["kind"] == "summary"

        req_get = fake_yombot.server.received_requests[-1]
        assert req_get["path"] == "/api/v1/hq/room"
        assert req_get["query"]["since"] == ["m1"]
        assert req_get["auth"] == f"Bearer {FAKE_TOKEN}"

        # POST room
        post_resp = client.post("/hq/api/room", json={"text": "Plan update?", "to": ["coordinator", "planner"]})
        assert post_resp.status_code == 200
        body = post_resp.json()
        assert body == {"round_id": "yb-round-1234", "message_id": "msg-5678"}
        assert "ok" not in body

        req_post = fake_yombot.server.received_requests[-1]
        assert req_post["path"] == "/api/v1/hq/room"
        assert req_post["body"]["text"] == "Plan update?"
        assert req_post["body"]["to"] == ["coordinator", "planner"]
        assert req_post["auth"] == f"Bearer {FAKE_TOKEN}"


def test_proxy_events_stream(config, fake_yombot):
    config.hq_enabled = True
    config.hermes_hq_base_url = fake_yombot.base_url
    config.hermes_hq_token = FAKE_TOKEN

    with TestClient(create_app(config, skip_auth=True)) as client:
        with client.stream("GET", "/hq/api/room/events") as response:
            assert response.status_code == 200
            assert "text/event-stream" in response.headers["Content-Type"]
            lines = [line for line in response.iter_lines() if line]
            assert any("Live event message" in l for l in lines)


def test_proxy_events_are_not_buffered(config, fake_yombot):
    """A short SSE event must arrive before the upstream closes.

    resp.read(n) blocks until n bytes or EOF, which holds the phone's
    EventSource open so the 5s poll never starts.
    """
    config.hq_enabled = True
    config.hermes_hq_base_url = fake_yombot.base_url
    config.hermes_hq_token = FAKE_TOKEN
    fake_yombot.server.hold_sse = 1.2

    with TestClient(create_app(config, skip_auth=True)) as client:
        started = time.monotonic()
        seen = None
        with client.stream("GET", "/hq/api/room/events") as response:
            assert response.status_code == 200
            got = b""
            for chunk in response.iter_bytes():
                got += chunk
                if b"Live event message" in got:
                    seen = time.monotonic() - started
                    break
    assert seen is not None and seen < 0.6, seen


def test_proxy_unreachable_home_returns_502(config):
    config.hq_enabled = True
    # Pick a port that is closed
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        closed_port = s.getsockname()[1]
    config.hermes_hq_base_url = f"http://127.0.0.1:{closed_port}"

    with TestClient(create_app(config, skip_auth=True)) as client:
        r1 = client.get("/hq/api/seats")
        assert r1.status_code == 502
        assert "unreachable" in r1.json()["error"].lower()

        r2 = client.get("/hq/api/room")
        assert r2.status_code == 502
        assert "unreachable" in r2.json()["error"].lower()

        r3 = client.post("/hq/api/room", json={"text": "hello", "to": ["all"]})
        assert r3.status_code == 502
        assert "unreachable" in r3.json()["error"].lower()

        r4 = client.get("/hq/api/room/events")
        assert r4.status_code == 502
        assert "unreachable" in r4.json()["error"].lower()


def test_room_response_matches_the_home(config, fake_yombot):
    """GET is {"messages":[...]} with phone ids. POST is not wrapped in ok.

    An unknown since id is 404, the same as YOMBot's list_messages.
    """
    config.hq_enabled = True
    config.hermes_hq_base_url = fake_yombot.base_url
    config.hermes_hq_token = FAKE_TOKEN

    with TestClient(create_app(config, skip_auth=True)) as client:
        listed = client.get("/hq/api/room")
        assert listed.status_code == 200
        body = listed.json()
        assert list(body) == ["messages"]
        by_from = {row["from"]: row for row in body["messages"]}
        assert by_from["maintainer"]["to"] == ["engineer"]
        assert by_from["maintainer"]["kind"] == "message"
        assert by_from["maintainer"]["round_id"] == "r1"
        assert by_from["summary"]["kind"] == "summary"
        assert "custodian" not in by_from
        assert "chief_engineer" not in by_from

        missing = client.get("/hq/api/room?since=not-a-message")
        assert missing.status_code == 404

        posted = client.post("/hq/api/room", json={"text": "Check the pumps", "to": ["maintainer", "engineer"]})
        assert posted.status_code == 200
        assert posted.json() == {"round_id": "yb-round-1234", "message_id": "msg-5678"}
        assert "ok" not in posted.json()


def test_hq_paths_open_the_app(config):
    """GET /hq and GET /hq/room open the phone app. Same gate as /."""
    with TestClient(create_app(config)) as client:
        home = client.get("/", follow_redirects=False)
        hq = client.get("/hq", follow_redirects=False)
        room = client.get("/hq/room", follow_redirects=False)
        assert home.status_code == 200
        assert hq.status_code == home.status_code
        assert room.status_code == home.status_code
        assert "Enter access token" in home.text
        assert "Enter access token" in hq.text
        assert "Enter access token" in room.text
        assert 'id="app"' not in hq.text
        assert 'id="app"' not in room.text

    with TestClient(create_app(config, skip_auth=True)) as client:
        hq = client.get("/hq", follow_redirects=False)
        room = client.get("/hq/room", follow_redirects=False)
        assert hq.status_code == 302
        assert room.status_code == 302
        assert hq.headers["location"] == "/app/#hq"
        assert room.headers["location"] == "/app/#hq/room"
