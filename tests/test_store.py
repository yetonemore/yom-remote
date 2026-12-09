"""Store — conversations, messages, telegram routing state."""

from __future__ import annotations

from agent_bridge.models import Channel, Role


async def test_conversation_roundtrip(store):
    conv = await store.create_conversation("grok", Channel.WEB.value)
    assert conv.title == "New chat"
    assert conv.agent_session_id == ""

    got = await store.get_conversation(conv.id)
    assert got is not None
    assert got.agent_id == "grok"
    assert got.channel == "web"

    assert await store.get_conversation("missing") is None


async def test_list_conversations_by_channel(store):
    await store.create_conversation("grok", Channel.WEB.value)
    await store.create_conversation("claude", Channel.TELEGRAM.value)

    web = await store.list_conversations(channel=Channel.WEB.value)
    assert [c.agent_id for c in web] == ["grok"]
    both = await store.list_conversations()
    assert len(both) == 2


async def test_agent_session_and_title(store):
    conv = await store.create_conversation("grok", Channel.WEB.value)
    await store.set_agent_session(conv.id, "sid-123")
    await store.set_title(conv.id, "x" * 200)
    got = await store.get_conversation(conv.id)
    assert got.agent_session_id == "sid-123"
    assert len(got.title) == 80


async def test_messages(store):
    conv = await store.create_conversation("grok", Channel.WEB.value)
    m1 = await store.add_message(conv.id, Role.USER.value, "hello")
    m2 = await store.add_message(conv.id, Role.AGENT.value, "hi back")
    assert m1.id < m2.id

    messages = await store.list_messages(conv.id)
    assert [(m.role, m.content) for m in messages] == [
        ("user", "hello"),
        ("agent", "hi back"),
    ]


async def test_tg_state_upsert(store):
    assert await store.get_tg_state(111) is None
    await store.set_tg_state(111, "grok", "conv-a")
    assert await store.get_tg_state(111) == ("grok", "conv-a")
    await store.set_tg_state(111, "claude", "conv-b")
    assert await store.get_tg_state(111) == ("claude", "conv-b")


async def test_init_is_idempotent(store):
    db_before = store._db
    await store.init()  # second init must not reopen the connection
    assert store._db is db_before


async def test_bridge_state_roundtrip(store):
    assert await store.get_state("tg_update_offset") is None
    await store.set_state("tg_update_offset", "42")
    assert await store.get_state("tg_update_offset") == "42"
    await store.set_state("tg_update_offset", "43")
    assert await store.get_state("tg_update_offset") == "43"


async def test_delete_conversation(store):
    conv = await store.create_conversation("grok", Channel.WEB.value)
    await store.add_message(conv.id, Role.USER.value, "hi")
    await store.set_tg_state(111, "grok", conv.id)

    await store.delete_conversation(conv.id)

    assert await store.get_conversation(conv.id) is None
    assert await store.list_messages(conv.id) == []
    assert await store.get_tg_state(111) is None


async def test_list_messages_returns_recent_tail(store):
    conv = await store.create_conversation("grok", Channel.WEB.value)
    for i in range(5):
        await store.add_message(conv.id, Role.USER.value, f"m{i}")

    tail = await store.list_messages(conv.id, limit=2)
    assert [m.content for m in tail] == ["m3", "m4"]  # newest, ascending
    assert await store.count_messages(conv.id) == 5

    earlier = await store.list_messages(conv.id, limit=2, before_id=tail[0].id)
    assert [m.content for m in earlier] == ["m1", "m2"]


async def test_wal_and_busy_timeout_enabled(store):
    """AB-3: two-process deploy needs WAL + busy_timeout to avoid SQLITE_BUSY."""
    cur = await store.db.execute("PRAGMA journal_mode")
    row = await cur.fetchone()
    assert row[0].lower() == "wal"
    cur = await store.db.execute("PRAGMA busy_timeout")
    row = await cur.fetchone()
    assert int(row[0]) == 5000


