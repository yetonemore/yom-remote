"""ChatService — persistence, titling, session continuity, error paths."""

from __future__ import annotations

import asyncio
import time

import pytest

from agent_bridge.models import Channel, Conversation, Role, TurnResult
from agent_bridge.service import _LOCK_PRUNE_THRESHOLD, ChatService


async def test_send_persists_turn(service):
    conv = await service.start_conversation("grok", Channel.WEB.value)
    result = await service.send(conv.id, "first question")
    assert result.ok

    messages = await service.store.list_messages(conv.id)
    assert [(m.role, m.content) for m in messages] == [
        ("user", "first question"),
        ("agent", "[mock:grok] first question"),
    ]

    # first message became the title; session id persisted
    got = await service.store.get_conversation(conv.id)
    assert got.title == "first question"
    assert got.agent_session_id.startswith("mock-")


class _SameReplyRunner:
    mock_mode = True

    def available(self, profile):
        return True

    async def run_turn(self, profile, prompt, agent_session_id="", on_proc=None, **kw):
        on_reply_ready = kw.get("on_reply_ready")
        reply = "same final"
        if on_reply_ready is not None:
            await on_reply_ready(reply)
        return TurnResult(
            ok=True, reply=reply, agent_session_id=agent_session_id or "sid",
        )


async def test_two_runs_same_final_each_persist_one_terminal(service):
    """BL-148: identical finals on two runs are two durable rows, not one."""
    service.runner = _SameReplyRunner()
    conv = await service.start_conversation("grok", Channel.WEB.value)
    await service.send(conv.id, "one")
    await service.send(conv.id, "two")
    agents = [
        m for m in await service.store.list_messages(conv.id) if m.role == "agent"
    ]
    assert len(agents) == 2
    assert [m.content for m in agents] == ["same final", "same final"]
    assert agents[0].run_id
    assert agents[1].run_id
    assert agents[0].run_id != agents[1].run_id


async def test_persist_then_reap_same_run_does_not_duplicate(service):
    """Issue #28: persist-before-reap + finish of one run writes one agent row."""
    service.runner = _SameReplyRunner()
    conv = await service.start_conversation("grok", Channel.WEB.value)
    await service.send(conv.id, "hello")
    agents = [
        m for m in await service.store.list_messages(conv.id) if m.role == "agent"
    ]
    assert len(agents) == 1
    assert agents[0].content == "same final"
    assert agents[0].run_id


async def test_queued_btw_does_not_defeat_run_fence(service):
    """BTW user row after persist-then-reap must not insert a second terminal."""
    conv = await service.start_conversation("grok", Channel.WEB.value)

    class _BtwRunner:
        mock_mode = True

        def available(self, profile):
            return True

        async def run_turn(
            self, profile, prompt, agent_session_id="", on_proc=None, **kw
        ):
            on_reply_ready = kw.get("on_reply_ready")
            reply = "same final"
            if on_reply_ready is not None:
                await on_reply_ready(reply)
            await service.store.add_message(conv.id, Role.USER.value, "btw")
            return TurnResult(
                ok=True, reply=reply, agent_session_id="sid",
            )

    service.runner = _BtwRunner()
    await service.send(conv.id, "hello")
    msgs = await service.store.list_messages(conv.id)
    agents = [m for m in msgs if m.role == "agent"]
    users = [m for m in msgs if m.role == "user"]
    assert len(agents) == 1
    assert [m.content for m in users] == ["hello", "btw"]


class _TelemetryFailRunner:
    mock_mode = True

    def available(self, profile):
        return True

    async def run_turn(self, profile, prompt, agent_session_id="", on_proc=None):
        return TurnResult(
            ok=False,
            reply="",
            agent_session_id=agent_session_id or "sid",
            error='process_alive true native_output {"event":"step_update"}',
        )


