"""Hermes session attach: bind native sid, never silently fork."""

from __future__ import annotations

import sqlite3
import sys
import time
from pathlib import Path

import pytest

from agent_bridge import acp_warm as acp_mod
from agent_bridge.config import BridgeConfig
from agent_bridge.models import AgentProfile
from agent_bridge.session_index import HermesSessionAdapter, list_external_sessions
from agent_bridge.warm import WarmSessionManager, WarmUnavailable

FAKE_CLI = str(Path(__file__).parent / "fake_acp_cli.py")
CWD = "/tmp/yomr-hermes-demo"


def _profile(**kw) -> AgentProfile:
    base = dict(
        id="hermes",
        label="Hermes",
        kind="hermes",
        warm=True,
        timeout=10.0,
        idle_timeout=0.0,
        cwd=CWD,
    )
    base.update(kw)
    return AgentProfile(**base)


def _fake_args(mode: str = "ok"):
    def _build(profile):
        return [sys.executable, FAKE_CLI, mode]
    return _build


@pytest.fixture
def warm_config(tmp_path) -> BridgeConfig:
    return BridgeConfig(
        provider_mode="live", data_dir=str(tmp_path / "data"),
        warm_idle_s=900.0, warm_max_sessions=3,
    )


@pytest.fixture
async def manager(warm_config):
    m = WarmSessionManager(warm_config)
    yield m
    await m.close_all()


async def test_hermes_load_binds_existing_sid(manager, tmp_path, monkeypatch):
    monkeypatch.setattr(acp_mod, "build_acp_args", _fake_args("ok"))
    profile = _profile(cwd=str(tmp_path))
    r1 = await manager.run_turn("c1", profile, "first", "")
    await manager.drop("c1")
    r2 = await manager.run_turn("c1", profile, "second", r1.agent_session_id)
    assert r2.ok
    assert r2.agent_session_id == r1.agent_session_id
    assert r2.reply.startswith("loaded-acp-reply-1")


async def test_hermes_load_failure_does_not_fork(manager, tmp_path, monkeypatch):
    monkeypatch.setattr(acp_mod, "build_acp_args", _fake_args("load_fail"))
    profile = _profile(cwd=str(tmp_path))
    with pytest.raises(WarmUnavailable, match="session/load"):
        await manager.run_turn("c1", profile, "hello", "deaa5e1e-ee60-41b7-a4e9-07ee123f5a45")
    assert not manager.is_warm("c1")


async def test_grok_load_failure_still_opens_new_session(
    manager, tmp_path, monkeypatch,
):
    monkeypatch.setattr(acp_mod, "build_acp_args", _fake_args("load_fail"))
    profile = _profile(id="grok", label="Grok", kind="grok", cwd=str(tmp_path))
    result = await manager.run_turn("c1", profile, "hello", "missing-sid")
    assert result.ok
    assert result.agent_session_id == "forked-sid"


def _write_hermes_db(path: Path, rows: list[dict]) -> None:
    con = sqlite3.connect(path)
    con.execute(
        """
        CREATE TABLE sessions (
            id TEXT PRIMARY KEY,
            source TEXT NOT NULL,
            profile_name TEXT,
            title TEXT,
            cwd TEXT,
            message_count INTEGER DEFAULT 0,
            last_activity_at REAL,
            ended_at REAL,
            started_at REAL NOT NULL,
            archived INTEGER DEFAULT 0,
            hidden INTEGER DEFAULT 0
        )
        """
    )
    now = time.time()
    for row in rows:
        con.execute(
            """
            INSERT INTO sessions (
                id, source, profile_name, title, cwd, message_count,
                last_activity_at, ended_at, started_at, archived, hidden
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                row["id"],
                row.get("source", "acp"),
                row.get("profile_name", "default"),
                row.get("title", row["id"]),
                row.get("cwd", CWD),
                row.get("message_count", 1),
                row.get("last_activity_at", now),
                row.get("ended_at"),
                row.get("started_at", now - 3600),
                row.get("archived", 0),
                row.get("hidden", 0),
            ),
        )
    con.commit()
    con.close()


def test_hermes_adapter_lists_and_filters_profile(tmp_path):
    db = tmp_path / "state.db"
    _write_hermes_db(db, [
        {
            "id": "sid-coordinator",
            "profile_name": "coordinator",
            "title": "HQ ops",
            "message_count": 18,
        },
        {
            "id": "sid-default",
            "profile_name": "default",
            "title": "Onboarding",
        },
        {
            "id": "sid-other-cwd",
            "profile_name": "coordinator",
            "cwd": "/tmp/other",
            "title": "Wrong project",
        },
        {
            "id": "sid-hidden",
            "profile_name": "coordinator",
            "title": "Hidden",
            "hidden": 1,
        },
    ])
    coordinator = _profile(
        id="hermes-coordinator", extra_args=["-p", "coordinator"], cwd=CWD,
    )
    sessions = HermesSessionAdapter(db_path=db).list_sessions(coordinator)
    assert [s.session_id for s in sessions] == ["sid-coordinator"]
    assert sessions[0].preview == "HQ ops"
    assert sessions[0].kind == "hermes"
    assert sessions[0].turns == 18


def test_hermes_adapter_registered_for_kind(tmp_path):
    db = tmp_path / "state.db"
    _write_hermes_db(db, [{
        "id": "sid-default",
        "profile_name": "default",
        "title": "Default chat",
    }])
    profile = _profile()
    listed = list_external_sessions(
        profile,
        adapters={"hermes": HermesSessionAdapter(db_path=db)},
    )
    assert [s.session_id for s in listed] == ["sid-default"]
