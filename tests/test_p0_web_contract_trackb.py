"""Track B web/API contract tests — C2/C3/B6 over real routes.

TestClient runs the app lifespan on a throwaway store; BRIDGE_REAP_ORPHANS=0
keeps the startup reaper out of the test. No hosted :8765 is touched.
"""

from __future__ import annotations

import asyncio
import os
import re
import sys
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from agent_bridge.config import BridgeConfig
from agent_bridge.models import AgentProfile, Channel
from agent_bridge.web.app import create_app


@pytest.fixture(autouse=True)
def _no_startup_reap(monkeypatch):
    monkeypatch.setenv("BRIDGE_REAP_ORPHANS", "0")


def _config(tmp_path, agents) -> BridgeConfig:
    return BridgeConfig(
        provider_mode="live",
        data_dir=str(tmp_path / "data"),
        auth_token="trackb-token",
        agents=agents,
    )


def _slow_generic(tmp_path, sleep_s: float = 4.0) -> AgentProfile:
    return AgentProfile(
        id="g", label="G", kind="generic", cwd=str(tmp_path),
        command=[sys.executable, "-c",
                 f"import time; time.sleep({sleep_s}); print('done')"],
        timeout=30,
    )


def _wait_running(client, conv_url, timeout=5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if client.get(f"{conv_url}/turn").json()["state"] == "running":
            return
        time.sleep(0.02)
    raise AssertionError("turn never started")


def _wait_idle(client, conv_url, timeout=15.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if client.get(f"{conv_url}/turn").json()["state"] == "idle":
            return
        time.sleep(0.02)
    raise AssertionError("turn never went idle")


def test_stop_route_contract_shapes(tmp_path):
    config = _config(tmp_path, [_slow_generic(tmp_path)])
    with TestClient(create_app(config, skip_auth=True)) as client:
        r = client.post("/new", data={"agent_id": "g"},
                        follow_redirects=False)
        conv_url = r.headers["location"]

        client.post(f"{conv_url}/send", data={"text": "go"},
                    headers={"HX-Request": "true"})
        _wait_running(client, conv_url)

        turn = client.get(f"{conv_url}/turn").json()
        gen = turn["generation"]
        run_id = (turn.get("turn") or {}).get("run_id") or ""

        # Stale fence → explicit refusal with current identity.
        stale = client.post(f"{conv_url}/stop?generation={gen - 1}").json()
        assert stale["accepted"] is False
        assert stale["cancelled"] is False
        assert stale["reason"]
        assert stale["generation"] == gen

        # Current fence → accepted.
        ok = client.post(
            f"{conv_url}/stop?generation={gen}&run_id={run_id}"
        ).json()
        assert ok["accepted"] is True
        assert ok["degraded"] is False
        assert "degraded" in ok

        # Stop when nothing runs → visible reason, never a silent 200 kill.
        _wait_idle(client, conv_url)
        none_outcome = client.post(f"{conv_url}/stop").json()
        assert none_outcome["accepted"] is False
        assert none_outcome["reason"] == "no active run"


def test_api_stop_and_run_endpoints(tmp_path):
    config = _config(tmp_path, [_slow_generic(tmp_path)])
    with TestClient(create_app(config, skip_auth=True)) as client:
        r = client.post("/api/v1/conversations",
                        json={"agent_id": "g", "title": "api"})
        conv_id = r.json()["id"]

        client.post(f"/api/v1/conversations/{conv_id}/messages",
                    json={"text": "go"})
        _wait_running(client, f"/c/{conv_id}")

        stale = client.post(
            f"/api/v1/conversations/{conv_id}/stop?generation=0"
        ).json()
        assert stale["accepted"] is False
        assert stale["reason"]

        ok = client.post(f"/api/v1/conversations/{conv_id}/stop").json()
        assert ok["accepted"] is True
        assert ok["degraded"] is False
        _wait_idle(client, f"/c/{conv_id}")

        # B6: after the turn, /run replays durable milestones.
        run = client.get(f"/api/v1/conversations/{conv_id}/run").json()
        assert run.get("run") is not None
        assert run["run"]["semantic_state"] in ("cancelled", "completed")


def test_btw_refused_when_session_cannot_service(tmp_path):
    """C2: generic surfaces have no session continuity — BTW must be refused
    server-side even if a client sends it."""
    config = _config(tmp_path, [_slow_generic(tmp_path, sleep_s=3.0)])
    with TestClient(create_app(config, skip_auth=True)) as client:
        r = client.post("/new", data={"agent_id": "g"},
                        follow_redirects=False)
        conv_url = r.headers["location"]
        client.post(f"{conv_url}/send", data={"text": "go"},
                    headers={"HX-Request": "true"})
        _wait_running(client, conv_url)

        resp = client.post(f"{conv_url}/send",
                           data={"text": "side note", "btw": "1"},
                           headers={"HX-Request": "true"})
        body = resp.text
        assert "cannot queue BTW" in body
        _wait_idle(client, conv_url)
        # The queued text must NOT have run as a second turn.
        conv_page = client.get(conv_url).text
        assert "side note" not in conv_page or "cannot queue BTW" in conv_page


def test_chat_page_seeds_capabilities(tmp_path):
    config = _config(tmp_path, [_slow_generic(tmp_path, sleep_s=0.1)])
    with TestClient(create_app(config, skip_auth=True)) as client:
        r = client.post("/new", data={"agent_id": "g"},
                        follow_redirects=False)
        conv_url = r.headers["location"]
        page = client.get(conv_url).text
        # C2: capability manifest is server-rendered for the JS controls.
        assert "var CAPS0 =" in page
        assert '"can_stop"' in page
        # The global preference is not an active promise on generic sessions.
        assert 'title="Unavailable for this session"' in page
        assert 'aria-disabled="true"' in page


def test_working_instrument_gates_stop_button(tmp_path):
    """B8/C2: the Stop button renders from capabilities — and the instrument
    carries the run fence + manifest for the JS."""
    config = _config(tmp_path, [_slow_generic(tmp_path, sleep_s=3.0)])
    with TestClient(create_app(config, skip_auth=True)) as client:
        r = client.post("/new", data={"agent_id": "g"},
                        follow_redirects=False)
        conv_url = r.headers["location"]
        client.post(f"{conv_url}/send", data={"text": "go"},
                    headers={"HX-Request": "true"})
        _wait_running(client, conv_url)
        poll = client.get(f"{conv_url}/new?after_id=0").text
        # generic can_stop=True → button present with fence attributes.
        assert "btn-stop-bubble" in poll
        assert "data-generation" in poll
        assert "data-caps" in poll
        # Events panel: collapsed by default, user-toggle markup present.
        assert 'data-turn-events' in poll
        assert 'class="turn-details-chevron"' in poll
        assert 'class="turn-details-body"' in poll
        assert "<summary>" in poll and "Events" in poll
        assert 'data-turn-events open' not in poll
        assert "turn-progress-line" in poll or "turn-state" in poll
        assert "turn-tail" in poll or "turn-events" in poll
        # Same stamp the chat page applies on htmx:beforeSwap when expanded.
        stamped = poll.replace(
            '<details class="turn-details" data-turn-events>',
            '<details class="turn-details" data-turn-events open>',
        )
        assert 'data-turn-events open>' in stamped
        client.post(f"{conv_url}/stop")
        _wait_idle(client, conv_url)


def test_events_panel_sticky_across_poll_swap_contract():
    """Phone UX: Events expand is user-sticky; poll swap must not reset it.

    File-level contract — no live :8765. JS holds eventsOpen like stopArmed.
    """
    root = Path(__file__).resolve().parents[1]
    working = (root / "src/agent_bridge/web/templates/_working.html").read_text(
        encoding="utf-8"
    )
    chat = (root / "src/agent_bridge/web/templates/chat.html").read_text(
        encoding="utf-8"
    )
    css = (root / "src/agent_bridge/web/static/style.css").read_text(encoding="utf-8")

    assert 'data-turn-events' in working
    assert "turn-details-chevron" in working
    assert "turn-details-body" in working
    assert "btn-stop-bubble" in working
    assert "turn-progress-line" in working
    assert '{% include "_events_body.html" %}' in working
    events_body = (root / "src/agent_bridge/web/templates/_events_body.html").read_text(
        encoding="utf-8"
    )
    assert "turn-tail" in events_body
    assert "turn-events" in events_body
    assert working.count('<details class="turn-details"') == 1
    assert 'data-turn-events open' not in working
    assert "data-completed-events" not in working

    assert "var eventsOpen = false" in chat
    assert "function rememberEventsOpen" in chat
    assert "function restoreEventsOpen" in chat
    assert "restoreEventsOpen()" in chat
    assert "rememberEventsOpen()" in chat
    assert "<details class=\"turn-details\" data-turn-events open>" in chat
    assert "e.target.matches('#turn-poll details.turn-details')" in chat

    body_block = css.split(".turn-details-body {", 1)[1].split("}", 1)[0]
    assert "max-height: 50vh" in body_block
    assert "overflow-y: auto" in body_block
    details_block = css.split(".turn-details {", 1)[1].split("}", 1)[0]
    assert "max-width: 100%" in details_block
    assert "min-width: 0" in details_block
    events_li = css.split(".turn-events > li {", 1)[1].split("}", 1)[0]
    assert "overflow-wrap: anywhere" in events_li
    tail_block = css.split(".turn-tail {", 1)[1].split("}", 1)[0]
    assert "overflow: auto" not in tail_block
    assert "max-height" not in tail_block
    assert "overflow-wrap: anywhere" in tail_block
    summary_block = css.split(".turn-details > summary {", 1)[1].split("}", 1)[0]
    assert "min-height: 44px" in summary_block
    assert "turn-details-chevron" in css
    assert ".turn-details[open] > summary .turn-details-chevron" in css
    assert "e.target.matches('#turn-poll details.turn-details')" in chat
    assert "btn-stop-bubble" in working


def test_completed_bubble_keeps_linked_events(tmp_path):
    """Completed agent bubble exposes Events for its exact run; reload-safe."""
    config = _config(tmp_path, [_slow_generic(tmp_path, sleep_s=0.1)])
    with TestClient(create_app(config, skip_auth=True)) as client:
        r = client.post("/new", data={"agent_id": "g"},
                        follow_redirects=False)
        conv_url = r.headers["location"]
        conv_id = conv_url.rsplit("/", 1)[-1]
        client.post(f"{conv_url}/send", data={"text": "go"},
                    headers={"HX-Request": "true"})
        _wait_idle(client, conv_url)

        page = client.get(conv_url).text
        assert 'class="btn-stop-bubble"' not in page
        assert 'id="turn-poll"' not in page
        assert "data-completed-events" in page
        match = re.search(
            r'hx-get="(/c/' + re.escape(conv_id) + r'/messages/\d+/events)"',
            page,
        )
        assert match, page
        events_path = match.group(1)
        events = client.get(events_path)
        assert events.status_code == 200
        assert "turn-events" in events.text
        assert 'class="btn-stop-bubble"' not in events.text

        again = client.get(conv_url).text
        assert events_path in again
        assert again.count("data-completed-events") == 1

        r2 = client.post("/new", data={"agent_id": "g"},
                         follow_redirects=False)
        other = r2.headers["location"]
        msg_id = events_path.rsplit("/", 2)[1]
        denied = client.get(f"{other}/messages/{msg_id}/events")
        assert denied.status_code == 404
        assert "No events for this message" in denied.text


def test_unlinked_historical_message_has_no_events(tmp_path):
    from agent_bridge.store import ConversationStore

    config = _config(tmp_path, [_slow_generic(tmp_path, sleep_s=0.1)])

    async def seed() -> str:
        store = ConversationStore(config.db_path)
        await store.init()
        conv = await store.create_conversation("g", Channel.WEB.value, "old")
        await store.add_message(conv.id, "user", "hi")
        await store.add_message(conv.id, "agent", "hello without a run")
        await store.close()
        return conv.id

    conv_id = asyncio.run(seed())
    with TestClient(create_app(config, skip_auth=True)) as client:
        page = client.get(f"/c/{conv_id}").text
        assert "hello without a run" in page
        assert "data-completed-events" not in page
        denied = client.get(f"/c/{conv_id}/messages/1/events")
        assert denied.status_code == 404


def test_runtime_endpoint_durable_fallback(tmp_path):
    config = _config(tmp_path, [_slow_generic(tmp_path, sleep_s=0.1)])
    with TestClient(create_app(config, skip_auth=True)) as client:
        r = client.post("/new", data={"agent_id": "g"},
                        follow_redirects=False)
        conv_url = r.headers["location"]
        client.post(f"{conv_url}/send", data={"text": "go"},
                    headers={"HX-Request": "true"})
        _wait_idle(client, conv_url)
        # Live run exists (terminal) → replay works from the registry.
        payload = client.get(f"{conv_url}/runtime").json()
        assert payload.get("run") is not None