async def test_failure_bubble_does_not_leak_runtime_telemetry(service):
    """Issue #32: phone error text must not contain internal event dumps."""
    service.runner = _TelemetryFailRunner()
    conv = await service.start_conversation("grok", Channel.WEB.value)
    result = await service.send(conv.id, "agy please")
    assert not result.ok
    assert "process_alive" not in (result.error or "")
    messages = await service.store.list_messages(conv.id)
    errors = [m.content for m in messages if m.role == "system"]
    assert errors
    assert all("process_alive" not in c for c in errors)
    assert all("native_output" not in c for c in errors)
    assert any(c.startswith("error:") for c in errors)
    assert any("Retry" in c for c in errors)


class _CountingRunner:
    mock_mode = True
    calls = 0

    def available(self, profile):
        return True

    async def run_turn(self, profile, prompt, agent_session_id="", on_proc=None):
        type(self).calls += 1
        return TurnResult(
            ok=True, reply=f"ran {prompt}", agent_session_id="sid-1",
        )


async def test_reopen_session_does_not_replay_turn(service):
    """BL-162: tapping an existing chat loads it; it must not re-run the CLI."""
    _CountingRunner.calls = 0
    service.runner = _CountingRunner()
    conv = await service.start_conversation("grok", Channel.WEB.value)
    await service.send(conv.id, "one")
    assert _CountingRunner.calls == 1
    reopen = await service.reopen_session(conv.id)
    assert reopen.ok
    assert reopen.replayed is False
    assert reopen.conversation is not None
    assert reopen.conversation.id == conv.id
    assert _CountingRunner.calls == 1
    msgs = await service.store.list_messages(conv.id)
    agents = [m for m in msgs if m.role == "agent"]
    assert len(agents) == 1


async def test_reopen_missing_conversation_is_back_not_offline(service):
    reopen = await service.reopen_session("missing-id")
    assert not reopen.ok
    assert reopen.reason == "not_found"
    assert reopen.back is True
    assert reopen.retry is False
    assert reopen.replayed is False


async def test_reopen_unavailable_store_is_retry_and_back(service):
    """BL-162 / #26: wedged store is not 'machine offline'."""
    service.note_db_ok(False)
    reopen = await service.reopen_session("any")
    assert not reopen.ok
    assert reopen.reason == "unavailable"
    assert reopen.retry is True
    assert reopen.back is True
    snap = service.availability_snapshot()
    assert snap["host_online"] is True
    assert snap["bridge"] == "degraded"


async def test_duplicate_error_row_same_run_is_not_reinserted(service):
    conv = await service.start_conversation("grok", Channel.WEB.value)
    await service.store.add_message(conv.id, Role.USER.value, "fail once")
    run_id = "run-err-same"
    err_text = "error: The agent did not return a usable reply. Retry the last message."
    await service.store.add_message(
        conv.id, Role.SYSTEM.value, err_text, run_id=run_id
    )
    assert await service._already_persisted_terminal(
        conv.id, Role.SYSTEM.value, err_text, run_id=run_id
    )
    if not await service._already_persisted_terminal(
        conv.id, Role.SYSTEM.value, err_text, run_id=run_id
    ):
        await service.store.add_message(
            conv.id, Role.SYSTEM.value, err_text, run_id=run_id
        )
    errors = [
        m for m in await service.store.list_messages(conv.id) if m.role == "system"
    ]
    assert len(errors) == 1


async def test_two_failed_runs_same_error_each_persist(service):
    service.runner = _TelemetryFailRunner()
    conv = await service.start_conversation("grok", Channel.WEB.value)
    await service.send(conv.id, "a")
    await service.send(conv.id, "b")
    errors = [
        m for m in await service.store.list_messages(conv.id)
        if m.role == "system" and m.content.startswith("error:")
    ]
    assert len(errors) == 2
    assert errors[0].run_id
    assert errors[1].run_id
    assert errors[0].run_id != errors[1].run_id


