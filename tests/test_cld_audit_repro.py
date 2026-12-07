"""CLD audit 2026-09-28 — reproductions (uncommitted, isolated worktree).

Each test asserts the CORRECT behaviour, so a failure == defect reproduced.
Hermetic: mock provider, tmp SQLite, no ports.
"""

from __future__ import annotations

import asyncio
import re

import pytest
from fastapi.testclient import TestClient

from agent_bridge.models import Role
from agent_bridge.web.app import create_app

TOKEN = "test-token"


def _conv(client) -> tuple[str, str]:
    client.get(f"/?token={TOKEN}")
    r = client.post("/new", data={"agent_id": "grok"})
    url = str(r.url)
    return url, url.rsplit("/", 1)[1]


def _send(client, url, text, **extra):
    return client.post(f"{url}/send", data={"text": text, **extra},
                       headers={"HX-Request": "true"})


def _wait_idle(client, url):
    import time
    end = time.monotonic() + 5
    while time.monotonic() < end:
        if client.get(f"{url}/turn").json()["state"] == "idle":
            return
        time.sleep(0.02)
    raise AssertionError("never idle")


# D1: stale "error:" row makes Retry re-offer the LATEST (successful) prompt.
def test_retry_not_offered_after_later_successful_turn(config):
    with TestClient(create_app(config)) as client:
        url, cid = _conv(client)
        store = client.app.state.store

        async def seed():
            await store.add_message(cid, Role.USER.value, "first prompt")
            await store.add_message(cid, Role.SYSTEM.value, "error: boom")
        client.portal.call(seed)
        _send(client, url, "second prompt")      # succeeds (mock echo)
        _wait_idle(client, url)
        r = client.get(f"{url}/new?after_id=0")
        assert "[mock:grok] second prompt" in r.text
        # Correct: the last turn succeeded -> no Retry chip.
        assert "Retry last message" not in r.text, (
            "Retry chip re-offers 'second prompt' because the old error row "
            "is still the newest SYSTEM row (routes.py new_messages)"
        )


# D2: overlapping pollers — an older poller re-renders rows the /send
# response already rendered; bubbles carry no id so the client cannot dedupe.
def test_old_poller_does_not_rerender_rows_owned_by_send(config):
    with TestClient(create_app(config)) as client:
        url, cid = _conv(client)
        r1 = _send(client, url, "turn one")
        old_after = re.search(r"after_id=(\d+)", r1.text).group(1)
        _wait_idle(client, url)
        # Client's 2s poller has not fired yet; user sends the next turn.
        r2 = _send(client, url, "turn two")
        assert "turn two" in r2.text and 'id="turn-poll"' in r2.text
        _wait_idle(client, url)
        # The old poller (still in DOM) now fires with its stale after_id.
        old = client.get(f"{url}/new?after_id={old_after}")
        new_after = re.search(r"after_id=(\d+)", r2.text).group(1)
        new = client.get(f"{url}/new?after_id={new_after}")
        both = old.text.count("[mock:grok] turn two") + new.text.count(
            "[mock:grok] turn two")
        has_ids = "data-msg-id" in old.text
        assert both == 1 or has_ids, (
            f"final reply rendered {both}x across the two live pollers and "
            "bubbles have no data-msg-id for client dedupe"
        )


# D3: double-submit race — two concurrent /send for one idle chat both pass
# the route's was_running check (routes.py send_message) before start_turn
# registers its task (service.py start_turn awaits 3x first). No idempotency
# key exists, so a double tap / resend starts two turns.
async def test_concurrent_double_send_starts_one_turn(service, store):
    conv = await store.create_conversation("grok", "web")
    cid = conv.id

    async def route_like():  # mirrors routes.send_message, no files/btw
        if service.turn_running(cid):
            return None
        return await service.start_turn(cid, "same")

    await asyncio.gather(route_like(), route_like(), return_exceptions=True)
    for _ in range(250):
        if not service.turn_running(cid):
            break
        await asyncio.sleep(0.02)
    msgs = await store.list_messages(cid)
    users = [m for m in msgs if m.role == "user"]
    agents = [m for m in msgs if m.role == "agent"]
    assert len(users) == 1 and len(agents) == 1, (
        f"double-tap produced {len(users)} user rows and "
        f"{len(agents)} agent replies"
    )


# D4: /new reads messages BEFORE checking turn_running. If the turn persists
# its reply and finishes in that gap, the response has no reply AND no
# poller — the phone shows nothing until a manual reload.
def test_poll_never_drops_reply_when_turn_finishes_mid_request(config):
    with TestClient(create_app(config)) as client:
        url, cid = _conv(client)
        store = client.app.state.store
        svc = client.app.state.service
        state = {"running": True, "calls": 0}
        real_list = store.list_messages

        async def racing_list(conv_id, *a, **kw):
            rows = await real_list(conv_id, *a, **kw)
            state["calls"] += 1
            if state["calls"] == 1:
                # turn lands its reply and completes right after the SELECT
                await store.add_message(cid, "agent", "FINAL REPLY")
                state["running"] = False
            return rows

        async def seed():
            await store.add_message(cid, "user", "q")
        client.portal.call(seed)
        store.list_messages = racing_list
        svc.turn_running = lambda _cid: state["running"]
        r = client.get(f"{url}/new?after_id=1")
        assert "FINAL REPLY" in r.text or 'id="turn-poll"' in r.text, (
            "poll returned neither the reply nor a follow-up poller"
        )