async def test_find_by_agent_session(store):
    """BL-027: create with a sid, then look it up for idempotent attach."""
    conv = await store.create_conversation(
        "grok", Channel.WEB.value, title="desk",
        agent_session_id="sid-attach",
    )
    assert conv.agent_session_id == "sid-attach"

    found = await store.find_by_agent_session("grok", "sid-attach")
    assert found is not None and found.id == conv.id

    assert await store.find_by_agent_session("claude", "sid-attach") is None
    assert await store.find_by_agent_session("grok", "other") is None
    # empty sid never matches the (many) rows whose column is ''
    await store.create_conversation("grok", Channel.WEB.value)
    assert await store.find_by_agent_session("grok", "") is None


async def test_archive_roundtrip(store):
    """BL-047: archived chats leave the active list but keep their history."""
    a = await store.create_conversation("grok", Channel.WEB.value)
    b = await store.create_conversation("grok", Channel.WEB.value)

    await store.set_archived(a.id, True)
    assert [c.id for c in await store.list_conversations()] == [b.id]
    assert [c.id for c in await store.list_conversations(archived=True)] == [a.id]
    assert (await store.get_conversation(a.id)).archived is True
    assert await store.count_conversations() == 1
    assert await store.count_conversations(archived=True) == 1

    await store.set_archived(a.id, False)
    assert await store.count_conversations() == 2
    assert await store.count_conversations(archived=True) == 0


async def test_archived_column_migration(tmp_path):
    """BL-047: a pre-v0.4.5 DB gains the archived column on init."""
    import aiosqlite

    from agent_bridge.store import ConversationStore

    db_path = tmp_path / "old.db"
    db = await aiosqlite.connect(db_path)
    await db.executescript(
        "CREATE TABLE conversations ("
        " id TEXT PRIMARY KEY, agent_id TEXT NOT NULL, channel TEXT NOT NULL,"
        " title TEXT NOT NULL DEFAULT '',"
        " agent_session_id TEXT NOT NULL DEFAULT '',"
        " created_at TEXT NOT NULL, updated_at TEXT NOT NULL);"
    )
    await db.execute(
        "INSERT INTO conversations VALUES ('c1', 'grok', 'web', 'old', '',"
        " '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')"
    )
    await db.commit()
    await db.close()

    old = ConversationStore(str(db_path))
    await old.init()
    conv = await old.get_conversation("c1")
    assert conv is not None and conv.archived is False
    await old.set_archived("c1", True)
    assert await old.count_conversations(archived=True) == 1
    await old.close()


async def test_message_usage_json_roundtrip(store):
    """BL-068: usage persists with the reply and survives reload."""
    conv = await store.create_conversation("grok", Channel.WEB.value)
    payload = '{"usage_source": "cli", "output_tokens": 812}'
    await store.add_message(conv.id, Role.USER.value, "q")
    await store.add_message(
        conv.id, Role.AGENT.value, "a", usage_json=payload
    )
    messages = await store.list_messages(conv.id)
    assert messages[0].usage_json == ""
    assert messages[0].run_id == ""
    assert messages[1].usage_json == payload
    assert messages[1].run_id == ""


async def test_usage_json_column_migration(tmp_path):
    """BL-068: a pre-usage DB gains messages.usage_json on init."""
    import aiosqlite

    from agent_bridge.store import ConversationStore

    db_path = tmp_path / "old.db"
    db = await aiosqlite.connect(db_path)
    await db.executescript(
        "CREATE TABLE conversations ("
        " id TEXT PRIMARY KEY, agent_id TEXT NOT NULL, channel TEXT NOT NULL,"
        " title TEXT NOT NULL DEFAULT '',"
        " agent_session_id TEXT NOT NULL DEFAULT '',"
        " created_at TEXT NOT NULL, updated_at TEXT NOT NULL);"
        "CREATE TABLE messages ("
        " id INTEGER PRIMARY KEY AUTOINCREMENT,"
        " conversation_id TEXT NOT NULL, role TEXT NOT NULL,"
        " content TEXT NOT NULL, created_at TEXT NOT NULL);"
    )
    await db.execute(
        "INSERT INTO conversations VALUES ('c1', 'grok', 'web', 'old', '',"
        " '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')"
    )
    await db.execute(
        "INSERT INTO messages (conversation_id, role, content, created_at)"
        " VALUES ('c1', 'agent', 'legacy reply', '2026-01-01T00:00:00Z')"
    )
    await db.commit()
    await db.close()

    old = ConversationStore(str(db_path))
    await old.init()
    messages = await old.list_messages("c1")
    assert messages[0].usage_json == ""  # legacy row reads as 'no usage'
    assert messages[0].run_id == ""
    # And new writes can carry usage + a linked run.
    await old.add_message(
        "c1", Role.AGENT.value, "new", usage_json='{"x":1}', run_id="run-abc"
    )
    latest = (await old.list_messages("c1"))[-1]
    assert latest.usage_json == '{"x":1}'
    assert latest.run_id == "run-abc"
    loaded = await old.get_message(latest.id)
    assert loaded is not None and loaded.run_id == "run-abc"
    await old.close()