async def test_reopen_wedged_store_times_out_retry_back(service):
    async def hang(_cid):
        await asyncio.sleep(30)

    service.store.get_conversation = hang
    reopen = await service.reopen_session("any", timeout_s=0.05)
    assert not reopen.ok
    assert reopen.reason == "unavailable"
    assert reopen.retry is True
    assert reopen.back is True
    assert reopen.replayed is False
    snap = service.availability_snapshot()
    assert snap["host_online"] is True


async def test_probe_health_sync_does_not_note_loop_beat_on_caller_thread(service):
    frozen = time.monotonic() - 999
    with service._avail_lock:
        service._last_loop_beat = frozen
    service.bind_serving_loop(None)
    snap = service.probe_health_sync(timeout_s=0.2)
    with service._avail_lock:
        assert service._last_loop_beat == frozen
    assert snap["host_online"] is True
    assert snap["db_ok"] is True
    assert snap["loop_ok"] is True
    assert snap["bridge"] == "ok"


async def test_probe_health_degraded_when_loop_callback_never_runs(service):
    class DeadLoop:
        def is_closed(self):
            return False

        def call_soon_threadsafe(self, fn, *a, **k):
            return None

    service.bind_serving_loop(DeadLoop())
    try:
        snap = service.probe_health_sync(timeout_s=0.2)
        assert snap["db_ok"] is True
        assert snap["loop_ok"] is False
        assert snap["host_online"] is True
        assert snap["bridge"] == "degraded"
        assert snap["ok"] is False
    finally:
        service.bind_serving_loop(None)


async def test_loop_lag_dump_when_fake_loop_blocked_4s(service, tmp_path):
    """A beat that never runs is dumped from a daemon thread, not the loop."""
    service.config.loop_lag_dump = True
    service.config.loop_lag_threshold_s = 3.0

    class Blocked:
        def __init__(self):
            self.calls = 0
            self.ran = 0

        def is_closed(self):
            return False

        def call_soon_threadsafe(self, fn, *a, **k):
            self.calls += 1
            return None

    blocked = Blocked()
    service.bind_serving_loop(blocked)
    try:
        await asyncio.sleep(5.2)
        logs = sorted((tmp_path / "logs").glob("loop-lag-*.log"))
        assert blocked.calls >= 1
        assert blocked.ran == 0
        assert len(logs) == 1
        text = logs[0].read_text(encoding="utf-8", errors="replace")
        assert "File " in text
    finally:
        service.bind_serving_loop(None)


def test_loop_lag_dump_keeps_at_most_50_files(service, tmp_path):
    service.config.loop_lag_dump = True
    for _ in range(55):
        service._dump_loop_lag(4.0)
    logs = list((tmp_path / "logs").glob("loop-lag-*.log"))
    assert len(logs) == 50


async def test_loop_lag_dump_disabled_does_not_start_a_thread(service):
    service.config.loop_lag_dump = False
    service.bind_serving_loop(asyncio.get_running_loop())
    try:
        assert service._loop_lag_thread is None
    finally:
        service.bind_serving_loop(None)


async def test_send_reuses_agent_session(service):
    conv = await service.start_conversation("claude", Channel.WEB.value)
    r1 = await service.send(conv.id, "one")
    r2 = await service.send(conv.id, "two")
    assert r1.agent_session_id == r2.agent_session_id


async def test_send_unknown_conversation(service):
    result = await service.send("nope", "hello")
    assert not result.ok
    assert "not found" in result.error.lower()


async def test_start_conversation_unknown_agent(service):
    with pytest.raises(ValueError):
        await service.start_conversation("ghost", Channel.WEB.value)


async def test_error_turn_recorded_as_system(service, config):
    # Point the conversation at an agent that vanishes from config afterwards.
    conv = await service.start_conversation("grok", Channel.WEB.value)
    config.agents = [a for a in config.agents if a.id != "grok"]
    result = await service.send(conv.id, "hello?")
    assert not result.ok
    messages = await service.store.list_messages(conv.id)
    assert messages == []  # rejected before any persistence


