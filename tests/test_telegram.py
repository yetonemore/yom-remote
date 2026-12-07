"""Telegram bot — allowlist, commands, chat flow. FakeTransport, no network."""

from __future__ import annotations

import logging

import pytest

from agent_bridge.session_index import ExternalSession
from agent_bridge.telegram_bot import TelegramBot, chunk_text

ALLOWED = 111
STRANGER = 999


class FakeTransport:
    """In-memory Telegram API double."""

    def __init__(self):
        self.updates: list[dict] = []
        self.sent: list[tuple[int, str]] = []
        self.actions: list[tuple[int, str]] = []
        self._next_id = 1

    def push(self, chat_id: int, text: str) -> None:
        self.updates.append({
            "update_id": self._next_id,
            "message": {"chat": {"id": chat_id}, "text": text},
        })
        self._next_id += 1

    # Transport protocol --------------------------------------------
    def get_updates(self, offset: int, timeout: int) -> list[dict]:
        pending = [u for u in self.updates if u["update_id"] >= offset]
        self.updates = []
        return pending

    def send_message(self, chat_id: int, text: str) -> bool:
        self.sent.append((chat_id, text))
        return True

    def send_chat_action(self, chat_id: int, action: str) -> bool:
        self.actions.append((chat_id, action))
        return True


@pytest.fixture
def transport() -> FakeTransport:
    return FakeTransport()


@pytest.fixture
def bot(config, service, transport) -> TelegramBot:
    return TelegramBot(config, service, transport=transport)


async def _roundtrip(bot, transport, chat_id, text):
    transport.push(chat_id, text)
    await bot.process_updates_once()


async def test_refuses_without_token(config, service, transport):
    config.tg_bot_token = ""
    bot = TelegramBot(config, service, transport=transport)
    with pytest.raises(RuntimeError):
        await bot.run()


async def test_getupdates_failure_backs_off_and_logs_once(bot, caplog):
    """A fast DNS failure must not print one line per spin."""
    state = {"n": 0}

    def get_updates(offset, timeout):
        state["n"] += 1
        if state["n"] >= 3:
            bot.stop()
        return []

    def take_poll_error():
        return "getaddrinfo failed"

    bot.transport.get_updates = get_updates
    bot.transport.take_poll_error = take_poll_error
    bot._poll_backoff = 0.01
    bot._poll_notice.interval_s = 60.0
    with caplog.at_level(logging.WARNING, logger="agent_bridge.telegram"):
        await bot.run()
    warns = [r.message for r in caplog.records if "getUpdates failed" in r.message]
    assert warns == ["telegram getUpdates failed: getaddrinfo failed"]
    assert state["n"] == 3
    assert bot._poll_backoff == pytest.approx(0.08)


async def test_empty_poll_does_not_back_off(bot, caplog):
    state = {"n": 0}

    def get_updates(offset, timeout):
        state["n"] += 1
        if state["n"] >= 3:
            bot.stop()
        return []

    bot.transport.get_updates = get_updates
    bot._poll_backoff = 5.0
    with caplog.at_level(logging.WARNING, logger="agent_bridge.telegram"):
        await bot.run()
    assert state["n"] == 3
    assert bot._poll_backoff == 1.0
    assert not any("getUpdates failed" in r.message for r in caplog.records)


async def test_refuses_empty_allowlist(config, service, transport):
    config.tg_allowed_chat_ids = []
    bot = TelegramBot(config, service, transport=transport)
    with pytest.raises(RuntimeError, match="ALLOWED_CHAT_IDS"):
        await bot.run()


async def test_stranger_dropped_silently(bot, transport):
    await _roundtrip(bot, transport, STRANGER, "hello?")
    assert transport.sent == []


async def test_help_command(bot, transport):
    await _roundtrip(bot, transport, ALLOWED, "/start")
    assert len(transport.sent) == 1
    assert "/agents" in transport.sent[0][1]


async def test_agents_command(bot, transport):
    await _roundtrip(bot, transport, ALLOWED, "/agents")
    text = transport.sent[0][1]
    assert "grok" in text and "claude" in text


async def test_use_and_status(bot, transport):
    await _roundtrip(bot, transport, ALLOWED, "/use claude")
    assert "Switched to claude" in transport.sent[0][1]

    await _roundtrip(bot, transport, ALLOWED, "/status")
    assert "Agent: claude" in transport.sent[1][1]


async def test_use_unknown_agent(bot, transport):
    await _roundtrip(bot, transport, ALLOWED, "/use ghost")
    assert "Usage: /use" in transport.sent[0][1]


