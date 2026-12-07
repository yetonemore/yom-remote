"""P0 Stop-UI regressions for warm Codex (issue #5, 2026-09-02).

Live defect chain proven on Workstation d6a51be (conv 976d43539bf7):

1. ``runtime/capabilities.py`` had NO ``("codex", "warm")`` entry, so the
   active-turn manifest was all-false and ``_working.html`` never rendered
   ``btn-stop-bubble`` — the phone showed a live turn with no Stop control.
2. The stop ENDPOINT worked, but ``codex_warm.send()`` only checked cancel
   per notification: on a silent stream (long tool call) an accepted Stop
   never took effect — the turn hung 122s+ with zero evidence.

Covered here (PM's four required cases + the hang regressions):

- active turn   => Stop visible/enabled in the working bubble
- idle/finished => Stop absent from the render
- Stop          => typed cancelled state (F.CANCELLED end-to-end)
- next turn     => works immediately on the same conversation
- unit: silent-stream cancel unwinds promptly (defunct, CANCELLED)
- unit: interactive silent stream is not killed by a short wall
- unit: real SDK activity methods report progress zero-arg

Hermetic: TestClient + fake codex session (no app-server, no network).
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from agent_bridge.config import BridgeConfig
from agent_bridge.models import AgentProfile, TurnResult
from agent_bridge.runtime.failures import F
from agent_bridge.web.app import create_app


@pytest.fixture(autouse=True)
def _no_startup_reap(monkeypatch):
    monkeypatch.setenv("BRIDGE_REAP_ORPHANS", "0")


def _codex_agent(tmp_path) -> AgentProfile:
    return AgentProfile(
        id="codex", label="Codex", kind="codex", enabled=True,
        cwd=str(tmp_path), warm=True, timeout=300,
        permission_mode="dontAsk",
    )


def _config(tmp_path, agents) -> BridgeConfig:
    return BridgeConfig(
        provider_mode="live",
        data_dir=str(tmp_path / "data"),
        auth_token="stopui-token",
        agents=agents,
    )


class _FakeCodexSession:
    """Stand-in for CodexWarmSession (warm.py lazy-imports the class, so
    monkeypatching agent_bridge.codex_warm.CodexWarmSession redirects it).

    Scripted per send() from a class-level queue: "silent" blocks until
    request_cancel (the long tool turn with a quiet stream), "ok" completes
    immediately. Queue empty => "ok".
    """

    instances: list["_FakeCodexSession"] = []
    behaviors: list[str] = []

    def __init__(self, conversation_id, profile):
        self.conversation_id = conversation_id
        self.profile = profile
        self.session_id = ""
        self.alive = False
        self.busy = False
        self.defunct = False
        self.cancelled = False
        self.prompts: list[str] = []
        self._cancel_event = asyncio.Event()
        _FakeCodexSession.instances.append(self)

    async def start(self, agent_session_id: str = "") -> None:
        self.session_id = agent_session_id or "thread-fake-stopui"
        self.alive = True

    async def send(self, prompt, timeout, on_chunk=None, idle_timeout=0,
                   on_activity=None, sink=None) -> TurnResult:
        self.prompts.append(prompt)
        self.busy = True
        self.cancelled = False
        self._cancel_event.clear()
        started = time.monotonic()
        try:
            behaviors = _FakeCodexSession.behaviors
            behavior = behaviors.pop(0) if behaviors else "ok"
            if behavior == "silent":
                await self._cancel_event.wait()
                # Model the real post-cancel recycle: the warm manager will
                # close this session and thread_resume the same sid next turn.
                self.defunct = True
                return TurnResult(
                    ok=False, reply="", error="Turn cancelled.",
                    failure_class=F.CANCELLED,
                    agent_session_id=self.session_id,
                    duration_s=time.monotonic() - started,
                    exit_code=None, warm=True,
                )
            if behavior == "fail":
                # Genuine adapter failure — must still render as error.
                return TurnResult(
                    ok=False, reply="", error="adapter broke",
                    failure_class=F.ADAPTER_FAILURE,
                    agent_session_id=self.session_id,
                    duration_s=time.monotonic() - started,
                    exit_code=None, warm=True,
                )
            return TurnResult(
                ok=True, reply="second turn ok",
                agent_session_id=self.session_id,
                duration_s=time.monotonic() - started,
                exit_code=0, warm=True,
            )
        finally:
            self.busy = False

    async def request_cancel(self) -> None:
        self.cancelled = True
        self._cancel_event.set()

    def kill(self) -> None:
        self.defunct = True
        self.alive = False

    async def close(self) -> None:
        self.alive = False


@pytest.fixture
def fake_codex(monkeypatch):
    _FakeCodexSession.instances = []
    _FakeCodexSession.behaviors = []
    import agent_bridge.codex_warm as cw
    monkeypatch.setattr(cw, "CodexWarmSession", _FakeCodexSession)
    return _FakeCodexSession


def _wait_running(client, conv_url, timeout=5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if client.get(f"{conv_url}/turn").json()["state"] == "running":
            return
        time.sleep(0.02)
    raise AssertionError("turn never started")


def _wait_idle(client, conv_url, timeout=10.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if client.get(f"{conv_url}/turn").json()["state"] == "idle":
            return
        time.sleep(0.02)
    raise AssertionError("turn never went idle")


# --- PM case 1: active turn => Stop visible/enabled -------------------------


def test_active_codex_turn_renders_stop_button(tmp_path, fake_codex):
    fake_codex.behaviors = ["silent"]  # long tool turn, quiet stream
    config = _config(tmp_path, [_codex_agent(tmp_path)])
    with TestClient(create_app(config, skip_auth=True)) as client:
        r = client.post("/api/v1/conversations",
                        json={"agent_id": "codex", "title": "stop-ui"})
        conv_id = r.json()["id"]
        client.post(f"/api/v1/conversations/{conv_id}/messages",
                    json={"text": "run a long sleep command"})
        _wait_running(client, f"/c/{conv_id}")

        # API truth: caps ride inside turn_view while running.
        turn = client.get(f"/c/{conv_id}/turn").json()
        caps = (turn.get("turn") or {}).get("capabilities") or {}
        assert caps.get("can_stop") is True, (
            "codex/warm manifest must promise Stop (issue #5 root cause: "
            "the missing mode-table entry left this all-false)"
        )

        # Phone render truth: the working bubble carries the armed Stop.
        poll = client.get(f"/c/{conv_id}/new?after_id=0").text
        assert "btn-stop-bubble" in poll
        assert "armStop(this)" in poll
        assert '"can_stop": true' in poll
        assert "disabled" not in poll.split("btn-stop-bubble")[1][:200]

        client.post(f"/c/{conv_id}/stop")
        _wait_idle(client, f"/c/{conv_id}")


# --- PM case 2: idle/completed turn => Stop absent --------------------------


def test_idle_and_completed_codex_turns_render_no_stop(tmp_path, fake_codex):
    config = _config(tmp_path, [_codex_agent(tmp_path)])
    with TestClient(create_app(config, skip_auth=True)) as client:
        r = client.post("/api/v1/conversations",
                        json={"agent_id": "codex", "title": "stop-ui-idle"})
        conv_id = r.json()["id"]

        # Idle, never run: no working bubble, no Stop control anywhere.
        poll = client.get(f"/c/{conv_id}/new?after_id=0").text
        assert "btn-stop-bubble" not in poll

        # Completed turn: script an immediately-ok send.
        fake_codex.instances.clear()
        client.post(f"/api/v1/conversations/{conv_id}/messages",
                    json={"text": "quick turn"})
        _wait_running(client, f"/c/{conv_id}")
        _wait_idle(client, f"/c/{conv_id}")
        sess = fake_codex.instances[0]
        # BL-059 injects the self-kill ban ahead of the user's text.
        assert sess.prompts and sess.prompts[0].endswith("quick turn")

        # After completion the poll shows bubbles, never a Stop button.
        poll = client.get(f"/c/{conv_id}/new?after_id=0").text
        assert "btn-stop-bubble" not in poll

        # Idle API caps come from the same mode table (preference truth),
        # but with no open run there is nothing to stop.
        turn = client.get(f"/c/{conv_id}/turn").json()
        assert turn["state"] == "idle"
        assert turn["turn"] is None
        run = client.get(f"/api/v1/conversations/{conv_id}/run").json()
        assert run["run"]["semantic_state"] == "completed"


# --- PM case 3: Stop => typed cancelled state -------------------------------


def test_stop_on_active_codex_turn_yields_typed_cancelled(tmp_path, fake_codex):
    fake_codex.behaviors = ["silent"]
    config = _config(tmp_path, [_codex_agent(tmp_path)])
    with TestClient(create_app(config, skip_auth=True)) as client:
        r = client.post("/api/v1/conversations",
                        json={"agent_id": "codex", "title": "stop-ui-cancel"})
        conv_id = r.json()["id"]
        client.post(f"/api/v1/conversations/{conv_id}/messages",
                    json={"text": "run a long sleep command"})
        _wait_running(client, f"/c/{conv_id}")

        outcome = client.post(f"/api/v1/conversations/{conv_id}/stop").json()
        assert outcome["accepted"] is True
        assert outcome["cancelled"] is True
        assert outcome["degraded"] is False

        _wait_idle(client, f"/c/{conv_id}")

        # C3/B6: the durable run record carries the typed cancelled state.
        run = client.get(f"/api/v1/conversations/{conv_id}/run").json()
        assert run["run"]["semantic_state"] == "cancelled"
        kinds = [e["kind"] for e in run.get("events") or []]
        assert "cancelled" in kinds

        # The cancel actually reached the warm session (existing path:
        # service.stop_turn -> warm.cancel -> session.request_cancel), and
        # the session is recycled afterwards so the next message gets a fresh
        # AsyncThread via thread_resume(sid) instead of reusing a thread that
        # the real SDK can deadlock after interrupt.
        sess = fake_codex.instances[0]
        assert sess.cancelled is True
        assert sess.defunct is True


# --- PM case 4: immediate next turn works -----------------------------------


def test_next_turn_works_immediately_after_stop(tmp_path, fake_codex):
    fake_codex.behaviors = ["silent"]  # first turn hangs; rest complete ok
    config = _config(tmp_path, [_codex_agent(tmp_path)])
    with TestClient(create_app(config, skip_auth=True)) as client:
        r = client.post("/api/v1/conversations",
                        json={"agent_id": "codex", "title": "stop-ui-next"})
        conv_id = r.json()["id"]
        client.post(f"/api/v1/conversations/{conv_id}/messages",
                    json={"text": "run a long sleep command"})
        _wait_running(client, f"/c/{conv_id}")
        client.post(f"/api/v1/conversations/{conv_id}/stop")
        _wait_idle(client, f"/c/{conv_id}")

        # Very next message on the same conversation — no restart, no /new.
        client.post(f"/api/v1/conversations/{conv_id}/messages",
                    json={"text": "follow up please"})
        _wait_running(client, f"/c/{conv_id}")
        _wait_idle(client, f"/c/{conv_id}")

        # The cancelled session is recycled; the next message cold-starts a
        # fresh session via thread_resume(sid) — thread id (sid) continuity is
        # preserved, and the conversation does NOT require /new or a bridge
        # restart.
        assert len(fake_codex.instances) == 2
        sid0 = fake_codex.instances[0].session_id
        sid1 = fake_codex.instances[1].session_id
        assert sid0 == sid1, "thread_resume must preserve the Codex thread id"
        all_prompts = [p for s in fake_codex.instances for p in s.prompts]
        assert len(all_prompts) == 2
        msgs = client.get(
            f"/api/v1/conversations/{conv_id}/messages?after_id=0").json()
        # Successful replies persist as role "agent"; the stop bubble is a
        # neutral system "Turn stopped." (no "error:" prefix) — both must
        # be visible history.
        contents = "\n".join(
            str(m["content"]) for m in msgs["messages"])
        assert "second turn ok" in contents
        assert "Turn stopped." in contents


# --- unit regressions: the silent-stream hang (live 122s+ on d6a51be) -------


def _codex_profile() -> AgentProfile:
    return AgentProfile(
        id="codex", label="Codex", kind="codex", enabled=True,
        cwd="/tmp/test", model="", permission_mode="dontAsk",
        timeout=300, idle_timeout=0, extra_args=[], warm=True,
    )


def _mock_pool_with_handle(stream_factory):
    pool = MagicMock()
    pool.closed = False
    pool.client = AsyncMock()
    thread = AsyncMock()
    thread.id = "thread-stopui"
    pool.client.thread_start = AsyncMock(return_value=thread)
    handle = AsyncMock()
    handle.interrupt = AsyncMock()
    # Fresh generator per call: MagicMock caches side_effect results, so
    # passing the async-gen function directly would hand the consume loop
    # an already-exhausted generator.
    handle.stream = MagicMock(side_effect=lambda: stream_factory())
    thread.turn = AsyncMock(return_value=handle)
    return pool, handle


async def _silent_stream():
    """A long tool call: the wire is completely quiet — an unreachable
    yield makes this an async generator that NEVER produces an item, so
    the consume loop parks inside __anext__ (the live-hang condition)."""
    try:
        while True:
            await asyncio.sleep(0.01)
    finally:
        pass
    yield  # pragma: no cover — unreachable; generator syntax marker


@pytest.mark.usefixtures("requires_openai_codex")
@pytest.mark.asyncio
async def test_silent_stream_cancel_unwinds_promptly(monkeypatch):
    """The live hang: accepted Stop on a quiet stream must unwind in
    bounded time — interrupt, grace expiry, defunct, typed CANCELLED."""
    from agent_bridge import codex_warm as cw

    monkeypatch.setattr(cw, "_CANCEL_GRACE_S", 0.2)
    pool, handle = _mock_pool_with_handle(_silent_stream)

    with patch(
        "agent_bridge.codex_warm.CodexClientPool.instance",
        new_callable=lambda: AsyncMock(return_value=pool),
    ):
        sess = cw.CodexWarmSession("conv-hang", _codex_profile())
        await sess.start(agent_session_id="")
        task = asyncio.create_task(sess.send("long sleep", timeout=300))
        await asyncio.sleep(0.05)

        started = time.monotonic()
        await sess.request_cancel()
        result = await asyncio.wait_for(task, timeout=5.0)
        elapsed = time.monotonic() - started

    assert elapsed < 5.0
    assert result.ok is False
    assert result.failure_class == F.CANCELLED
    assert result.error == "Turn cancelled."
    assert result.exit_code is None
    # Teardown unconfirmed within grace -> never reuse this thread (AB-22).
    assert sess.defunct is True
    handle.interrupt.assert_awaited()


@pytest.mark.usefixtures("requires_openai_codex")
@pytest.mark.asyncio
async def test_request_cancel_returns_before_blocked_sdk_interrupt(monkeypatch):
    """Stop acceptance must not inherit an unbounded SDK interrupt await."""
    from agent_bridge import codex_warm as cw

    monkeypatch.setattr(cw, "_CANCEL_GRACE_S", 0.2)
    pool, handle = _mock_pool_with_handle(_silent_stream)
    release_interrupt = asyncio.Event()

    async def _blocked_interrupt():
        await release_interrupt.wait()

    handle.interrupt.side_effect = _blocked_interrupt
    with patch(
        "agent_bridge.codex_warm.CodexClientPool.instance",
        new_callable=lambda: AsyncMock(return_value=pool),
    ):
        sess = cw.CodexWarmSession("conv-blocked-interrupt", _codex_profile())
        await sess.start(agent_session_id="")
        turn = asyncio.create_task(sess.send("long sleep", timeout=300))
        await asyncio.sleep(0.05)

        await asyncio.wait_for(sess.request_cancel(), timeout=0.2)
        assert sess.cancelled is True
        assert not turn.done()

        release_interrupt.set()
        result = await asyncio.wait_for(turn, timeout=5.0)

    assert result.failure_class == F.CANCELLED
    handle.interrupt.assert_awaited_once()


@pytest.mark.usefixtures("requires_openai_codex")
@pytest.mark.asyncio
async def test_silent_stream_is_not_killed_by_short_wall():
    """Issue #25: interactive silent streams must wait for Stop / SDK end,
    not a generic Bridge wall."""
    from agent_bridge import codex_warm as cw

    pool, handle = _mock_pool_with_handle(_silent_stream)

    with patch(
        "agent_bridge.codex_warm.CodexClientPool.instance",
        new_callable=lambda: AsyncMock(return_value=pool),
    ):
        sess = cw.CodexWarmSession("conv-wall", _codex_profile())
        await sess.start(agent_session_id="")
        turn = asyncio.create_task(sess.send("long sleep", timeout=0.3))
        await asyncio.sleep(0.5)
        assert turn.done() is False
        await sess.request_cancel()
        result = await asyncio.wait_for(turn, timeout=5.0)

    assert result.ok is False
    assert result.failure_class == F.CANCELLED


@pytest.mark.usefixtures("requires_openai_codex")
@pytest.mark.asyncio
async def test_real_activity_methods_report_zero_arg():
    """SDK 0.147.0 activity notifications must reach on_activity() with
    zero args (the codebase-wide contract). The old ``command_exec`` prefix
    matched NONE of them and the one-arg call was a latent TypeError."""
    from openai_codex.generated.v2_all import (
        Turn as _Turn,
        TurnCompletedNotification as _TC,
        TurnStatus as _TS,
    )
    from agent_bridge import codex_warm as cw

    @dataclass
    class _N:
        method: str
        payload: Any = None

    @dataclass
    class _D:
        delta: str

    completed = _TC(
        thread_id="thread-act",
        turn=_Turn(id="turn-act", items=[], status=_TS.completed,
                   duration_ms=10),
    )
    notifications = [
        _N("item/started"),
        _N("command/exec/outputDelta"),
        _N("item/commandExecution/outputDelta"),
        _N("agent_message_delta", _D("hi")),
        _N("turn/completed", completed),
    ]

    async def _iter():
        for n in notifications:
            yield n

    pool = MagicMock()
    pool.closed = False
    pool.client = AsyncMock()
    thread = AsyncMock()
    thread.id = "thread-act"
    pool.client.thread_start = AsyncMock(return_value=thread)
    handle = AsyncMock()
    handle.interrupt = AsyncMock()
    handle.stream = MagicMock(return_value=_iter())
    thread.turn = AsyncMock(return_value=handle)

    hits: list[int] = []

    def on_activity() -> None:  # zero-arg on purpose: TypeError if violated
        hits.append(1)

    with patch(
        "agent_bridge.codex_warm.CodexClientPool.instance",
        new_callable=lambda: AsyncMock(return_value=pool),
    ):
        sess = cw.CodexWarmSession("conv-act", _codex_profile())
        await sess.start(agent_session_id="")
        result = await sess.send("do work", timeout=300,
                                 on_activity=on_activity)

    assert len(hits) == 3  # item/started + both exec output deltas
    assert result.ok is True
    assert result.reply == "hi"


# --- capability-table guard (the root cause itself) -------------------------


def test_codex_warm_manifest_promises_stop():
    from agent_bridge.runtime.capabilities import (
        capabilities_for_run, mode_capabilities,
    )

    caps = mode_capabilities("codex", "warm")
    assert caps["can_stop"] is True
    assert caps["can_resume_session"] is True
    assert caps["can_btw"] is True
    # Honest about what the SDK surface does not project today.
    assert caps["has_structured_progress"] is False
    assert caps["has_native_tail"] is False

    live = capabilities_for_run("codex", "warm")
    assert live["can_stop"] is True


# --- cancelled UI semantics (issue #5 phone acceptance finding) ------------
#
# Intentional operator Stop must NOT render as a red error card with Retry.
# Backend truth stays typed CANCELLED; only presentation changes.


def test_stop_bubble_is_neutral_not_error(tmp_path, fake_codex):
    """Operator Stop -> system bubble reads 'Turn stopped.', no 'error:'
    prefix, and the poll does NOT offer Retry."""
    fake_codex.behaviors = ["silent"]
    config = _config(tmp_path, [_codex_agent(tmp_path)])
    with TestClient(create_app(config, skip_auth=True)) as client:
        r = client.post("/api/v1/conversations",
                        json={"agent_id": "codex", "title": "stop-neutral"})
        conv_id = r.json()["id"]
        client.post(f"/api/v1/conversations/{conv_id}/messages",
                    json={"text": "run a long sleep command"})
        _wait_running(client, f"/c/{conv_id}")
        client.post(f"/api/v1/conversations/{conv_id}/stop")
        _wait_idle(client, f"/c/{conv_id}")

        # Persisted message content: neutral, no error: prefix.
        msgs = client.get(
            f"/api/v1/conversations/{conv_id}/messages?after_id=0").json()
        sys_msgs = [m for m in msgs["messages"] if m["role"] == "system"]
        assert len(sys_msgs) == 1
        assert sys_msgs[0]["content"] == "Turn stopped."
        assert not sys_msgs[0]["content"].startswith("error:")

        # Phone render: the poll HTML uses bubble-note (neutral), NOT
        # bubble-system (red error styling).
        poll = client.get(f"/c/{conv_id}/new?after_id=0").text
        assert "bubble-note" in poll
        assert "bubble-system" not in poll
        assert "Turn stopped." in poll

        # No Retry affordance for an intentional Stop — Edit last prompt instead.
        assert "Retry last message" not in poll
        assert "retry-row" not in poll
        assert "btn-edit-prompt" in poll
        assert "Edit prompt" in poll
        # The pencil attaches to the last USER bubble. :last-of-type matched
        # the last <div> (the "Turn stopped." row), so it silently never showed.
        assert ":last-of-type" not in poll
        assert "querySelectorAll('#messages .bubble-user')" in poll


def test_genuine_failure_still_renders_as_error_with_retry(tmp_path, fake_codex):
    """A non-CANCELLED failure (e.g. adapter error) must still render as a
    red error bubble with the 'error:' prefix and a Retry affordance."""
    fake_codex.behaviors = ["fail"]
    config = _config(tmp_path, [_codex_agent(tmp_path)])
    with TestClient(create_app(config, skip_auth=True)) as client:
        r = client.post("/api/v1/conversations",
                        json={"agent_id": "codex", "title": "genuine-fail"})
        conv_id = r.json()["id"]
        client.post(f"/api/v1/conversations/{conv_id}/messages",
                    json={"text": "trigger a failure"})
        _wait_running(client, f"/c/{conv_id}")
        _wait_idle(client, f"/c/{conv_id}")

        msgs = client.get(
            f"/api/v1/conversations/{conv_id}/messages?after_id=0").json()
        sys_msgs = [m for m in msgs["messages"] if m["role"] == "system"]
        assert len(sys_msgs) == 1
        assert sys_msgs[0]["content"].startswith("error:")

        poll = client.get(f"/c/{conv_id}/new?after_id=0").text
        assert "bubble-system" in poll
        assert "Retry last message" in poll


def test_cancelled_run_record_still_typed_cancelled(tmp_path, fake_codex):
    """Backend/durable truth: the runtime run record still carries
    semantic_state=cancelled and a CANCELLED event — only the phone-facing
    bubble text changed."""
    fake_codex.behaviors = ["silent"]
    config = _config(tmp_path, [_codex_agent(tmp_path)])
    with TestClient(create_app(config, skip_auth=True)) as client:
        r = client.post("/api/v1/conversations",
                        json={"agent_id": "codex", "title": "cancel-typed"})
        conv_id = r.json()["id"]
        client.post(f"/api/v1/conversations/{conv_id}/messages",
                    json={"text": "run a long sleep command"})
        _wait_running(client, f"/c/{conv_id}")
        client.post(f"/api/v1/conversations/{conv_id}/stop")
        _wait_idle(client, f"/c/{conv_id}")

        run = client.get(f"/api/v1/conversations/{conv_id}/run").json()
        assert run["run"]["semantic_state"] == "cancelled"
        kinds = [e["kind"] for e in run.get("events") or []]
        assert "cancelled" in kinds