class _FlakyRunner:
    """Fails resumed turns with a session error; fresh turns succeed (C7)."""

    # Treat as mock so BL-059 constraint is not injected into reply text.
    mock_mode = True

    def available(self, profile):
        return True

    async def run_turn(self, profile, prompt, agent_session_id="", on_proc=None):
        if agent_session_id:
            return TurnResult(
                ok=False, reply="", agent_session_id=agent_session_id,
                exit_code=1,
                error="grok exited 1: No conversation found with session ID",
            )
        return TurnResult(ok=True, reply=f"fresh: {prompt}",
                          agent_session_id="new-sid")


class _TimeoutRunner:
    """Simulates a hung CLI — must NOT trigger resume recovery."""

    mock_mode = True

    def available(self, profile):
        return True

    async def run_turn(self, profile, prompt, agent_session_id="", on_proc=None):
        return TurnResult(ok=False, reply="", agent_session_id=agent_session_id,
                          exit_code=None, error="Agent timed out after 900s")


async def test_resume_failure_recovers_with_fresh_session(config, store):
    service = ChatService(config, store, _FlakyRunner())
    conv = await service.start_conversation("grok", Channel.WEB.value)
    await store.set_agent_session(conv.id, "dead-sid")

    result = await service.send(conv.id, "hello")

    assert result.ok
    assert result.reply == "fresh: hello"
    got = await store.get_conversation(conv.id)
    assert got.agent_session_id == "new-sid"
    roles = [m.role for m in await store.list_messages(conv.id)]
    assert roles == ["user", "system", "agent"]  # recovery note in history


async def test_timeout_error_is_not_retried(config, store):
    service = ChatService(config, store, _TimeoutRunner())
    conv = await service.start_conversation("grok", Channel.WEB.value)
    await store.set_agent_session(conv.id, "sid")

    result = await service.send(conv.id, "hello")

    assert not result.ok
    roles = [m.role for m in await store.list_messages(conv.id)]
    assert roles == ["user", "system"]  # single error, no recovery attempt


async def test_lock_map_is_pruned(service):
    for i in range(_LOCK_PRUNE_THRESHOLD + 10):
        service._locks[f"conv-{i}"]  # touch defaultdict entries
    service._prune_locks()
    assert len(service._locks) == 0


async def test_prune_keeps_lock_with_pending_waiter(service):
    """AB-28: a released lock with a queued waiter must survive pruning.

    release() marks the lock unlocked before the woken waiter resumes; if the
    prune dropped it in that window, the waiter and the next sender would
    hold different lock objects — two turns on one conversation."""
    for i in range(_LOCK_PRUNE_THRESHOLD + 1):
        service._locks[f"filler-{i}"]
    lock = service._locks["conv-hot"]
    await lock.acquire()
    waiter = asyncio.create_task(lock.acquire())
    await asyncio.sleep(0)  # waiter queues on the lock
    lock.release()  # unlocked, but the waiter has not resumed yet
    service._prune_locks()
    assert service._locks["conv-hot"] is lock  # same object survived
    await waiter  # waiter acquires the surviving lock
    lock.release()
    assert len(service._locks) <= _LOCK_PRUNE_THRESHOLD + 2  # fillers gone


class _FakeProc:
    """Stands in for an asyncio subprocess handle in cancel tests."""

    def __init__(self):
        self.returncode = None
        self.killed = asyncio.Event()

    def kill(self):
        self.returncode = -9
        self.killed.set()


class _CancellableRunner:
    """Registers its proc via on_proc and blocks until it is killed (AB-27)."""

    mock_mode = True

    def available(self, profile):
        return True

    async def run_turn(self, profile, prompt, agent_session_id="", on_proc=None):
        proc = _FakeProc()
        if on_proc is not None:
            on_proc(proc)
        await proc.killed.wait()
        return TurnResult(ok=False, reply="", agent_session_id=agent_session_id,
                          exit_code=-9, error="grok exited -9: killed")