async def test_new_and_use_drop_previous_warm(bot, transport, service):
    """AB-21: switching chats releases the abandoned conversation's warm
    process instead of leaving it to the idle reaper."""
    dropped: list[str] = []

    async def fake_drop(conv_id):
        dropped.append(conv_id)

    service.drop_conversation = fake_drop

    await _roundtrip(bot, transport, ALLOWED, "/use claude")
    assert dropped == []  # no previous chat yet

    state = await service.store.get_tg_state(ALLOWED)
    first_conv = state[1]
    await _roundtrip(bot, transport, ALLOWED, "/new")
    assert dropped == [first_conv]

    state = await service.store.get_tg_state(ALLOWED)
    second_conv = state[1]
    await _roundtrip(bot, transport, ALLOWED, "/use grok")
    assert dropped == [first_conv, second_conv]


async def test_chat_auto_creates_conversation(bot, transport, service):
    await _roundtrip(bot, transport, ALLOWED, "hello agent")
    # typing indicator + mock reply
    assert transport.actions == [(ALLOWED, "typing")]
    assert transport.sent[-1] == (ALLOWED, "[mock:grok] hello agent")

    state = await service.store.get_tg_state(ALLOWED)
    assert state is not None and state[0] == "grok"


async def test_new_resets_conversation(bot, transport, service):
    await _roundtrip(bot, transport, ALLOWED, "first")
    state1 = await service.store.get_tg_state(ALLOWED)
    await _roundtrip(bot, transport, ALLOWED, "/new")
    state2 = await service.store.get_tg_state(ALLOWED)
    assert state1[1] != state2[1]  # new conversation id
    assert state1[0] == state2[0]  # same agent


async def test_unknown_command(bot, transport):
    await _roundtrip(bot, transport, ALLOWED, "/frobnicate")
    assert "Unknown command" in transport.sent[0][1]


async def test_offset_persisted_across_restart(config, service, transport):
    """C4: a restarted bot must not re-process already-handled updates."""
    bot1 = TelegramBot(config, service, transport=transport)
    transport.push(ALLOWED, "/help")
    assert await bot1.process_updates_once() == 1
    assert await service.store.get_state("tg_update_offset") == "2"

    # Simulate the duplicate delivery Telegram sends after a restart.
    transport.updates.append({
        "update_id": 1,
        "message": {"chat": {"id": ALLOWED}, "text": "/help"},
    })
    bot2 = TelegramBot(config, service, transport=transport)
    assert await bot2.process_updates_once() == 0  # dropped by stored offset
    assert len(transport.sent) == 1  # no double reply


async def test_offset_checkpointed_per_update(config, service, transport):
    """AB-4: the offset is saved after EACH update, not once per batch — a
    crash mid-batch must never redeliver an already-dispatched update."""
    saved: list[str] = []
    real_set_state = service.store.set_state

    async def spy(key: str, value: str) -> None:
        if key == "tg_update_offset":
            saved.append(value)
        await real_set_state(key, value)

    service.store.set_state = spy
    bot = TelegramBot(config, service, transport=transport)
    transport.push(ALLOWED, "/help")
    transport.push(ALLOWED, "/help")
    assert await bot.process_updates_once() == 2
    assert saved == ["2", "3"]  # one checkpoint per update, offset advancing


def test_chunk_text_short_passthrough():
    assert chunk_text("hi") == ["hi"]
    assert chunk_text("   ") == ["(empty reply)"]


def test_chunk_text_splits_on_newline():
    text = ("line\n" * 100).strip()
    chunks = chunk_text(text, limit=120)
    assert all(len(c) <= 120 for c in chunks)
    assert "\n".join(chunks).replace("\n\n", "\n") is not None
    assert "".join(c.replace("\n", "") for c in chunks) == text.replace("\n", "")


def test_chunk_text_hard_split_without_newlines():
    text = "x" * 250
    chunks = chunk_text(text, limit=100)
    assert [len(c) for c in chunks] == [100, 100, 50]


def test_chunk_text_fence_aware():
    """AB-34: avoid splitting inside a code fence when possible."""
    # A code block that fits within the limit — should stay whole.
    code = "```python\nx = 1\ny = 2\n```"
    text = f"Before text here\n{code}\nAfter text here"
    chunks = chunk_text(text, limit=80)
    # With limit=80, the whole thing fits in one chunk.
    assert len(chunks) == 1
    assert "```python" in chunks[0]
    assert chunks[0].count("```") == 2  # balanced

    # A longer text where the fence would be split naively.
    # The fence-aware logic backs up to before the fence if reasonable.
    long_before = "Line\n" * 10  # 50 chars
    text2 = f"{long_before}{code}\nAfter"
    chunks2 = chunk_text(text2, limit=60)
    # Each chunk should have balanced fences (0 or 2).
    for chunk in chunks2:
        fence_count = chunk.count("```")
        assert fence_count % 2 == 0, f"unbalanced fence in chunk: {chunk!r}"


async def test_help_mentions_stop(bot, transport):
    await _roundtrip(bot, transport, ALLOWED, "/help")
    assert "/stop" in transport.sent[0][1]


async def test_stop_without_active_chat(bot, transport):
    await _roundtrip(bot, transport, ALLOWED, "/stop")
    assert "No active chat" in transport.sent[0][1]