async def test_pinning_roundtrip_and_order(store):
    """BL-083: pinned chats sort above everything else, recency within."""
    a = await store.create_conversation("grok", Channel.WEB.value, "old chat")
    b = await store.create_conversation("grok", Channel.WEB.value, "new chat")

    await store.set_pinned(a.id, True)
    order = [c.id for c in await store.list_conversations()]
    assert order == [a.id, b.id]  # pinned old chat above newer chat
    assert (await store.get_conversation(a.id)).pinned is True

    await store.set_pinned(a.id, False)
    order = [c.id for c in await store.list_conversations()]
    assert order == [b.id, a.id]  # back to recency order


async def test_list_conversations_by_agent(store):
    """BL-043: agent_id filters conversations to a single surface."""
    await store.create_conversation("grok", Channel.WEB.value)
    await store.create_conversation("claude", Channel.WEB.value)
    await store.create_conversation("grok", Channel.TELEGRAM.value)

    grok_only = await store.list_conversations(agent_id="grok")
    assert len(grok_only) == 2
    assert all(c.agent_id == "grok" for c in grok_only)

    claude_only = await store.list_conversations(agent_id="claude")
    assert len(claude_only) == 1
    assert claude_only[0].agent_id == "claude"

    # Combined filter: agent + channel
    grok_web = await store.list_conversations(agent_id="grok", channel=Channel.WEB.value)
    assert len(grok_web) == 1


# -- home search (BL-078) --------------------------------------------


async def test_search_conversations_matches_title(store):
    """BL-078: title match is case-insensitive; non-matching chats stay out."""
    hit = await store.create_conversation("grok", Channel.WEB.value)
    await store.set_title(hit.id, "Phone Deploy Notes")
    miss = await store.create_conversation("grok", Channel.WEB.value)
    await store.set_title(miss.id, "Unrelated grocery list")

    found = await store.search_conversations("deploy")
    assert [c.id for c in found] == [hit.id]

    found_ci = await store.search_conversations("PHONE")
    assert [c.id for c in found_ci] == [hit.id]


async def test_search_conversations_matches_message_content(store):
    """BL-078: message body match finds the parent conversation."""
    hit = await store.create_conversation("grok", Channel.WEB.value)
    await store.set_title(hit.id, "Chat A")
    await store.add_message(hit.id, Role.USER.value, "please fix the watchdog")
    miss = await store.create_conversation("claude", Channel.WEB.value)
    await store.set_title(miss.id, "Chat B")
    await store.add_message(miss.id, Role.USER.value, "hello world")

    found = await store.search_conversations("watchdog")
    assert [c.id for c in found] == [hit.id]
    assert miss.id not in {c.id for c in found}


async def test_search_conversations_excludes_archived(store):
    """BL-078: archived chats never appear in search results."""
    active = await store.create_conversation("grok", Channel.WEB.value)
    await store.set_title(active.id, "Active Alpha Project")
    archived = await store.create_conversation("grok", Channel.WEB.value)
    await store.set_title(archived.id, "Archived Alpha Project")
    await store.set_archived(archived.id, True)

    found = await store.search_conversations("Alpha")
    assert [c.id for c in found] == [active.id]