async def test_headless_cancel_kills_proc_and_reports(config, store):
    """service.cancel on a headless turn kills the registered process and the
    turn is recorded as cancelled — never resume-retried (AB-D18)."""
    service = ChatService(config, store, _CancellableRunner())
    conv = await service.start_conversation("grok", Channel.WEB.value)
    await store.set_agent_session(conv.id, "sid")

    turn = asyncio.create_task(service.send(conv.id, "long job"))
    for _ in range(100):  # wait until the proc is registered
        await asyncio.sleep(0.01)
        if conv.id in service._headless_procs:
            break
    assert await service.cancel(conv.id)

    result = await turn
    assert not result.ok
    assert result.error == "Turn cancelled."
    roles = [m.role for m in await store.list_messages(conv.id)]
    assert roles == ["user", "system"]  # no silent retry after cancel


class _FlakyThenHangRunner:
    """The resumed turn fails; its replacement waits for cancellation."""

    mock_mode = True

    def __init__(self):
        self.registered = asyncio.Event()

    def available(self, profile):
        return True

    async def run_turn(self, profile, prompt, agent_session_id="", on_proc=None):
        if agent_session_id:
            return TurnResult(
                ok=False, reply="", agent_session_id=agent_session_id,
                exit_code=1,
                error="grok exited 1: No conversation found with session ID",
            )
        proc = _FakeProc()
        if on_proc is not None:
            on_proc(proc)
        self.registered.set()
        await proc.killed.wait()
        return TurnResult(ok=False, reply="", agent_session_id="",
                          exit_code=-9, error="grok exited -9: killed")


async def test_resume_retry_is_cancellable(config, store):
    """AB-29: the C7 resume-recovery retry must register its process so
    /stop can still kill it — and the cancel is reported, not retried."""
    runner = _FlakyThenHangRunner()
    service = ChatService(config, store, runner)
    conv = await service.start_conversation("grok", Channel.WEB.value)
    await store.set_agent_session(conv.id, "dead-sid")

    turn = asyncio.create_task(service.send(conv.id, "hello"))
    await asyncio.wait_for(runner.registered.wait(), timeout=10)
    assert await service.cancel(conv.id)

    result = await turn
    assert not result.ok
    assert result.error == "Turn cancelled."


async def test_send_rereads_session_under_lock(config, store):
    """AB-2: under the lock, send must use the freshest agent_session_id."""
    captured: list[str] = []

    class _CaptureRunner:
        mock_mode = True

        def available(self, profile):
            return True

        async def run_turn(self, profile, prompt, agent_session_id="", on_proc=None):
            captured.append(agent_session_id)
            return TurnResult(
                ok=True, reply=f"ok: {prompt}",
                agent_session_id=agent_session_id or "spawned",
            )

    service = ChatService(config, store, _CaptureRunner())
    conv = await service.start_conversation("grok", Channel.WEB.value)

    real_get = store.get_conversation
    calls = {"n": 0}

    async def instrumented_get(conversation_id):
        result = await real_get(conversation_id)
        if result is None:
            return result
        calls["n"] += 1
        # Outer pre-check: stale empty session id.
        # Under-lock re-read: concurrent turn already advanced the session.
        sid = "" if calls["n"] == 1 else "sess-live"
        return Conversation(
            id=result.id,
            agent_id=result.agent_id,
            channel=result.channel,
            title=result.title,
            agent_session_id=sid,
            created_at=result.created_at,
            updated_at=result.updated_at,
        )

    store.get_conversation = instrumented_get
    result = await service.send(conv.id, "hello")
    assert result.ok
    assert captured == ["sess-live"]
    assert calls["n"] >= 2


# -- async turns (BL-025) ---------------------------------------------


