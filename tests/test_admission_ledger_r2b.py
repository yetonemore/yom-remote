"""R2b §7 proofs that the recovery tests do not already cover.

GRK/BLD. Hermetic SQLite only. No workers, providers, or live database.
"""

import asyncio
import sqlite3
from contextlib import contextmanager
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest

from agent_bridge.admissions import AdmissionLedger, gateway_request_key
from agent_bridge.models import TurnResult


def test_gateway_request_keys_include_endpoint_and_machine(config):
    one = gateway_request_key(config, "same-id")
    other_endpoint = replace(config, gateway_url="wss://other.example/socket")
    other_machine = replace(config, machine_name="other-machine")
    assert gateway_request_key(other_endpoint, "same-id") != one
    assert gateway_request_key(other_machine, "same-id") != one
    assert gateway_request_key(config, "same-id") == one


@contextmanager
def _abort_receipt_insert(db_path: str):
    """Commit a trigger that aborts the receipt insert, then drop only that."""
    con = sqlite3.connect(db_path)
    try:
        con.execute(
            "CREATE TRIGGER test_abort_receipt BEFORE INSERT ON turn_receipts "
            "BEGIN SELECT RAISE(ABORT, 'test abort'); END"
        )
        con.commit()
        yield
    finally:
        con.execute("DROP TRIGGER IF EXISTS test_abort_receipt")
        con.commit()
        con.close()


async def test_reserve_rolls_back_message_when_receipt_insert_aborts(store, config):
    conv = await store.create_conversation("grok", "web", "")
    ledger = AdmissionLedger(config.db_path, owner_id="owner-rollback")
    with _abort_receipt_insert(config.db_path):
        with pytest.raises(sqlite3.IntegrityError):
            await ledger.reserve(
                conv.id, "will roll back", turn_id="turn-rollback"
            )
    assert await store.list_messages(conv.id) == []
    assert await ledger.get("turn-rollback") is None
    fresh = await store.get_conversation(conv.id)
    assert fresh is not None
    assert fresh.title == "New chat"


async def test_concurrent_same_key_reserves_one_message(store, config):
    conv = await store.create_conversation("grok", "web", "")
    key = gateway_request_key(config, "same-key")
    fingerprint = "fp-same"
    text = "once"
    first = AdmissionLedger(config.db_path, owner_id="owner-a")
    second = AdmissionLedger(config.db_path, owner_id="owner-b")

    async def go(ledger, turn_id):
        return await ledger.reserve(
            conv.id,
            text,
            turn_id=turn_id,
            request_key=key,
            fingerprint=fingerprint,
        )

    left, right = await asyncio.wait_for(
        asyncio.gather(go(first, "turn-a"), go(second, "turn-b")),
        timeout=5,
    )
    assert sorted([left[1], right[1]]) == [False, True]
    assert left[0]["turn_id"] == right[0]["turn_id"]
    assert left[0]["message_id"] == right[0]["message_id"]
    users = [m for m in await store.list_messages(conv.id) if m.role == "user"]
    assert len(users) == 1
    assert users[0].id == left[0]["message_id"]
    assert users[0].content == text


async def test_retry_membership_records_initial_and_fresh_run(service, monkeypatch):
    conv = await service.start_conversation("grok", "web")
    await service.store.set_agent_session(conv.id, "dead-session")
    runner = AsyncMock(
        side_effect=[
            TurnResult(ok=False, reply="", exit_code=1, error="session gone"),
            TurnResult(ok=True, reply="retry result", agent_session_id="fresh"),
        ]
    )
    monkeypatch.setattr(service.runner, "run_turn", runner)
    msg = await service.start_turn(conv.id, "retry me")
    await asyncio.wait_for(service._active_turns[conv.id], 5)
    turn_id = service.admitted_run_id(msg.id)
    runs = await service.admissions.run_ids(turn_id)
    assert turn_id in runs
    assert len(runs) == 2
    receipt = await service.admissions.for_message(msg.id)
    assert receipt["state"] == "completed"
    assert receipt["latest_run_id"] in runs
    assert receipt["latest_run_id"] != turn_id
    agents = [
        m for m in await service.store.list_messages(conv.id) if m.role == "agent"
    ]
    assert [m.content for m in agents] == ["retry result"]
    assert agents[0].run_id == receipt["latest_run_id"]
    assert runner.await_count == 2


async def test_prechange_db_gains_admission_tables_and_keeps_rows(tmp_path):
    """Open a database shaped like the schema before turn_receipts existed."""
    path = tmp_path / "pre-change.sqlite"
    con = sqlite3.connect(path)
    con.executescript(
        """
        CREATE TABLE conversations (
            id TEXT PRIMARY KEY,
            agent_id TEXT NOT NULL,
            channel TEXT NOT NULL,
            title TEXT NOT NULL DEFAULT '',
            agent_session_id TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            conversation_id TEXT NOT NULL,
            role TEXT NOT NULL,
            content TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        INSERT INTO conversations
            (id, agent_id, channel, title, agent_session_id, created_at, updated_at)
        VALUES ('c-old', 'grok', 'web', 'kept', '', 't', 't');
        INSERT INTO messages (conversation_id, role, content, created_at)
        VALUES ('c-old', 'user', 'pre-existing', 't');
        """
    )
    con.commit()
    names = {
        row[0]
        for row in con.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        )
    }
    con.close()
    assert "turn_receipts" not in names
    assert "turn_run_membership" not in names

    from agent_bridge.store import ConversationStore

    store = ConversationStore(str(path))
    await store.init()
    try:
        kept = await store.list_messages("c-old")
        assert [m.content for m in kept] == ["pre-existing"]
        cur = await store.db.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
            " AND name IN ('turn_receipts', 'turn_run_membership')"
        )
        found = {row["name"] for row in await cur.fetchall()}
        assert found == {"turn_receipts", "turn_run_membership"}
        ledger = AdmissionLedger(str(path), owner_id="after-migration")
        receipt, created = await ledger.reserve(
            "c-old", "after migration", turn_id="turn-migrated"
        )
        assert created
        contents = [m.content for m in await store.list_messages("c-old")]
        assert contents[0] == "pre-existing"
        assert "after migration" in contents
        assert receipt["message_id"] != kept[0].id
        assert await ledger.get("turn-migrated") is not None
    finally:
        await store.close()
