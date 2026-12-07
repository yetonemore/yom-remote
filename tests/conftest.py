"""Shared fixtures. Everything runs in mock mode against a tmp SQLite file."""

from __future__ import annotations

import os

import pytest

# I-14: live startup reaps orphan CLIs unless this is 0. Force it off for
# the whole suite so a TestClient cannot inherit a production "on".
os.environ["BRIDGE_REAP_ORPHANS"] = "0"

from agent_bridge.config import BridgeConfig
from agent_bridge.models import AgentProfile
from agent_bridge.runner import AgentRunner
from agent_bridge.service import ChatService
from agent_bridge.store import ConversationStore


@pytest.fixture
def config(tmp_path) -> BridgeConfig:
    return BridgeConfig(
        provider_mode="mock",
        auth_token="test-token",
        data_dir=str(tmp_path / "data"),
        tg_bot_token="123:fake",
        tg_allowed_chat_ids=[111],
        agents=[
            AgentProfile(id="grok", label="Grok Build", kind="grok",
                         permission_mode="dontAsk"),
            AgentProfile(id="claude", label="Claude Code", kind="claude",
                         permission_mode="dontAsk"),
        ],
    )


@pytest.fixture
async def store(config) -> ConversationStore:
    s = ConversationStore(config.db_path)
    await s.init()
    yield s
    await s.close()


@pytest.fixture
async def service(config, store) -> ChatService:
    return ChatService(config, store, AgentRunner(config))


@pytest.fixture
def requires_openai_codex():
    """Skip when the optional Codex SDK is absent; import it when present."""
    return pytest.importorskip(
        "openai_codex",
        reason="optional package openai_codex is not installed",
    )