async def test_start_turn_returns_before_reply_lands(config, store):
    """start_turn persists the user message and returns while the CLI turn
    still runs — the HTTP request never spans the turn."""
    gate = asyncio.Event()

    class _SlowRunner:
        mock_mode = True

        def available(self, profile):
            return True

        async def run_turn(self, profile, prompt, agent_session_id="",
                           on_proc=None):
            await gate.wait()
            return TurnResult(ok=True, reply=f"echo {prompt}",
                              agent_session_id="sid-1")

    service = ChatService(config, store, _SlowRunner())
    conv = await service.start_conversation("grok", Channel.WEB.value)

    msg = await service.start_turn(conv.id, "long job")
    assert msg is not None and msg.role == "user"
    assert service.turn_running(conv.id)
    assert service.busy_count() == 1
    # only the user message is stored so far
    assert [m.role for m in await store.list_messages(conv.id)] == ["user"]
    # first message titled the conversation
    assert (await store.get_conversation(conv.id)).title == "long job"

    gate.set()
    await service._active_turns[conv.id]
    assert not service.turn_running(conv.id)
    roles = [m.role for m in await store.list_messages(conv.id)]
    assert roles == ["user", "agent"]
    await service.aclose()


async def test_start_turn_unknown_conversation(service):
    assert await service.start_turn("nope", "hello") is None


async def test_background_turn_crash_leaves_error_bubble(config, store):
    """An unexpected exception must surface as a system bubble — the phone
    poller would otherwise stop with no explanation."""

    class _CrashRunner:
        mock_mode = True

        def available(self, profile):
            return True

        async def run_turn(self, profile, prompt, agent_session_id="",
                           on_proc=None):
            raise RuntimeError("boom")

    service = ChatService(config, store, _CrashRunner())
    conv = await service.start_conversation("grok", Channel.WEB.value)
    await service.start_turn(conv.id, "hi")
    await service._active_turns[conv.id]

    messages = await store.list_messages(conv.id)
    assert messages[-1].role == "system"
    assert "internal failure — boom" in messages[-1].content
    assert not service.turn_running(conv.id)
    await service.aclose()


async def test_aclose_cancels_active_turns(config, store):
    forever = asyncio.Event()

    class _HangRunner:
        mock_mode = True

        def available(self, profile):
            return True

        async def run_turn(self, profile, prompt, agent_session_id="",
                           on_proc=None):
            await forever.wait()  # never set
            return TurnResult(ok=True, reply="")

    service = ChatService(config, store, _HangRunner())
    conv = await service.start_conversation("grok", Channel.WEB.value)
    await service.start_turn(conv.id, "hang")
    assert service.turn_running(conv.id)

    await service.aclose()  # must not hang
    assert not service.turn_running(conv.id)


# -- machine-session attach (BL-027) ----------------------------------


async def test_attach_session_creates_and_reuses(service):
    conv = await service.attach_session(
        "grok", "cafe1234beef", Channel.WEB.value, title="desk session"
    )
    assert conv.agent_session_id == "cafe1234beef"
    assert conv.title == "desk session"
    messages = await service.store.list_messages(conv.id)
    assert messages[0].role == "system"
    assert "Attached to existing grok session cafe1234" in messages[0].content

    # idempotent: same sid → same conversation, no duplicate note
    again = await service.attach_session("grok", "cafe1234beef",
                                         Channel.WEB.value)
    assert again.id == conv.id
    assert len(await service.store.list_messages(conv.id)) == 1


async def test_attach_session_validates_input(service):
    with pytest.raises(ValueError):
        await service.attach_session("ghost", "sid", Channel.WEB.value)
    with pytest.raises(ValueError):
        await service.attach_session("grok", "   ", Channel.WEB.value)


async def test_attached_conversation_resumes_on_sid(service):
    """The first turn after attach must hand the CLI the attached sid."""
    conv = await service.attach_session("grok", "sid-from-desk",
                                        Channel.WEB.value)
    result = await service.send(conv.id, "continue please")
    assert result.ok
    # mock runner echoes the sid it was given
    assert result.agent_session_id == "sid-from-desk"


# -- delete under the turn lock (AB-6) ---------------------------------


