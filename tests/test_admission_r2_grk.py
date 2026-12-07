"""Hermetic admission-lock failure-release tests (GRK/BLD task R2).

ChatService.start_turn holds an asyncio admission lock across validation,
persistence, and task registration. These tests prove the lock is released
when store validation raises or the coroutine is cancelled during validation,
so a later valid post on the same conversation can enter.
"""

import asyncio
from unittest.mock import AsyncMock

import pytest

_WAIT_S = 2.0
_DRAIN_S = 5.0
_VALID_TEXT = "r2 valid follow-up"


async def _drain_and_close(service) -> None:
    """Wait for any registered turn tasks, then close the service."""
    try:
        pending = [
            task
            for task in list(service._active_turns.values())
            if task is not None and not task.done()
        ]
        if pending:
            await asyncio.wait_for(
                asyncio.gather(*pending, return_exceptions=True),
                timeout=_DRAIN_S,
            )
    finally:
        await service.aclose()


async def _user_messages(store, conversation_id: str):
    messages = await store.list_messages(conversation_id)
    return [m for m in messages if m.role == "user"]


@pytest.mark.asyncio
async def test_store_validation_exception_releases_admission_lock(
    service, config, store, monkeypatch
) -> None:
    """GRK/BLD task R2: store validation exception releases the admission lock."""
    assert config.agent("grok") is not None
    conv = await service.start_conversation("grok", "web")
    cid = conv.id
    original_get = store.get_conversation
    try:
        monkeypatch.setattr(
            store,
            "get_conversation",
            AsyncMock(side_effect=RuntimeError("injected store validation failure")),
        )
        with pytest.raises(RuntimeError, match="injected store validation failure"):
            await asyncio.wait_for(
                service.start_turn(cid, "will-not-persist", allow_queue=False),
                timeout=_WAIT_S,
            )

        monkeypatch.setattr(store, "get_conversation", original_get)

        msg = await asyncio.wait_for(
            service.start_turn(cid, _VALID_TEXT, allow_queue=False),
            timeout=_WAIT_S,
        )
        assert msg is not None
        assert msg.content == _VALID_TEXT

        users = await _user_messages(store, cid)
        assert [m.content for m in users] == [_VALID_TEXT]
    finally:
        monkeypatch.setattr(store, "get_conversation", original_get)
        await _drain_and_close(service)


@pytest.mark.asyncio
async def test_cancellation_during_validation_releases_admission_lock(
    service, config, store, monkeypatch
) -> None:
    """GRK/BLD task R2: cancellation during validation releases the admission lock."""
    assert config.agent("grok") is not None
    conv = await service.start_conversation("grok", "web")
    cid = conv.id
    original_get = store.get_conversation
    entered = asyncio.Event()
    stall = asyncio.Event()
    blocked = None

    async def _block_get(conversation_id: str):
        entered.set()
        await stall.wait()
        return await original_get(conversation_id)

    try:
        monkeypatch.setattr(
            store,
            "get_conversation",
            AsyncMock(side_effect=_block_get),
        )
        blocked = asyncio.create_task(
            service.start_turn(cid, "cancelled-validation", allow_queue=False)
        )
        await asyncio.wait_for(entered.wait(), timeout=_WAIT_S)
        blocked.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(blocked, timeout=_WAIT_S)

        monkeypatch.setattr(store, "get_conversation", original_get)

        msg = await asyncio.wait_for(
            service.start_turn(cid, _VALID_TEXT, allow_queue=False),
            timeout=_WAIT_S,
        )
        assert msg is not None
        assert msg.content == _VALID_TEXT

        users = await _user_messages(store, cid)
        assert [m.content for m in users] == [_VALID_TEXT]
    finally:
        if blocked is not None and not blocked.done():
            blocked.cancel()
            try:
                await asyncio.wait_for(blocked, timeout=_WAIT_S)
            except (asyncio.CancelledError, asyncio.TimeoutError):
                pass
        stall.set()
        monkeypatch.setattr(store, "get_conversation", original_get)
        await _drain_and_close(service)
