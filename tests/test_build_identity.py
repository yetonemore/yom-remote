"""Product-facing identity + process-start build SHA (Server RC)."""

from __future__ import annotations

from fastapi.testclient import TestClient

from agent_bridge.build_identity import (
    PRODUCT_NAME,
    BuildIdentity,
    capture_build_identity,
)
from agent_bridge.web.app import create_app


def test_distinct_shas_same_version_do_not_collapse():
    a = BuildIdentity(version="0.10.0", sha="aaa11111deadbeef")
    b = BuildIdentity(version="0.10.0", sha="bbb22222cafebabe")
    assert a.version == b.version == "0.10.0"
    assert a.product == b.product == PRODUCT_NAME
    assert a.display_line("Server") != b.display_line("Server")
    assert "Yet One More Remote 0.10.0 · aaa11111 · Server" == a.display_line("Server")
    assert "Yet One More Remote 0.10.0 · bbb22222 · Server" == b.display_line("Server")


def test_unknown_sha_is_explicit(monkeypatch):
    monkeypatch.delenv("AGENT_BRIDGE_BUILD_SHA", raising=False)
    monkeypatch.setattr(
        "agent_bridge.build_identity._read_git_sha", lambda start=None: ""
    )
    ident = capture_build_identity()
    assert ident.short_sha == "unknown"
    assert "unknown" in ident.display_line("Server")


def test_git_sha_without_shell(tmp_path, monkeypatch):
    monkeypatch.delenv("AGENT_BRIDGE_BUILD_SHA", raising=False)
    monkeypatch.delenv("AGENT_BRIDGE_BUILD_DIR", raising=False)
    git = tmp_path / ".git"
    (git / "refs" / "heads").mkdir(parents=True)
    (git / "HEAD").write_text("ref: refs/heads/x\n", encoding="utf-8")
    (git / "refs" / "heads" / "x").write_text(
        "abcdef1234567890abcdef1234567890abcdef12\n", encoding="utf-8"
    )
    ident = capture_build_identity(start=tmp_path)
    assert ident.short_sha == "abcdef12"


def test_env_sha_wins_and_freezes_on_app(monkeypatch, config):
    monkeypatch.setenv("AGENT_BRIDGE_BUILD_SHA", "11111111aaaaaaaa")
    app = create_app(config, skip_auth=True)
    monkeypatch.setenv("AGENT_BRIDGE_BUILD_SHA", "22222222bbbbbbbb")
    with TestClient(app) as client:
        body = client.get("/api/v1/machine").json()
        health = client.get("/health").json()
        home = client.get("/").text
        unlock = TestClient(create_app(config)).get("/").text
    assert body["product"] == "Yet One More Remote"
    assert body["version"]
    assert body["build"] == "11111111"
    assert health["version"] == body["version"]
    assert health["commit"] == "11111111aaaaaaaa"
    assert "build" not in health
    assert "Yet One More Remote" in home
    assert "11111111" in home
    assert "Agent-Bridge" not in home
    assert "Yet One More Remote" in unlock
    assert "Agent-Bridge" not in unlock
