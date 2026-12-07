"""Warm sessions — persistent stream-json process pool (hermetic).

Real CLIs are never spawned: build_warm_args is monkeypatched to run
tests/fake_warm_cli.py (sys.executable), which speaks the verified protocol.
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

from agent_bridge import procs, warm as warm_mod
from agent_bridge.config import BridgeConfig
from agent_bridge.models import AgentProfile, TurnResult
from agent_bridge.service import ChatService
from agent_bridge.warm import (
    WarmSessionManager,
    WarmUnavailable,
    build_warm_args,
)

FAKE_CLI = str(Path(__file__).parent / "fake_warm_cli.py")


def _profile(**kw) -> AgentProfile:
    base = dict(id="claude", label="Claude Code", kind="claude",
                warm=True, timeout=10.0,
                idle_timeout=0.0)  # tests opt into idle explicitly
    base.update(kw)
    return AgentProfile(**base)


def _fake_args(mode: str):
    """build_warm_args replacement running the fake CLI."""
    def _build(profile, agent_session_id):
        return [sys.executable, FAKE_CLI, mode], agent_session_id or "fresh-sid"
    return _build


@pytest.fixture
def warm_config(tmp_path) -> BridgeConfig:
    return BridgeConfig(provider_mode="live", data_dir=str(tmp_path / "data"),
                        warm_idle_s=900.0, warm_max_sessions=3)


@pytest.fixture
async def manager(warm_config):
    m = WarmSessionManager(warm_config)
    yield m
    await m.close_all()


def _fake_cwd(tmp_path, profile):
    profile.cwd = str(tmp_path)
    return profile


# -- argv shapes (pin the verified CLI contract) ------------------------

def test_build_warm_args_claude_first_turn():
    args, sid = build_warm_args(_profile(), "")
    assert args[:6] == ["claude", "-p", "--input-format", "stream-json",
                        "--output-format", "stream-json"]
    assert "--verbose" in args  # claude requires it with stream-json output
    assert "--session-id" in args and "--resume" not in args
    assert sid


def test_build_warm_args_claude_resume():
    args, sid = build_warm_args(_profile(), "sid-1")
    assert sid == "sid-1"
    assert "--resume" in args and "--session-id" not in args


def test_build_warm_args_qoder_no_verbose():
    p = _profile(id="qoder", kind="qoder", model="Auto",
                 permission_mode="dont_ask", extra_args=["--debug"])
    args, _ = build_warm_args(p, "")
    assert args[0] == "qodercli"
    assert "--verbose" not in args
    assert "--model" in args and "Auto" in args
    assert "--permission-mode" in args and "dont_ask" in args
    assert args[-1] == "--debug"


def test_supports_stream_json_and_acp_kinds():
    assert WarmSessionManager.supports(_profile())
    assert WarmSessionManager.supports(_profile(kind="qoder"))
    assert WarmSessionManager.supports(_profile(kind="grok"))  # ACP warm
    assert not WarmSessionManager.supports(_profile(kind="generic"))
    assert not WarmSessionManager.supports(_profile(kind="mock"))


# -- warm turn lifecycle -------------------------------------------------

async def test_warm_turn_roundtrip_and_process_reuse(
    manager, tmp_path, monkeypatch
):
    monkeypatch.setattr(warm_mod, "build_warm_args", _fake_args("ok"))
    profile = _fake_cwd(tmp_path, _profile())

    r1 = await manager.run_turn("c1", profile, "hello", "")
    r2 = await manager.run_turn("c1", profile, "again", "")

    assert r1.ok and r2.ok
    assert r1.warm and r2.warm
    assert r1.reply.startswith("warm-reply-1")
    assert r2.reply.startswith("warm-reply-2")  # same process, turn 2
    pid1 = r1.reply.split("pid=")[1]
    pid2 = r2.reply.split("pid=")[1]
    assert pid1 == pid2  # the whole point: the process stayed hot
    assert r1.agent_session_id == "fake-warm-sid"  # captured from events
    assert manager.is_warm("c1")


async def test_warm_process_death_raises_unavailable(
    manager, tmp_path, monkeypatch
):
    monkeypatch.setattr(warm_mod, "build_warm_args", _fake_args("die"))
    profile = _fake_cwd(tmp_path, _profile())
    with pytest.raises(WarmUnavailable):
        await manager.run_turn("c1", profile, "hello", "")
    assert not manager.is_warm("c1")  # dead session was cleaned up


async def test_warm_death_surfaces_last_known_sid(
    manager, tmp_path, monkeypatch
):
    """AB-20: when the warm process dies, WarmUnavailable must carry the sid
    the session had already captured, so the headless fallback resumes it."""
    monkeypatch.setattr(warm_mod, "build_warm_args", _fake_args("die"))
    profile = _fake_cwd(tmp_path, _profile())
    with pytest.raises(WarmUnavailable) as excinfo:
        await manager.run_turn("c1", profile, "hello", "")
    # The fake CLI announced "fake-warm-sid" in its init event before dying;
    # that (not the empty store snapshot) is the sid the fallback needs.
    assert excinfo.value.agent_session_id == "fake-warm-sid"


async def test_stop_accepted_during_start_never_sends_prompt(
    manager, tmp_path, monkeypatch
):
    """C3: a slow warm handshake must honor Stop before prompt dispatch."""
    state = {"cancelled": False, "sent": False, "closed": False}

    class StartingSession:
        alive = True
        busy = False
        defunct = False
        session_id = "startup-sid"

        def __init__(self, profile):
            self.profile = profile

        async def start(self, agent_session_id):
            del agent_session_id
            state["cancelled"] = True

        async def send(self, *args, **kwargs):
            state["sent"] = True
            return TurnResult(ok=True, reply="must not run")

        async def close(self):
            state["closed"] = True

    profile = _fake_cwd(tmp_path, _profile())
    monkeypatch.setattr(
        manager,
        "_make_session",
        lambda conversation_id, selected: StartingSession(selected),
    )
    manager.cancel_check = lambda conversation_id: state["cancelled"]

    result = await manager.run_turn("c1", profile, "do not send", "")

    assert not result.ok
    assert result.failure_class == "cancelled"
    assert result.error == "Turn cancelled."
    assert result.agent_session_id == "startup-sid"
    assert result.warm
    assert not state["sent"]
    assert state["closed"]
    assert "c1" not in manager.sessions


async def test_warm_agent_error_is_reported_not_fatal(
    manager, tmp_path, monkeypatch
):
    monkeypatch.setattr(warm_mod, "build_warm_args", _fake_args("error"))
    profile = _fake_cwd(tmp_path, _profile())
    result = await manager.run_turn("c1", profile, "hello", "")
    assert not result.ok
    assert result.warm
    assert "fake agent error" in result.error
    assert manager.is_warm("c1")  # process still hot; only the turn failed
    # AB-25: the process did NOT exit — exit_code must stay None so resume
    # recovery (C7) never fires off agent error text mentioning "session".
    assert result.exit_code is None


async def test_warm_quiet_then_ok_is_not_idle_killed(
    manager, tmp_path, monkeypatch
):
    monkeypatch.setattr(warm_mod, "build_warm_args", _fake_args("quiet_then_ok"))
    profile = _fake_cwd(tmp_path, _profile(timeout=1800.0, idle_timeout=0.2))
    started = asyncio.get_running_loop().time()
    result = await manager.run_turn("c1", profile, "hello", "")
    elapsed = asyncio.get_running_loop().time() - started
    assert result.ok, result.error
    assert "quiet-ok" in result.reply
    assert "stalled" not in result.error.lower()
    assert elapsed >= 0.45
    assert manager.is_warm("c1")


async def test_warm_progress_survives_legacy_1800_wall(
    manager, tmp_path, monkeypatch
):
    monkeypatch.setattr(warm_mod, "build_warm_args", _fake_args("progress"))
    profile = _fake_cwd(tmp_path, _profile(timeout=1800.0, idle_timeout=0.25))
    result = await manager.run_turn("c1", profile, "hello", "")
    assert result.ok, result.error
    assert "progress-ok" in result.reply
    assert manager.is_warm("c1")


async def test_warm_interactive_has_no_wall_on_sleep(
    manager, tmp_path, monkeypatch
):
    monkeypatch.setattr(warm_mod, "build_warm_args", _fake_args("sleep"))
    profile = _fake_cwd(tmp_path, _profile(timeout=0.5))
    turn = asyncio.create_task(manager.run_turn("c1", profile, "hello", ""))
    for _ in range(100):
        await asyncio.sleep(0.05)
        if manager.sessions.get("c1") and manager.sessions["c1"].busy:
            break
    await asyncio.sleep(0.6)
    assert manager.is_warm("c1")
    assert await manager.cancel("c1")
    result = await turn
    assert not result.ok
    assert "cancelled" in result.error.lower()
    assert "wall-clock timeout" not in result.error.lower()


async def test_cancel_inflight_warm_turn(manager, tmp_path, monkeypatch):
    monkeypatch.setattr(warm_mod, "build_warm_args", _fake_args("sleep"))
    profile = _fake_cwd(tmp_path, _profile(timeout=30.0))

    turn = asyncio.create_task(manager.run_turn("c1", profile, "hello", ""))
    for _ in range(100):  # wait until the turn is actually in flight
        await asyncio.sleep(0.05)
        if manager.sessions.get("c1") and manager.sessions["c1"].busy:
            break
    assert await manager.cancel("c1")
    result = await turn
    assert not result.ok
    assert "cancelled" in result.error.lower()


async def test_cancel_tears_down_session_and_next_turn_works(
    manager, tmp_path, monkeypatch
):
    """AB-22: cancel must close the session like timeout does — no cancelled
    zombie left in the pool, and the next message cold-starts cleanly."""
    monkeypatch.setattr(warm_mod, "build_warm_args", _fake_args("sleep"))
    profile = _fake_cwd(tmp_path, _profile(timeout=30.0))

    turn = asyncio.create_task(manager.run_turn("c1", profile, "hello", ""))
    for _ in range(100):
        await asyncio.sleep(0.05)
        if manager.sessions.get("c1") and manager.sessions["c1"].busy:
            break
    assert await manager.cancel("c1")
    await turn

    # No zombie: the cancelled session is gone, not just marked.
    assert "c1" not in manager.sessions
    assert not manager.is_warm("c1")

    # Next message starts a fresh process and succeeds — no sticky cancel.
    monkeypatch.setattr(warm_mod, "build_warm_args", _fake_args("ok"))
    result = await manager.run_turn("c1", profile, "again", "")
    assert result.ok
    assert result.reply.startswith("warm-reply-1")  # turn 1 of a NEW process


async def test_cancel_idle_conversation_is_false(manager):
    assert not await manager.cancel("nope")


async def test_evicts_lru_over_cap(tmp_path, monkeypatch):
    config = BridgeConfig(provider_mode="live", data_dir=str(tmp_path),
                          warm_max_sessions=1)
    manager = WarmSessionManager(config)
    monkeypatch.setattr(warm_mod, "build_warm_args", _fake_args("ok"))
    try:
        p1 = _fake_cwd(tmp_path, _profile(id="a1"))
        p2 = _fake_cwd(tmp_path, _profile(id="a2"))
        await manager.run_turn("c1", p1, "x", "")
        await manager.run_turn("c2", p2, "y", "")
        assert not manager.is_warm("c1")  # evicted
        assert manager.is_warm("c2")
    finally:
        await manager.close_all()


async def test_cap_with_all_sessions_busy_falls_back(tmp_path, monkeypatch):
    """AB-23: at cap with no idle victim, refuse (→ headless fallback) instead
    of silently exceeding the advertised max."""
    config = BridgeConfig(provider_mode="live", data_dir=str(tmp_path),
                          warm_max_sessions=1)
    manager = WarmSessionManager(config)
    monkeypatch.setattr(warm_mod, "build_warm_args", _fake_args("sleep"))
    try:
        p1 = _fake_cwd(tmp_path, _profile(id="a1", timeout=30.0))
        turn = asyncio.create_task(manager.run_turn("c1", p1, "x", ""))
        for _ in range(100):
            await asyncio.sleep(0.05)
            if manager.sessions.get("c1") and manager.sessions["c1"].busy:
                break

        p2 = _fake_cwd(tmp_path, _profile(id="a2"))
        with pytest.raises(WarmUnavailable, match="busy"):
            await manager.run_turn("c2", p2, "y", "")
        assert len(manager.sessions) == 1  # cap held

        await manager.cancel("c1")
        await turn
    finally:
        await manager.close_all()


async def test_no_cap_by_default_keeps_many_sessions(tmp_path, monkeypatch):
    """BL-141: warm_max_sessions defaults to 0 = unlimited. The idle reaper
    bounds resource use; a hard cap only forced slow headless fallbacks.
    Four conversations stay hot at once on the default config."""
    config = BridgeConfig(provider_mode="live", data_dir=str(tmp_path))
    assert config.warm_max_sessions == 0
    manager = WarmSessionManager(config)
    monkeypatch.setattr(warm_mod, "build_warm_args", _fake_args("ok"))
    try:
        for i in range(4):
            p = _fake_cwd(tmp_path, _profile(id=f"a{i}"))
            await manager.run_turn(f"c{i}", p, "x", "")
        assert len(manager.sessions) == 4  # nothing evicted
        assert all(manager.is_warm(f"c{i}") for i in range(4))
    finally:
        await manager.close_all()


async def test_drop_closes_warm_session(manager, tmp_path, monkeypatch):
    """AB-21: public drop releases the hot process for an abandoned chat."""
    monkeypatch.setattr(warm_mod, "build_warm_args", _fake_args("ok"))
    profile = _fake_cwd(tmp_path, _profile())
    await manager.run_turn("c1", profile, "x", "")
    assert manager.is_warm("c1")
    proc = manager.sessions["c1"].proc
    await manager.drop("c1")
    assert not manager.is_warm("c1")
    assert "c1" not in manager.sessions
    assert proc.returncode is not None  # process actually gone


async def test_idle_reaper_closes_stale_sessions(tmp_path, monkeypatch):
    config = BridgeConfig(provider_mode="live", data_dir=str(tmp_path),
                          warm_idle_s=0.05)
    manager = WarmSessionManager(config)
    manager._reaper_interval = 0.05
    monkeypatch.setattr(warm_mod, "build_warm_args", _fake_args("ok"))

    async def _exercise():
        try:
            profile = _fake_cwd(tmp_path, _profile())
            await manager.run_turn("c1", profile, "x", "")
            assert manager.is_warm("c1")
            for _ in range(100):
                await asyncio.sleep(0.05)
                if not manager.sessions:
                    break
            assert not manager.is_warm("c1")
        finally:
            await manager.close_all()

    await asyncio.wait_for(_exercise(), timeout=10.0)


async def test_missing_cli_raises_unavailable(manager, tmp_path):
    profile = _fake_cwd(tmp_path, _profile())

    def _bad(profile, sid):
        return ["definitely-not-a-cli-xyz"], "s"

    import agent_bridge.warm as w
    old = w.build_warm_args
    w.build_warm_args = _bad
    try:
        with pytest.raises(WarmUnavailable, match="not found"):
            await manager.run_turn("c1", profile, "hello", "")
    finally:
        w.build_warm_args = old


async def test_empty_cwd_refused(manager, monkeypatch):
    monkeypatch.setattr(warm_mod, "build_warm_args", _fake_args("ok"))
    with pytest.raises(WarmUnavailable, match="cwd"):
        await manager.run_turn("c1", _profile(cwd=""), "hello", "")


# -- service integration -------------------------------------------------

def _live_config(tmp_path) -> BridgeConfig:
    return BridgeConfig(
        provider_mode="live",
        data_dir=str(tmp_path / "data"),
        agents=[AgentProfile(id="claude", label="Claude", kind="claude",
                             warm=True, cwd=str(tmp_path))],
    )


class _OkRunner:
    mock_mode = False

    def __init__(self):
        self.calls: list[str] = []  # sids passed to headless run_turn

    def available(self, profile):
        return True

    async def run_turn(self, profile, prompt, agent_session_id="", on_proc=None):
        self.calls.append(agent_session_id)
        return TurnResult(ok=True, reply=f"headless: {prompt}",
                          agent_session_id=agent_session_id or "h-sid")


async def test_service_uses_warm_when_enabled(tmp_path):
    from agent_bridge.models import Channel
    from agent_bridge.store import ConversationStore

    config = _live_config(tmp_path)
    store = ConversationStore(config.db_path)
    await store.init()
    service = ChatService(config, store, _OkRunner())
    calls = []

    async def fake_warm(conv_id, profile, prompt, sid, on_chunk=None,
                        on_activity=None):
        calls.append(prompt)
        return TurnResult(ok=True, reply=f"warm: {prompt}",
                          agent_session_id="w-sid", warm=True)

    service.warm.run_turn = fake_warm
    conv = await service.start_conversation("claude", Channel.WEB.value)
    result = await service.send(conv.id, "fast please")
    await service.aclose()
    await store.close()

    assert result.ok and result.warm
    # BL-059: CLI receives the self-kill banner; user bubble stays bare.
    assert calls == [procs.with_child_constraint("fast please")]
    assert result.reply == f"warm: {procs.with_child_constraint('fast please')}"


async def test_service_falls_back_headless_on_warm_failure(tmp_path):
    from agent_bridge.models import Channel
    from agent_bridge.store import ConversationStore

    config = _live_config(tmp_path)
    store = ConversationStore(config.db_path)
    await store.init()
    service = ChatService(config, store, _OkRunner())

    async def broken_warm(conv_id, profile, prompt, sid, on_chunk=None,
                          on_activity=None):
        raise WarmUnavailable("boom")

    service.warm.run_turn = broken_warm
    conv = await service.start_conversation("claude", Channel.WEB.value)
    result = await service.send(conv.id, "hello")

    assert result.ok
    constrained = procs.with_child_constraint("hello")
    assert result.reply == f"headless: {constrained}"
    run = service.runtime.snapshot(conv.id)
    assert run.mode == "headless"
    assert run.capabilities["has_structured_progress"] is True
    assert run.capabilities["can_answer_permission"] is False
    roles = [(m.role, m.content)
             for m in await store.list_messages(conv.id)]
    await service.aclose()
    await store.close()
    assert roles[0] == ("user", "hello")
    assert roles[1][0] == "system" and "warm session unavailable" in roles[1][1]
    # AB-24: raw failure detail stays in the log, never in chat history.
    assert "boom" not in roles[1][1]
    assert roles[2] == ("agent", f"headless: {constrained}")


async def test_service_grok_fallback_drops_warm_structured_promise(tmp_path):
    """The same fallback must not retain ACP progress on opaque grok -p."""
    from agent_bridge.models import Channel
    from agent_bridge.store import ConversationStore

    config = BridgeConfig(
        provider_mode="live",
        data_dir=str(tmp_path / "data"),
        agents=[AgentProfile(
            id="grok", label="Grok", kind="grok", warm=True,
            cwd=str(tmp_path),
        )],
    )
    store = ConversationStore(config.db_path)
    await store.init()
    service = ChatService(config, store, _OkRunner())

    async def broken_warm(conv_id, profile, prompt, sid, on_chunk=None,
                          on_activity=None):
        raise WarmUnavailable("boom")

    service.warm.run_turn = broken_warm
    conv = await service.start_conversation("grok", Channel.WEB.value)
    result = await service.send(conv.id, "hello")
    run = service.runtime.snapshot(conv.id)
    await service.aclose()
    await store.close()

    assert result.ok
    assert run.mode == "headless"
    assert run.capabilities["has_structured_progress"] is False
    assert run.capabilities["can_answer_permission"] is False


async def test_service_fallback_keeps_warm_session_id(tmp_path):
    """AB-20: first-turn warm death — headless fallback must resume the sid
    the warm session generated, not the empty store snapshot."""
    from agent_bridge.models import Channel
    from agent_bridge.store import ConversationStore

    config = _live_config(tmp_path)
    store = ConversationStore(config.db_path)
    await store.init()
    runner = _OkRunner()
    service = ChatService(config, store, runner)

    async def dying_warm(conv_id, profile, prompt, sid, on_chunk=None,
                         on_activity=None):
        raise WarmUnavailable("warm process died: crash",
                              agent_session_id="warm-sid-7")

    service.warm.run_turn = dying_warm
    conv = await service.start_conversation("claude", Channel.WEB.value)
    result = await service.send(conv.id, "hello")

    assert result.ok
    assert runner.calls == ["warm-sid-7"]  # NOT "" from the store snapshot
    got = await store.get_conversation(conv.id)
    await service.aclose()
    await store.close()
    assert got.agent_session_id == "warm-sid-7"  # persisted for next turns


async def test_service_drop_conversation_closes_warm(tmp_path):
    """AB-21: drop_conversation cancels the turn and drops the warm session."""
    from agent_bridge.store import ConversationStore

    config = _live_config(tmp_path)
    store = ConversationStore(config.db_path)
    await store.init()
    service = ChatService(config, store, _OkRunner())
    dropped: list[str] = []
    cancelled: list[str] = []

    async def fake_drop(conv_id):
        dropped.append(conv_id)

    async def fake_cancel(conv_id):
        cancelled.append(conv_id)
        return False

    service.warm.drop = fake_drop
    service.warm.cancel = fake_cancel
    await service.drop_conversation("c-gone")
    await service.aclose()
    await store.close()

    assert dropped == ["c-gone"]
    assert cancelled == ["c-gone"]


async def test_mock_mode_never_goes_warm(config, store):
    """provider_mode=mock: warm flag is ignored, no processes ever spawn."""
    from agent_bridge.models import Channel
    from agent_bridge.runner import AgentRunner

    config.agents[0].warm = True
    service = ChatService(config, store, AgentRunner(config))
    conv = await service.start_conversation("grok", Channel.WEB.value)
    result = await service.send(conv.id, "ping")
    assert result.ok
    assert result.reply == "[mock:grok] ping"
    assert not result.warm
    assert service.warm.sessions == {}
    await service.aclose()


def test_hot_count_counts_alive_sessions(config):
    """BL-005: /health reports live warm processes via hot_count()."""

    class _S:
        def __init__(self, alive):
            self.alive = alive

    mgr = WarmSessionManager(config)
    assert mgr.hot_count() == 0
    mgr.sessions = {"a": _S(True), "b": _S(False), "c": _S(True)}
    assert mgr.hot_count() == 2


# -- CLD audit §7 P1: identity-safe closing -----------------------------------


@pytest.mark.asyncio
async def test_close_one_with_expect_skips_replaced_session(warm_config):
    """CLD audit §7 P1: _close_one with expect=X must NOT close a different
    session that replaced X under the same key (key-vs-identity race)."""
    mgr = WarmSessionManager(warm_config)

    class _FakeSession:
        def __init__(self):
            self.closed = False

        async def close(self):
            self.closed = True

    old_sess = _FakeSession()
    new_sess = _FakeSession()
    mgr.sessions["conv-1"] = old_sess
    # Someone replaced old_sess with new_sess before _close_one ran.
    mgr.sessions["conv-1"] = new_sess

    await mgr._close_one("conv-1", expect=old_sess)
    # old_sess must NOT have been closed (it's no longer in the dict).
    assert not old_sess.closed
    # new_sess must still be in the dict and untouched.
    assert mgr.sessions.get("conv-1") is new_sess
    assert not new_sess.closed


@pytest.mark.asyncio
async def test_close_one_with_expect_closes_matching(warm_config):
    """CLD audit §7 P1: when expect matches the current session, close it."""
    mgr = WarmSessionManager(warm_config)

    class _FakeSession:
        def __init__(self):
            self.closed = False

        async def close(self):
            self.closed = True

    sess = _FakeSession()
    mgr.sessions["conv-1"] = sess

    await mgr._close_one("conv-1", expect=sess)
    assert sess.closed
    assert "conv-1" not in mgr.sessions


# -- BL-068: token usage capture -----------------------------------------


def test_extract_usage_verified_claude_shape():
    """Shape verified live on Workstation 2026-08-02 (claude -p --output-format json)."""
    event = {
        "type": "result",
        "result": "ok",
        "total_cost_usd": 0.092812,
        "usage": {
            "input_tokens": 2,
            "cache_creation_input_tokens": 8244,
            "cache_read_input_tokens": 20324,
            "output_tokens": 8,
        },
        "modelUsage": {"claude-opus-5": {"contextWindow": 1000000}},
    }
    usage = warm_mod.extract_usage(event)
    assert usage["input_tokens"] == 2
    assert usage["cache_creation_tokens"] == 8244
    assert usage["cache_read_tokens"] == 20324
    assert usage["output_tokens"] == 8
    assert usage["context_tokens"] == 1000000
    assert usage["usage_source"] == "cli"
    # BL-099: model_id captured from the modelUsage dict key.
    assert usage["model_id"] == "claude-opus-5"


# -- BL-099: model_id capture from modelUsage keys ----------------------------


def test_extract_usage_model_id_captured():
    """BL-099: model_id is the first non-empty string key from modelUsage."""
    event = {
        "usage": {"input_tokens": 10, "output_tokens": 5},
        "modelUsage": {"grok-4.5": {"contextWindow": 256000}},
    }
    usage = warm_mod.extract_usage(event)
    assert usage["model_id"] == "grok-4.5"


def test_extract_usage_model_id_absent_when_no_model_usage():
    """BL-099: no modelUsage key → no model_id in the result."""
    event = {"usage": {"input_tokens": 10, "output_tokens": 5}}
    usage = warm_mod.extract_usage(event)
    assert "model_id" not in usage


def test_extract_usage_model_id_empty_string_key_skipped():
    """BL-099: empty or non-string modelUsage keys are defensive-skipped."""
    # Note: the loop breaks on the first contextWindow > 0, so the empty
    # key's entry must not have a contextWindow for the loop to continue.
    event = {
        "usage": {"input_tokens": 10, "output_tokens": 5},
        "modelUsage": {"": {}, "real-model": {"contextWindow": 200}},
    }
    usage = warm_mod.extract_usage(event)
    assert usage["model_id"] == "real-model"


def test_extract_usage_model_id_omitted_when_empty():
    """BL-099: all keys empty → model_id omitted from result entirely."""
    event = {
        "usage": {"input_tokens": 10, "output_tokens": 5},
        "modelUsage": {"": {"contextWindow": 100}},
    }
    usage = warm_mod.extract_usage(event)
    assert "model_id" not in usage


def test_extract_usage_absent_is_empty():
    assert warm_mod.extract_usage({"type": "result", "result": "x"}) == {}
    assert warm_mod.extract_usage({"usage": "weird"}) == {}


async def test_warm_turn_captures_usage(manager, tmp_path, monkeypatch):
    monkeypatch.setattr(warm_mod, "build_warm_args", _fake_args("usage"))
    profile = _fake_cwd(tmp_path, _profile())

    result = await manager.run_turn("c1", profile, "tokens please", "")

    assert result.ok and result.warm
    assert result.input_tokens == 2
    assert result.cache_read_tokens == 2000
    assert result.cache_creation_tokens == 800
    assert result.output_tokens == 812
    assert result.context_tokens == 100000
    assert result.usage_source == "cli"
    payload = result.usage_payload()
    assert payload["output_tokens"] == 812
    # Cost is captured on the result…
    assert result.cost_list_usd == pytest.approx(0.01)
    # …but never persisted into the chat DB (list-equiv, not billed spend).
    assert "cost" not in "".join(payload)


async def test_warm_turn_without_usage_stays_empty(manager, tmp_path, monkeypatch):
    monkeypatch.setattr(warm_mod, "build_warm_args", _fake_args("ok"))
    profile = _fake_cwd(tmp_path, _profile())
    result = await manager.run_turn("c1", profile, "plain", "")
    assert result.ok
    assert result.usage_source == ""
    assert result.usage_payload() == {}


# -- BL-119: primary model wins, regardless of dict order ---------------------

# Shaped after a real Workstation turn: Opus did the work, haiku ran a background
# task, and the CLI reported both under modelUsage in the same result event.
_PRIMARY = {
    "inputTokens": 76,
    "outputTokens": 44681,
    "cacheReadInputTokens": 4160510,
    "contextWindow": 1000000,
    "costUSD": 12.5,
}
_HELPER = {
    "inputTokens": 12,
    "outputTokens": 30,
    "contextWindow": 200000,
    "costUSD": 0.001,
}


def test_extract_usage_picks_primary_model_not_first_key():
    """BL-119: the model that burned the tokens wins, not whichever key
    happened to be first — a helper model must never be reported as the
    model that ran the turn."""
    event = {
        "usage": {"input_tokens": 76, "output_tokens": 44681},
        "modelUsage": {
            "claude-haiku-4-5-20251001": _HELPER,
            "claude-opus-5": _PRIMARY,
        },
    }
    usage = warm_mod.extract_usage(event)
    assert usage["model_id"] == "claude-opus-5"
    assert usage["context_tokens"] == 1000000


def test_extract_usage_primary_model_is_order_independent():
    """BL-119: the same payload in the other key order gives the same answer.
    Dict insertion order decided the winner before this fix — 1 turn in 12
    displayed haiku for an Opus turn."""
    reversed_event = {
        "usage": {"input_tokens": 76, "output_tokens": 44681},
        "modelUsage": {
            "claude-opus-5": _PRIMARY,
            "claude-haiku-4-5-20251001": _HELPER,
        },
    }
    usage = warm_mod.extract_usage(reversed_event)
    assert usage["model_id"] == "claude-opus-5"
    assert usage["context_tokens"] == 1000000


def test_extract_usage_context_window_comes_from_the_chosen_model():
    """BL-119: id and window are read off the SAME entry, so they can never
    disagree — mixing haiku's 200k window into an Opus turn is what produced
    the 2156% context reading on the phone."""
    event = {
        "usage": {"input_tokens": 1, "output_tokens": 1},
        "modelUsage": {
            "helper-model": {"inputTokens": 5, "contextWindow": 8000},
            "real-model": {"inputTokens": 900000, "contextWindow": 1000000},
        },
    }
    usage = warm_mod.extract_usage(event)
    assert (usage["model_id"], usage["context_tokens"]) == ("real-model", 1000000)


# -- D10: session primary model, not the largest helper -------------------

_SONNET_BIGGER = {
    "inputTokens": 50000,
    "outputTokens": 80000,
    "cacheReadInputTokens": 100000,
    "contextWindow": 200000,
    "costUSD": 3.0,
}
_OPUS_SESSION = {
    "inputTokens": 76,
    "outputTokens": 200,
    "cacheReadInputTokens": 1000,
    "contextWindow": 1000000,
    "costUSD": 0.4,
}


def _d10_event(**model_usage):
    return {
        "usage": {
            "input_tokens": 76,
            "output_tokens": 200,
            "cache_read_input_tokens": 1000,
            "cache_creation_input_tokens": 0,
        },
        "modelUsage": model_usage,
        "total_cost_usd": 3.4,
    }


def test_extract_usage_primary_wins_over_bigger_sonnet_helper():
    """D10: init model is the label even when a Sonnet subagent burned more."""
    event = _d10_event(
        **{
            "claude-haiku-4-5-20251001": _HELPER,
            "claude-sonnet-5": _SONNET_BIGGER,
            "claude-opus-5-5": _OPUS_SESSION,
        }
    )
    usage = warm_mod.extract_usage(event, primary_model="claude-opus-5-5")
    assert usage["model_id"] == "claude-opus-5-5"
    assert usage["context_tokens"] == 1000000
    assert usage["helper_models"] == ["claude-sonnet-5"]
    # Aggregate token counts are unchanged (usage dict, not per-model).
    assert usage["input_tokens"] == 76
    assert usage["output_tokens"] == 200
    assert usage["cache_read_tokens"] == 1000


def test_extract_usage_without_primary_keeps_bl119_largest_burner():
    """D10: no init model → BL-119 (largest burner), so old paths still work."""
    event = _d10_event(
        **{
            "claude-sonnet-5": _SONNET_BIGGER,
            "claude-opus-5-5": _OPUS_SESSION,
        }
    )
    usage = warm_mod.extract_usage(event)
    assert usage["model_id"] == "claude-sonnet-5"
    assert usage["context_tokens"] == 200000
    assert usage["helper_models"] == ["claude-opus-5-5"]


def test_extract_usage_haiku_background_helper_not_listed():
    """D10: claude-haiku-* is CLI background work, never a helper suffix."""
    event = _d10_event(
        **{
            "claude-haiku-4-5-20251001": _HELPER,
            "claude-opus-5-5": _OPUS_SESSION,
        }
    )
    usage = warm_mod.extract_usage(event, primary_model="claude-opus-5-5")
    assert usage["model_id"] == "claude-opus-5-5"
    assert "helper_models" not in usage


def test_extract_usage_alias_bracket_qualifier():
    """D10: claude-opus-5-5 matches claude-opus-5-5[1m]."""
    event = _d10_event(
        **{
            "claude-opus-5-5[1m]": _OPUS_SESSION,
            "claude-sonnet-5": _SONNET_BIGGER,
        }
    )
    usage = warm_mod.extract_usage(event, primary_model="claude-opus-5-5")
    assert usage["model_id"] == "claude-opus-5-5[1m]"
    assert usage["context_tokens"] == 1000000
    assert usage["helper_models"] == ["claude-sonnet-5"]


def test_extract_usage_alias_dated_suffix():
    """D10: claude-opus-5-5 matches claude-opus-5-5-20251101."""
    event = _d10_event(
        **{
            "claude-opus-5-5-20251101": _OPUS_SESSION,
            "claude-sonnet-5": _SONNET_BIGGER,
        }
    )
    usage = warm_mod.extract_usage(event, primary_model="claude-opus-5-5")
    assert usage["model_id"] == "claude-opus-5-5-20251101"
    assert usage["context_tokens"] == 1000000


def test_extract_usage_primary_missing_from_model_usage_keeps_id():
    """D10: known session model not in modelUsage → keep id, borrow window."""
    event = _d10_event(**{"claude-sonnet-5": _SONNET_BIGGER})
    usage = warm_mod.extract_usage(event, primary_model="claude-opus-5-5")
    assert usage["model_id"] == "claude-opus-5-5"
    assert usage["context_tokens"] == 200000
    assert usage["helper_models"] == ["claude-sonnet-5"]


def test_extract_usage_does_not_alias_opus_5_to_opus_5_5():
    """D10: claude-opus-5 is not an alias of claude-opus-5-5."""
    event = _d10_event(**{"claude-opus-5-5": _OPUS_SESSION})
    usage = warm_mod.extract_usage(event, primary_model="claude-opus-5")
    assert usage["model_id"] == "claude-opus-5"
    assert usage["helper_models"] == ["claude-opus-5-5"]


async def test_warm_turn_labels_session_model_not_bigger_helper(
    manager, tmp_path, monkeypatch
):
    """D10: fake CLI init.model is Opus; Sonnet helper burns more tokens."""
    monkeypatch.setattr(warm_mod, "build_warm_args", _fake_args("usage_helpers"))
    profile = _fake_cwd(tmp_path, _profile())
    result = await manager.run_turn("c-d10", profile, "spawn a helper", "")
    assert result.ok and result.warm
    assert result.model_id == "claude-opus-5-5"
    assert result.context_tokens == 1000000
    assert result.helper_models == ["claude-sonnet-5"]
    payload = result.usage_payload()
    assert payload["model_id"] == "claude-opus-5-5"
    assert payload["helper_models"] == ["claude-sonnet-5"]
    assert payload["input_tokens"] == 100
    assert payload["output_tokens"] == 50


def test_extract_usage_context_fill_from_last_iteration():
    """Real claude result shape (2026-10-03): usage.iterations lists every
    model call; the last one is the current context fill."""
    event = {
        "type": "result",
        "usage": {
            "input_tokens": 30, "cache_read_input_tokens": 900000,
            "cache_creation_input_tokens": 60000, "output_tokens": 500,
            "iterations": [
                {"input_tokens": 10, "cache_read_input_tokens": 100000,
                 "cache_creation_input_tokens": 20000, "output_tokens": 100},
                {"input_tokens": 20, "cache_read_input_tokens": 200000,
                 "cache_creation_input_tokens": 40000, "output_tokens": 400},
            ],
        },
        "modelUsage": {"claude-opus-5-5": {
            "inputTokens": 30, "outputTokens": 500,
            "cacheReadInputTokens": 900000, "contextWindow": 1000000}},
    }
    got = warm_mod.extract_usage(event, primary_model="claude-opus-5-5")
    assert got["context_used_tokens"] == 240020
    assert got["context_tokens"] == 1000000
    # No iterations (older CLI / other kinds): field is 0, old fallback applies.
    del event["usage"]["iterations"]
    assert warm_mod.extract_usage(event)["context_used_tokens"] == 0