async def test_search_conversations_excludes_other_conversations(store):
    """BL-078: a match on one chat does not pull in siblings."""
    a = await store.create_conversation("grok", Channel.WEB.value)
    await store.set_title(a.id, "Tailscale tunnel")
    await store.add_message(a.id, Role.AGENT.value, "connected ok")
    b = await store.create_conversation("grok", Channel.WEB.value)
    await store.set_title(b.id, "Docker compose")
    await store.add_message(b.id, Role.USER.value, "restart the stack")
    c = await store.create_conversation("claude", Channel.WEB.value)
    await store.set_title(c.id, "Random notes")

    found = await store.search_conversations("tailscale")
    assert [x.id for x in found] == [a.id]

    empty = await store.search_conversations("   ")
    assert empty == []


# -- orphaned turn recovery (AB-D35) ---------------------------------

async def test_unanswered_conversations_finds_only_trailing_user_msgs(store):
    """A trailing user message is the on-disk trace of a turn killed mid-flight."""
    answered = await store.create_conversation("grok", Channel.WEB.value)
    await store.add_message(answered.id, Role.USER.value, "hi")
    await store.add_message(answered.id, Role.AGENT.value, "hello")

    orphan = await store.create_conversation("grok", Channel.WEB.value)
    await store.add_message(orphan.id, Role.USER.value, "change the model")

    errored = await store.create_conversation("grok", Channel.WEB.value)
    await store.add_message(errored.id, Role.USER.value, "hi")
    await store.add_message(errored.id, Role.SYSTEM.value, "error: nope")

    empty = await store.create_conversation("grok", Channel.WEB.value)

    stuck = await store.unanswered_conversations()
    assert stuck == [orphan.id]
    assert answered.id not in stuck
    assert errored.id not in stuck
    assert empty.id not in stuck


async def test_recover_orphaned_turns_appends_note_and_is_idempotent(store):
    conv = await store.create_conversation("grok", Channel.WEB.value)
    await store.add_message(conv.id, Role.USER.value, "change the model")

    assert await store.recover_orphaned_turns("error: bridge restarted") == [conv.id]

    msgs = await store.list_messages(conv.id)
    assert [m.role for m in msgs] == ["user", "system"]
    assert msgs[-1].content == "error: bridge restarted"

    # Second boot must not stack another note — the turn is closed out now.
    assert await store.recover_orphaned_turns("error: bridge restarted") == []
    assert len(await store.list_messages(conv.id)) == 2


async def test_recover_orphaned_turns_promotes_completed_success_reply(store):
    """Incident #3: completed SUCCESS must become an agent bubble, not an orphan lie."""
    from agent_bridge.runtime.event import RuntimeEvent
    from agent_bridge.runtime.reducer import RunSnapshot
    from agent_bridge.runtime.types import EventKind, SemanticState

    conv = await store.create_conversation("agy-flash", Channel.WEB.value)
    await store.add_message(conv.id, Role.USER.value, "do the gate")
    await store.upsert_runtime_run(RunSnapshot(
        run_id="run-inc3",
        conversation_id=conv.id,
        generation=1,
        kind="agy",
        surface="agy-flash",
        mode="headless",
        semantic_state=SemanticState.COMPLETED,
        summary="agy SUCCESS",
        started_at="2026-08-31T04:41:36Z",
        updated_at="2026-08-31T04:46:49Z",
        ended_at="2026-08-31T04:46:49Z",
        last_seq=208,
    ))
    await store.append_runtime_event(RuntimeEvent(
        run_id="run-inc3",
        generation=1,
        seq=208,
        ts="2026-08-31T04:46:49Z",
        kind=EventKind.COMPLETED,
        summary="agy SUCCESS",
        payload={"reply": "AG: Loaded YOM Remote and finished the gate."},
    ))

    note = (
        "error: the bridge lost authority over this turn after a restart. "
        "The native worker may still be running as an orphan — this Bridge "
        "cannot adopt it. Resume starts a new worker on the same CLI session. "
        "Retry to continue."
    )
    recovered = await store.recover_orphaned_turns(note)
    assert recovered == [conv.id]
    msgs = await store.list_messages(conv.id)
    assert [m.role for m in msgs] == ["user", "agent"]
    assert "Loaded YOM Remote" in msgs[-1].content
    assert "orphan" not in msgs[-1].content.lower()