async def test_stop_with_nothing_running(bot, transport):
    await _roundtrip(bot, transport, ALLOWED, "hello")  # creates conversation
    await _roundtrip(bot, transport, ALLOWED, "/stop")
    assert "Nothing is running" in transport.sent[-1][1]


async def test_status_reports_warm_flag(bot, transport, config):
    config.agents[0].warm = True
    await _roundtrip(bot, transport, ALLOWED, "hello")
    await _roundtrip(bot, transport, ALLOWED, "/status")
    assert "Warm chat: on" in transport.sent[-1][1]


# -- machine sessions: /sessions + /attach (BL-027) ---------------------

class _FakeAdapter:
    """Injected in place of the real read-only session-store adapters."""

    def __init__(self, sessions):
        self._sessions = sessions

    def list_sessions(self, profile, limit=20):
        return self._sessions[:limit]


def _ext(sid: str, preview: str, active: bool = False) -> ExternalSession:
    return ExternalSession(
        kind="grok", session_id=sid, cwd="C:\\proj", preview=preview,
        updated_at="2026-07-29T03:00:00Z", turns=4, active_recently=active,
    )


@pytest.fixture
def sessions_bot(config, service, transport) -> TelegramBot:
    adapters = {"grok": _FakeAdapter([
        _ext("abc12345-dead-beef", "fix the login bug"),
        _ext("abd99999-feed-face", "write the deploy docs", active=True),
    ])}
    return TelegramBot(
        config, service, transport=transport, session_adapters=adapters
    )


async def test_help_mentions_sessions_and_attach(bot, transport):
    await _roundtrip(bot, transport, ALLOWED, "/help")
    text = transport.sent[0][1]
    assert "/sessions" in text and "/attach" in text


async def test_sessions_lists_machine_sessions(sessions_bot, transport):
    await _roundtrip(sessions_bot, transport, ALLOWED, "/sessions")
    text = transport.sent[0][1]
    assert "Machine sessions for grok" in text
    assert "abc12345" in text and "fix the login bug" in text
    assert "may be open in a TUI" in text  # active_recently flag
    assert "/attach" in text  # usage hint


async def test_sessions_empty_store(bot, transport):
    # Default bot has no injected adapters and mock kind has no real store
    # roots in tmp — but grok's real adapter would walk the home dir. Inject
    # an empty fake to stay hermetic.
    bot.session_adapters = {"grok": _FakeAdapter([])}
    await _roundtrip(bot, transport, ALLOWED, "/sessions")
    assert "No machine sessions found for grok" in transport.sent[0][1]


async def test_attach_by_number_binds_and_sets_state(
    sessions_bot, transport, service
):
    await _roundtrip(sessions_bot, transport, ALLOWED, "/attach 1")
    assert "Attached to abc12345" in transport.sent[-1][1]

    state = await service.store.get_tg_state(ALLOWED)
    assert state is not None and state[0] == "grok"
    conv = await service.store.get_conversation(state[1])
    assert conv.agent_session_id == "abc12345-dead-beef"
    assert conv.title == "fix the login bug"


async def test_attach_by_prefix_is_idempotent(sessions_bot, transport, service):
    await _roundtrip(sessions_bot, transport, ALLOWED, "/attach abc1")
    state1 = await service.store.get_tg_state(ALLOWED)
    await _roundtrip(sessions_bot, transport, ALLOWED, "/attach abc1")
    state2 = await service.store.get_tg_state(ALLOWED)
    assert state1[1] == state2[1]  # same bridge conversation reused

    # /sessions now flags the bound one
    await _roundtrip(sessions_bot, transport, ALLOWED, "/sessions")
    assert "attached" in transport.sent[-1][1]


async def test_attach_ambiguous_prefix(sessions_bot, transport):
    await _roundtrip(sessions_bot, transport, ALLOWED, "/attach ab")
    assert "matches 2 sessions" in transport.sent[0][1]


async def test_attach_no_match_and_usage(sessions_bot, transport):
    await _roundtrip(sessions_bot, transport, ALLOWED, "/attach zzz")
    assert "No machine session matches" in transport.sent[0][1]

    await _roundtrip(sessions_bot, transport, ALLOWED, "/attach")
    assert "Usage: /attach" in transport.sent[-1][1]


async def test_chat_after_attach_resumes_session(
    sessions_bot, transport, service
):
    await _roundtrip(sessions_bot, transport, ALLOWED, "/attach 1")
    await _roundtrip(sessions_bot, transport, ALLOWED, "continue please")
    assert transport.sent[-1] == (ALLOWED, "[mock:grok] continue please")

    state = await service.store.get_tg_state(ALLOWED)
    conv = await service.store.get_conversation(state[1])
    # mock runner echoes the sid it was given — the machine session survives
    assert conv.agent_session_id == "abc12345-dead-beef"
