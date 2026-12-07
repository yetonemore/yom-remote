"""Concurrent dispatch must not leave SQLite wedged.

The 2026-11-14 bridge incident: four room dispatches at once. The shared
store connection kept a deferred transaction open. A commit from the
admission connection then made ``create_conversation`` raise
``database is locked`` at once, and every later create failed the same
way until the process restarted. A single phone chat uses that same call.
"""

from __future__ import annotations

import asyncio

import aiosqlite
import pytest

from agent_bridge.models import TurnResult
from agent_bridge.store import ConversationStore
from agent_bridge.uplink import GatewayUplink


async def _foreign_commit(store: ConversationStore) -> None:
    """Commit on a second connection while the store connection is open."""
    other = await aiosqlite.connect(store.db_path, isolation_level=None)
    try:
        await other.execute("PRAGMA busy_timeout=5000")
        await other.execute(
            "INSERT INTO bridge_state (key, value) VALUES (?, ?)"
            " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            ("cr28-foreign", "committed"),
        )
        await other.commit()
    finally:
        await other.close()


async def test_stale_snapshot_does_not_wedge_phone_create(tmp_path):
    """BEGIN plus a foreign commit must not make the next create fail.

    This is the phone path: ``start_conversation`` calls
    ``create_conversation`` on the shared connection. On the pre-fix
    store the first create raises ``database is locked`` and the next
    one does too.
    """
    store = ConversationStore(str(tmp_path / "bridge.db"))
    await store.init()
    try:
        # SELECT 1 does not pin a WAL snapshot. A real table read does,
        # which is what create/post leave behind on the shared connection.
        await store.db.execute("BEGIN")
        cur = await store.db.execute("SELECT COUNT(*) FROM conversations")
        await cur.fetchone()
        await _foreign_commit(store)
        first = await store.create_conversation("grok", "web", title="phone")
        await store.add_message(first.id, "user", "hello from the phone")
        second = await store.create_conversation("grok", "web", title="after")
    finally:
        await store.close()
    assert first.id
    assert second.id != first.id


@pytest.fixture
async def burst(config, service, tmp_path):
    from agent_bridge.room import RoomConfig

    scratch = tmp_path / "room"
    scratch.mkdir()
    config.room = RoomConfig(cwd=str(scratch), card="sandbox room card")
    config.notify_uplink = False
    await service.start()
    uplink = GatewayUplink(config, service)

    async def slow_turn(*_args, **_kwargs):
        await asyncio.sleep(0.15)
        return TurnResult(ok=True, reply="mock", agent_session_id="mock-burst")

    service.runner.run_turn = slow_turn
    yield uplink, service
    tasks = list(service._active_turns.values())
    if tasks:
        await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), 5)
    await service.store.close()


async def test_concurrent_dispatch_and_phone_create(burst):
    """Six create+post RPCs at once, plus one phone create during the burst."""
    uplink, service = burst
    errors: list[BaseException] = []

    async def one(i: int) -> str:
        try:
            status, body = await uplink._dispatch_rpc(
                "conversation.create",
                {"surface_id": "grok", "title": f"burst-{i}"},
                request_id=f"create-{i}",
            )
            assert status == 201, body
            conv_id = body["id"]
            status, body = await uplink._dispatch_rpc(
                "message.post",
                {
                    "conversation_id": conv_id,
                    "text": f"turn {i}",
                    "room": True,
                },
                request_id=f"post-{i}",
            )
            assert status == 202, body
            return conv_id
        except BaseException as exc:
            errors.append(exc)
            raise

    tasks = [asyncio.create_task(one(i)) for i in range(6)]
    await asyncio.sleep(0.05)
    phone = await service.start_conversation("grok", "web", title="phone during burst")
    conv_ids = await asyncio.gather(*tasks)
    assert not errors
    assert phone.id
    assert phone.id not in conv_ids
    assert len(set(conv_ids)) == 6
    later = await service.start_conversation("grok", "web", title="after burst")
    assert later.id not in set(conv_ids) | {phone.id}