async def test_recover_orphaned_turns_completed_without_reply_is_honest(store):
    """Completed run with no flushed reply must not claim the worker is an orphan."""
    from agent_bridge.runtime.reducer import RunSnapshot
    from agent_bridge.runtime.types import SemanticState

    conv = await store.create_conversation("agy-flash", Channel.WEB.value)
    await store.add_message(conv.id, Role.USER.value, "do the gate")
    await store.upsert_runtime_run(RunSnapshot(
        run_id="run-inc3-empty",
        conversation_id=conv.id,
        generation=1,
        kind="agy",
        semantic_state=SemanticState.COMPLETED,
        summary="agy SUCCESS",
        started_at="2026-08-31T04:41:36Z",
        updated_at="2026-08-31T04:46:49Z",
        ended_at="2026-08-31T04:46:49Z",
        last_seq=1,
    ))
    note = (
        "error: the bridge lost authority over this turn after a restart. "
        "The native worker may still be running as an orphan — this Bridge "
        "cannot adopt it. Resume starts a new worker on the same CLI session. "
        "Retry to continue."
    )
    recovered = await store.recover_orphaned_turns(note)
    assert recovered == [conv.id]
    msgs = await store.list_messages(conv.id)
    assert msgs[-1].role == "system"
    assert msgs[-1].content.startswith("error:")
    assert "may still be running as an orphan" not in msgs[-1].content


async def test_recover_orphaned_turns_true_inflight_keeps_orphan_note(store):
    conv = await store.create_conversation("agy-flash", Channel.WEB.value)
    await store.add_message(conv.id, Role.USER.value, "still running")
    note = (
        "error: the bridge lost authority over this turn after a restart. "
        "The native worker may still be running as an orphan — this Bridge "
        "cannot adopt it. Resume starts a new worker on the same CLI session. "
        "Retry to continue."
    )
    assert await store.recover_orphaned_turns(note) == [conv.id]
    msgs = await store.list_messages(conv.id)
    assert msgs[-1].content == note


async def test_persist_assistant_if_unanswered_is_idempotent(store):
    conv = await store.create_conversation("agy-flash", Channel.WEB.value)
    await store.add_message(conv.id, Role.USER.value, "hi")
    assert await store.persist_assistant_if_unanswered(
        conv.id, "AG: done"
    ) is True
    assert await store.persist_assistant_if_unanswered(
        conv.id, "AG: done again"
    ) is False
    msgs = await store.list_messages(conv.id)
    assert [m.role for m in msgs] == ["user", "agent"]
    assert msgs[-1].content == "AG: done"


async def test_probe_db_sync_does_not_use_asyncio_connection(store):
    """Issue #26: health ping is a separate sqlite3 connection."""
    assert store.probe_db_sync(timeout_s=1.0) is True
    await store.close()
    # File still exists; a fresh connection can still ping it.
    assert store.probe_db_sync(timeout_s=1.0) is True


async def test_persist_assistant_run_fence_survives_queued_btw(store):
    """Reload/BTW user row must not allow a second agent persist for the run."""
    conv = await store.create_conversation("agy-flash", Channel.WEB.value)
    await store.add_message(conv.id, Role.USER.value, "hi")
    assert await store.persist_assistant_if_unanswered(
        conv.id, "AG: done", run_id="run-1"
    ) is True
    await store.add_message(conv.id, Role.USER.value, "btw")
    assert await store.has_terminal_for_run(conv.id, "run-1", role="agent")
    assert await store.persist_assistant_if_unanswered(
        conv.id, "AG: done", run_id="run-1"
    ) is False
    msgs = await store.list_messages(conv.id)
    agents = [m for m in msgs if m.role == "agent"]
    assert len(agents) == 1
    assert agents[0].run_id == "run-1"
