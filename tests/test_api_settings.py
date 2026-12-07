"""G13: GET/PATCH /api/v1/settings. Hosted POST /settings/machine-name stays."""

from __future__ import annotations

from fastapi.testclient import TestClient

from agent_bridge.settings_store import get_machine_name, set_machine_name
from agent_bridge.web.api import API_REVISION
from agent_bridge.web.app import create_app

TOKEN = "test-token"


def _client(config) -> TestClient:
    return TestClient(create_app(config))


def _auth(client: TestClient) -> None:
    assert client.post("/auth", data={"token": TOKEN}).status_code in (200, 303)


def test_settings_requires_auth(config):
    with _client(config) as client:
        denied_get = client.get("/api/v1/settings")
        denied_patch = client.patch(
            "/api/v1/settings", json={"machine_name": "Server"}
        )
        assert denied_get.status_code == 401
        assert denied_patch.status_code == 401
        assert "error" in denied_get.json()
        assert "error" in denied_patch.json()
        assert get_machine_name(config.data_dir) == ""


def test_get_patch_clear_and_machine_card(config):
    with _client(config) as client:
        _auth(client)
        fallback = config.display_name
        assert fallback
        initial = client.get("/api/v1/settings")
        assert initial.status_code == 200
        assert initial.json() == {
            "machine_name": "",
            "display_name": fallback,
            "editable": ["machine_name"],
        }
        assert client.get("/api/v1/machine").json()["name"] == fallback
        meta = client.get("/api/v1/meta").json()
        assert meta["api_revision"] == API_REVISION == 3
        assert "settings" in meta["capabilities"]

        renamed = client.patch("/api/v1/settings", json={"machine_name": "  Server  "})
        assert renamed.status_code == 200
        assert renamed.json() == {
            "machine_name": "Server",
            "display_name": "Server",
            "editable": ["machine_name"],
        }
        assert get_machine_name(config.data_dir) == "Server"
        assert client.app.state.config.machine_name == "Server"
        assert client.app.state.templates.env.globals["machine_name"] == "Server"
        assert client.get("/api/v1/machine").json()["name"] == "Server"
        home = client.get("/")
        assert home.status_code == 200
        assert ">Server</span>" in home.text
        assert 'data-machine-name="Server"' in home.text

        cleared = client.patch("/api/v1/settings", json={"machine_name": ""})
        assert cleared.status_code == 200
        assert cleared.json()["machine_name"] == ""
        assert cleared.json()["display_name"] == fallback
        assert cleared.json()["editable"] == ["machine_name"]
        assert get_machine_name(config.data_dir) == ""
        assert client.get("/api/v1/machine").json()["name"] == fallback
        assert client.app.state.templates.env.globals["machine_name"] == fallback

        spaces = client.patch("/api/v1/settings", json={"machine_name": "   "})
        assert spaces.status_code == 200
        assert spaces.json()["machine_name"] == ""
        assert spaces.json()["display_name"] == fallback


def test_patch_rejects_unknown_type_and_store_rules(config):
    with _client(config) as client:
        _auth(client)
        set_machine_name(config.data_dir, "Keep")
        client.app.state.config.machine_name = "Keep"

        unknown = client.patch("/api/v1/settings", json={
            "machine_name": "Other", "display_name": "nope",
        })
        assert unknown.status_code == 400
        assert unknown.json() == {"error": "unknown field: display_name"}
        several = client.patch("/api/v1/settings", json={
            "hostname": "x", "display_name": "y",
        })
        assert several.status_code == 400
        assert several.json()["error"] == "unknown fields: display_name, hostname"
        missing = client.patch("/api/v1/settings", json={})
        assert missing.status_code == 400
        assert missing.json() == {"error": "machine_name is required"}
        for bad in (None, 12, ["Server"]):
            typed = client.patch("/api/v1/settings", json={"machine_name": bad})
            assert typed.status_code == 400
            assert typed.json() == {"error": "machine_name must be a string"}
        invalid = client.patch(
            "/api/v1/settings",
            content=b"not-json",
            headers={"content-type": "application/json"},
        )
        assert invalid.status_code == 400
        assert invalid.json() == {"error": "invalid JSON body"}
        too_long = client.patch(
            "/api/v1/settings", json={"machine_name": "a" * 41}
        )
        assert too_long.status_code == 400
        assert "1–40" in too_long.json()["error"]
        assert "ok" not in too_long.json()
        control = client.patch(
            "/api/v1/settings", json={"machine_name": "bad\nname"}
        )
        assert control.status_code == 400
        assert "error" in control.json()
        assert get_machine_name(config.data_dir) == "Keep"
        assert client.get("/api/v1/machine").json()["name"] == "Keep"


def test_patch_idempotent_replay(config):
    with _client(config) as client:
        _auth(client)
        crid = "settings-key-1"
        payload = {"machine_name": "Server", "client_request_id": crid}
        first = client.patch("/api/v1/settings", json=payload)
        assert first.status_code == 200
        assert first.json()["machine_name"] == "Server"
        set_machine_name(config.data_dir, "Other")
        config.machine_name = "Other"
        replay = client.patch("/api/v1/settings", json=payload)
        assert replay.status_code == 200
        assert replay.json() == first.json()
        assert get_machine_name(config.data_dir) == "Other"
        clash = client.patch("/api/v1/settings", json={
            "machine_name": "Nope", "client_request_id": crid,
        })
        assert clash.status_code == 409
        assert "client_request_id" in clash.json()["error"]
        assert get_machine_name(config.data_dir) == "Other"
        short = client.patch("/api/v1/settings", json={
            "machine_name": "Zed", "client_request_id": "short",
        })
        assert short.status_code == 400
        assert short.json()["error"] == "invalid client_request_id"
        assert get_machine_name(config.data_dir) == "Other"

        clear_id = "settings-key-2"
        cleared = client.patch("/api/v1/settings", json={
            "machine_name": "", "client_request_id": clear_id,
        })
        assert cleared.status_code == 200
        assert cleared.json()["machine_name"] == ""
        again = client.patch("/api/v1/settings", json={
            "machine_name": "", "client_request_id": clear_id,
        })
        assert again.json() == cleared.json()
        assert get_machine_name(config.data_dir) == ""


def test_hosted_machine_name_route_unchanged(config):
    with _client(config) as client:
        _auth(client)
        fallback = config.display_name
        bad = client.post("/settings/machine-name", data={"name": "bad\nname"})
        assert bad.status_code == 400
        assert bad.json()["ok"] is False
        assert "nickname" in bad.json()["error"]
        assert get_machine_name(config.data_dir) == ""

        ok = client.post("/settings/machine-name", data={"name": "Pocket"})
        assert ok.status_code == 200
        assert ok.json() == {"ok": True, "machine_name": "Pocket"}
        assert client.app.state.config.machine_name == "Pocket"
        assert client.app.state.templates.env.globals["machine_name"] == "Pocket"
        home = client.get("/")
        assert ">Pocket</span>" in home.text
        assert 'data-machine-name="Pocket"' in home.text
        assert client.get("/api/v1/settings").json() == {
            "machine_name": "Pocket",
            "display_name": "Pocket",
            "editable": ["machine_name"],
        }
        assert client.get("/api/v1/machine").json()["name"] == "Pocket"

        cleared = client.post("/settings/machine-name", data={"name": ""})
        assert cleared.status_code == 200
        assert cleared.json() == {"ok": True, "machine_name": fallback}
        assert client.get("/api/v1/settings").json()["machine_name"] == ""
        assert client.get("/api/v1/machine").json()["name"] == fallback
        assert client.app.state.templates.env.globals["machine_name"] == fallback
