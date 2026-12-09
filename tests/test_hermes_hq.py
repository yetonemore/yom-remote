"""P4 read-only Hermes HQ kanban: loopback only, YOMR auth, no iframe."""

from __future__ import annotations

from urllib.error import URLError

import pytest
from fastapi.testclient import TestClient

from agent_bridge.config import BridgeConfig
from agent_bridge.hermes_hq import (
    HermesHqClient,
    HermesHqError,
    assert_loopback_base,
)
from agent_bridge.web.app import create_app

TOKEN = "test-token"


def test_loopback_base_accepts_localhost_variants():
    assert assert_loopback_base("http://127.0.0.1:9119/") == "http://127.0.0.1:9119"
    assert assert_loopback_base("http://localhost:9119") == "http://localhost:9119"
    assert assert_loopback_base("http://[::1]:9119") == "http://[::1]:9119"


def test_loopback_base_rejects_lan_and_public():
    with pytest.raises(HermesHqError, match="loopback"):
        assert_loopback_base("http://127.0.0.3:9119")
    with pytest.raises(HermesHqError, match="loopback"):
        assert_loopback_base("http://0.0.0.0:9119")
    with pytest.raises(HermesHqError, match="loopback"):
        assert_loopback_base("https://kanban.example.com")


def _board_payload():
    return {
        "columns": [
            {
                "name": "todo",
                "tasks": [
                    {
                        "id": "t1",
                        "title": "Ship Coordinator",
                        "status": "todo",
                        "assignee": "coordinator",
                    }
                ],
            },
            {"name": "in_progress", "tasks": []},
        ]
    }


def test_list_board_maps_plugin_columns():
    def opener(method, url, headers):
        assert method == "GET"
        assert url == "http://127.0.0.1:9119/api/plugins/kanban/board"
        return 200, _board_payload()

    client = HermesHqClient(base_url="http://127.0.0.1:9119", opener=opener)
    out = client.list_board()
    assert out["ok"] is True
    assert out["available"] is True
    assert out["columns"][0]["tasks"][0]["title"] == "Ship Coordinator"
    assert out["columns"][0]["tasks"][0]["id"] == "t1"


def test_list_board_unavailable_is_honest():
    def opener(method, url, headers):
        raise URLError("connection refused")

    client = HermesHqClient(opener=opener)
    out = client.list_board()
    assert out["ok"] is False
    assert out["available"] is False
    assert "unavailable" in out["error"].lower()


def test_get_task_maps_card():
    def opener(method, url, headers):
        assert url.endswith("/api/plugins/kanban/tasks/t1")
        return 200, {
            "task": {
                "id": "t1",
                "title": "Ship Coordinator",
                "status": "todo",
                "assignee": "coordinator",
                "description": "Bind session without fork.",
            },
            "comments": [{"author": "operator", "body": "go"}],
        }

    out = HermesHqClient(opener=opener).get_task("t1")
    assert out["ok"] is True
    assert out["task"]["title"] == "Ship Coordinator"
    assert out["comments"][0]["body"] == "go"


def test_kanban_page_requires_auth(config):
    with TestClient(create_app(config)) as client:
        anon = client.get("/hq/kanban")
        assert "Ship Coordinator" not in anon.text
        api = client.get("/api/v1/hq/kanban")
        assert api.status_code == 401


def test_kanban_page_renders_titles_from_loopback_client(config):
    def opener(method, url, headers):
        if url.endswith("/board"):
            return 200, _board_payload()
        raise AssertionError(url)

    with TestClient(create_app(config, skip_auth=True)) as client:
        client.app.state.hermes_hq = HermesHqClient(opener=opener)
        page = client.get("/hq/kanban")
        assert page.status_code == 200
        assert "Ship Coordinator" in page.text
        assert "<iframe" not in page.text.lower()
        api = client.get("/api/v1/hq/kanban")
        assert api.status_code == 200
        body = api.json()
        assert body["available"] is True
        assert body["columns"][0]["tasks"][0]["id"] == "t1"


def test_kanban_task_page_and_json(config):
    def opener(method, url, headers):
        if url.endswith("/tasks/t1"):
            return 200, {
                "task": {
                    "id": "t1",
                    "title": "Ship Coordinator",
                    "status": "todo",
                    "assignee": "coordinator",
                    "description": "Bind session without fork.",
                },
                "comments": [],
            }
        raise AssertionError(url)

    with TestClient(create_app(config, skip_auth=True)) as client:
        client.app.state.hermes_hq = HermesHqClient(opener=opener)
        page = client.get("/hq/kanban/t1")
        assert page.status_code == 200
        assert "Bind session without fork." in page.text
        api = client.get("/api/v1/hq/kanban/t1")
        assert api.json()["task"]["id"] == "t1"


def test_constructor_rejects_non_loopback():
    with pytest.raises(HermesHqError):
        HermesHqClient(base_url="http://8.8.8.8:9119")