async def test_delete_conversation_waits_for_turn_lock(service):
    """AB-6: delete must not race a finishing turn — it takes the conv lock,
    so a turn holding it delays the row delete until it has persisted."""
    conv = await service.start_conversation("grok", Channel.WEB.value)
    await service.store.add_message(conv.id, "user", "hi")

    lock = service._locks[conv.id]
    await lock.acquire()  # simulate a turn in flight
    delete_task = asyncio.create_task(service.delete_conversation(conv.id))
    await asyncio.sleep(0.05)
    assert not delete_task.done()  # blocked behind the turn
    assert await service.store.get_conversation(conv.id) is not None

    lock.release()
    await delete_task
    assert await service.store.get_conversation(conv.id) is None
    assert await service.store.list_messages(conv.id) == []


async def test_delete_conversation_drops_warm_session(service):
    """AB-6/AB-21: deleting a chat releases its warm CLI process."""
    conv = await service.start_conversation("grok", Channel.WEB.value)
    dropped: list[str] = []

    async def fake_drop(conversation_id):
        dropped.append(conversation_id)

    service.warm.drop = fake_drop
    await service.delete_conversation(conv.id)
    assert dropped == [conv.id]
    assert await service.store.get_conversation(conv.id) is None


async def test_delete_conversation_removes_uploads(service, config):
    """AB-32: deleting a chat also removes its uploads directory."""
    from pathlib import Path

    conv = await service.start_conversation("grok", Channel.WEB.value)
    # Create a fake uploads directory with a file
    uploads = Path(config.data_dir) / "uploads" / conv.id
    uploads.mkdir(parents=True)
    (uploads / "test.png").write_bytes(b"fake image data")
    assert uploads.exists()

    await service.delete_conversation(conv.id)
    assert not uploads.exists()


async def test_turn_log_recorded(service):
    """BL-011: each turn is logged to the turn_log table."""
    conv = await service.start_conversation("grok", Channel.WEB.value)
    await service.send(conv.id, "hello")

    logs = await service.store.list_turn_log(conversation_id=conv.id)
    assert len(logs) == 1
    assert logs[0]["agent_id"] == "grok"
    assert logs[0]["channel"] == "web"
    assert logs[0]["ok"] is True
    assert logs[0]["duration_s"] >= 0


async def test_rate_limit_enforced(service, config):
    """BL-011: rate limit rejects turns when exceeded."""
    config.rate_limit_max_turns = 2
    config.rate_limit_window_s = 60.0

    conv = await service.start_conversation("grok", Channel.WEB.value)
    # First two turns succeed
    r1 = await service.send(conv.id, "one")
    assert r1.ok
    r2 = await service.send(conv.id, "two")
    assert r2.ok
    # Third turn is rate-limited
    r3 = await service.send(conv.id, "three")
    assert not r3.ok
    assert "rate limit" in r3.error.lower()


async def test_turn_elapsed_tracks_running_turn(service):
    """BL-065: elapsed seconds are exposed while a turn runs, None after."""
    conv = await service.start_conversation("grok", Channel.WEB.value)
    assert service.turn_elapsed(conv.id) is None
    result = await service.send(conv.id, "hello")
    assert result.ok
    # Turn finished — elapsed must reset to None, never show a stale clock.
    assert service.turn_elapsed(conv.id) is None


async def test_turn_elapsed_visible_mid_turn(service):
    """BL-065: while the turn is actually running, elapsed is a real number."""
    import asyncio

    conv = await service.start_conversation("grok", Channel.WEB.value)

    run_turn = service._run_turn
    seen: list = []

    async def _slow_run(*a, **k):
        seen.append(service.turn_elapsed(conv.id))
        await asyncio.sleep(0.01)
        return await run_turn(*a, **k)

    service._run_turn = _slow_run  # test double — same single-flight path
    result = await service.send(conv.id, "slow please")
    assert result.ok
    assert seen and seen[0] is not None and seen[0] >= 0
    assert service.turn_elapsed(conv.id) is None

