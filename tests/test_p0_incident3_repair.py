"""Bounded repair for P0 incident #3 — persist reply before ExecutionHost reap.

Hermetic: no live :8765, no vendor CLIs.
"""
from __future__ import annotations

import json

import pytest


class _Handle:
    def __init__(self) -> None:
        self.reaped = False

    def reap_on_completion(self) -> None:
        self.reaped = True


@pytest.mark.asyncio
async def test_persist_then_reap_writes_agy_reply_before_reap():
    from agent_bridge.runner import persist_then_reap

    order: list[str] = []
    handle = _Handle()

    async def persist(reply: str) -> None:
        assert handle.reaped is False
        order.append(reply)

    stdout = json.dumps({
        "event": "result",
        "result": {
            "status": "SUCCESS",
            "response": "AG: Loaded Yom Remote and finished the gate.",
        },
    })
    await persist_then_reap(handle, stdout, "agy", persist)
    assert order == ["AG: Loaded Yom Remote and finished the gate."]
    assert handle.reaped is True


@pytest.mark.asyncio
async def test_persist_then_reap_still_reaps_when_no_callback():
    from agent_bridge.runner import persist_then_reap

    handle = _Handle()
    await persist_then_reap(handle, "plain text", "grok", None)
    assert handle.reaped is True
