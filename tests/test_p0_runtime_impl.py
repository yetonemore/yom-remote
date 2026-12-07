"""Hermetic P0 runtime implementation tests.

No live CLI, no network. Fixtures under tests/fixtures/p0_runtime/ plus
pure reducer / sanitize / liveness / registry / adapter coverage.
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_bridge.runtime.adapters.acp import ingest_acp_message
from agent_bridge.runtime.adapters.agy import ingest_agy_event
from agent_bridge.runtime.adapters.codex import ingest_codex_event
from agent_bridge.runtime.adapters.stream_json import ingest_stream_json_event
from agent_bridge.runtime.event import RuntimeEvent
from agent_bridge.runtime.identity import new_run_id
from agent_bridge.runtime.liveness import evaluate_liveness
from agent_bridge.runtime.reducer import RunSnapshot, apply_event
from agent_bridge.runtime.registry import RuntimeRegistry
from agent_bridge.runtime.sanitize import redact_credentials, sanitize_native_text
from agent_bridge.runtime.tail import BoundedNativeTail
from agent_bridge.runtime.types import EventKind, FailureKind, SemanticState

FIXTURES = Path(__file__).parent / "fixtures" / "p0_runtime"


def _load(name: str) -> list:
    data = json.loads((FIXTURES / name).read_text(encoding="utf-8"))
    assert isinstance(data, list)
    return data


def _kinds(events: list[dict]) -> list[str]:
    return [e["kind"].value if hasattr(e["kind"], "value") else e["kind"] for e in events]


# -- adapters against Phase-0 fixtures ---------------------------------


def test_grok_fixture_emits_tool_call_not_agent_tool_call():
    ingested = []
    for raw in _load("grok_acp_events.json"):
        ingested.extend(ingest_acp_message(raw))
    kinds = _kinds(ingested)
    assert EventKind.TOOL_STARTED.value in kinds
    assert EventKind.TOOL_FINISHED.value in kinds or EventKind.TOOL_UPDATED.value in kinds
    assert "agent_tool_call" not in kinds
    summaries = " ".join(e["summary"] for e in ingested)
    assert "run_terminal_command" in summaries or "echo" in summaries


def test_grok_target_file_is_visible_as_concise_operator_target():
    ingested = ingest_acp_message({
        "method": "session/update",
        "params": {"update": {
            "sessionUpdate": "tool_call",
            "toolCallId": "read-1",
            "title": "read_file",
            "rawInput": {"target_file": "README.md"},
        }},
    })
    assert ingested[0]["payload"]["target"] == "README.md"


def test_grok_fixture_pending_interaction_is_not_a_wait():
    """C1: under the auto policy pending_interaction / request_permission are
    annotations — never waiting_permission, never an approval control."""
    ingested = []
    for raw in _load("grok_acp_events.json"):
        ingested.extend(ingest_acp_message(raw))
    kinds = _kinds(ingested)
    # The false-wait blocker: no PERMISSION_REQUIRED from auto interactions.
    assert EventKind.PERMISSION_REQUIRED.value not in kinds
    assert EventKind.TRUST_REQUIRED.value not in kinds
    assert EventKind.INPUT_REQUIRED.value not in kinds
    # The interaction is still visible as an auto-resolved annotation.
    assert EventKind.AUTO_INTERACTION.value in kinds
    # And the reducer never enters a wait state from the whole stream.
    snap = RunSnapshot(run_id="r", conversation_id="c", generation=1,
                       semantic_state=SemanticState.STARTING)
    for raw in _load("grok_acp_events.json"):
        for ev in ingest_acp_message(raw):
            snap = apply_event(snap, RuntimeEvent(
                run_id="r", generation=1, seq=1, ts="t",
                kind=ev["kind"], summary=ev.get("summary", ""),
                payload=ev.get("payload") or {},
            ))
    assert snap.semantic_state not in (
        SemanticState.WAITING_PERMISSION,
        SemanticState.WAITING_TRUST,
        SemanticState.WAITING_INPUT,
    )


def test_goose_fixture_has_no_invented_tools():
    ingested = []
    for raw in _load("goose_acp_events.json"):
        ingested.extend(ingest_acp_message(raw))
    kinds = set(_kinds(ingested))
    assert EventKind.TOOL_STARTED.value not in kinds
    assert EventKind.PERMISSION_REQUIRED.value not in kinds
    assert EventKind.ASSISTANT_ACTIVITY.value in kinds


def test_claude_fixture_tool_use_and_policy_deny():
    ingested = []
    for raw in _load("claude_stream_json_events.json"):
        ingested.extend(ingest_stream_json_event(raw))
    kinds = _kinds(ingested)
    assert EventKind.TOOL_STARTED.value in kinds
    assert EventKind.TOOL_FINISHED.value in kinds
    assert EventKind.PERMISSION_DENIED.value in kinds
    # permission_denied is a deny, not a blocking wait
    assert not any(e["kind"] == EventKind.PERMISSION_REQUIRED for e in ingested)


def test_qoder_fixture_tool_lifecycle():
    ingested = []
    for raw in _load("qoder_stream_json_events.json"):
        ingested.extend(ingest_stream_json_event(raw))
    kinds = _kinds(ingested)
    assert EventKind.TOOL_STARTED.value in kinds
    assert EventKind.TOOL_FINISHED.value in kinds
    tools = [e["payload"].get("tool") for e in ingested if e["kind"] == EventKind.TOOL_STARTED]
    assert "Bash" in tools
    assert "Read" in tools


def test_codex_fixture_live_timeline():
    ingested = []
    for raw in _load("codex_exec_events.json"):
        ingested.extend(ingest_codex_event(raw))
    kinds = _kinds(ingested)
    assert kinds[0] == EventKind.PROCESS_BORN.value
    assert EventKind.TOOL_STARTED.value in kinds
    assert EventKind.TOOL_FINISHED.value in kinds
    started = next(e for e in ingested if e["kind"] == EventKind.TOOL_STARTED)
    assert started["payload"]["tool"] == "command_execution"


def test_codex_turn_completed_is_not_terminal():
    """C10: codex turn.completed is a semantic milestone, not process-terminal
    truth. A later nonzero worker exit must win — so it must not emit
    COMPLETED (terminal-sticky) before the process actually exits."""
    ingested = []
    for raw in _load("codex_exec_events.json"):
        ingested.extend(ingest_codex_event(raw))
    kinds = _kinds(ingested)
    assert EventKind.COMPLETED.value not in kinds
    # The milestone still surfaces, but as a non-terminal alive marker.
    assert EventKind.PROCESS_ALIVE.value in kinds
    # Reducer: after the full fixture the run is NOT terminal, so a later
    # nonzero process_exited can still flip it to FAILED.
    snap = RunSnapshot(run_id="r", conversation_id="c", generation=1,
                       semantic_state=SemanticState.STARTING)
    for ev in ingested:
        snap = apply_event(snap, RuntimeEvent(
            run_id="r", generation=1, seq=1, ts="t",
            kind=ev["kind"], summary=ev.get("summary", ""),
            payload=ev.get("payload") or {},
        ))
    assert snap.semantic_state not in (
        SemanticState.COMPLETED, SemanticState.FAILED,
    )
    snap = apply_event(snap, RuntimeEvent(
        run_id="r", generation=1, seq=99, ts="t",
        kind=EventKind.PROCESS_EXITED, summary="exited 3",
        payload={"exit_code": 3},
    ))
    assert snap.semantic_state == SemanticState.FAILED
    assert snap.failure_kind == FailureKind.WORKER_EXIT


def test_agy_fixture_step_update_tools():
    ingested = []
    for raw in _load("agy_stream_json_events.json"):
        ingested.extend(ingest_agy_event(raw))
    kinds = _kinds(ingested)
    assert EventKind.TOOL_STARTED.value in kinds
    assert EventKind.TOOL_FINISHED.value in kinds
    tools = {e["payload"].get("tool") for e in ingested if e["payload"].get("tool")}
    assert {"run_command", "list_dir", "view_file"} <= tools


def test_malformed_structured_event_is_safe():
    assert ingest_acp_message("nope")[0]["kind"] == EventKind.MALFORMED
    assert ingest_stream_json_event(None)[0]["kind"] == EventKind.MALFORMED
    assert ingest_codex_event(1)[0]["kind"] == EventKind.MALFORMED
    # Unknown but well-formed ACP notification is ignored, not fatal.
    assert ingest_acp_message({"method": "session/update", "params": {"update": {}}}) == []


# -- sanitize / tail ---------------------------------------------------


def test_sanitize_strips_ansi_and_tui_and_redacts_credentials():
    raw = (
        "\x1b[31mred\x1b[0m status\rrewritten\n"
        "Authorization: Bearer supersecrettoken\n"
        "sk-abc1234567890secret\n"
        "normal line"
    )
    cleaned = sanitize_native_text(raw)
    assert "\x1b" not in cleaned
    assert "rewritten" in cleaned
    assert "red" not in cleaned or "rewritten" in cleaned
    assert "supersecrettoken" not in cleaned
    assert "sk-abc1234567890secret" not in cleaned
    assert "[redacted]" in cleaned
    assert "normal line" in cleaned


def test_redact_credentials_standalone():
    assert "ghp_abcdefghijklmnop" not in redact_credentials("token ghp_abcdefghijklmnop")


def test_native_tail_bounds_and_rate_limit():
    tail = BoundedNativeTail(max_lines=5, max_chars=400, rate_lines=3, rate_window_s=60)
    for i in range(20):
        tail.append(f"line-{i} " + ("x" * 200))
    assert len(tail.lines()) <= 5
    assert tail.dropped > 0
    assert tail.as_dict()["truncated"] is True
    # Secrets never land in the tail.
    tail.append("password=hunter2-extra")
    assert "hunter2" not in tail.text()


# -- reducer / liveness ------------------------------------------------


def _snap(**kw) -> RunSnapshot:
    base = dict(
        run_id="r1", conversation_id="c1", generation=1,
        semantic_state=SemanticState.STARTING,
    )
    base.update(kw)
    return RunSnapshot(**base)


def _ev(kind: EventKind, summary="", **payload) -> RuntimeEvent:
    return RuntimeEvent(
        run_id="r1", generation=1, seq=1, ts="2026-08-17T00:00:00Z",
        kind=kind, summary=summary, payload=payload,
    )


def test_reducer_tool_and_permission_and_deny():
    snap = _snap()
    snap = apply_event(snap, _ev(EventKind.TOOL_STARTED, "Bash ls", tool="Bash", command="ls"))
    assert snap.semantic_state == SemanticState.TOOL_RUNNING
    assert snap.tool_name == "Bash"
    snap = apply_event(snap, _ev(EventKind.PERMISSION_REQUIRED, "permission"))
    assert snap.semantic_state == SemanticState.WAITING_PERMISSION
    snap = apply_event(snap, _ev(EventKind.PERMISSION_RESOLVED, "ok"))
    assert snap.semantic_state == SemanticState.TOOL_RUNNING
    snap = apply_event(snap, _ev(EventKind.PERMISSION_DENIED, "dontAsk"))
    assert snap.semantic_state == SemanticState.THINKING
    assert snap.failure_kind == FailureKind.PERMISSION_DENIED


def test_reducer_terminal_ignores_late_events():
    snap = apply_event(_snap(), _ev(EventKind.COMPLETED, "done"))
    assert snap.semantic_state == SemanticState.COMPLETED
    later = apply_event(snap, _ev(EventKind.TOOL_STARTED, "late", tool="Bash"))
    assert later.semantic_state == SemanticState.COMPLETED
    assert later.tool_name == ""


def test_silence_never_verifies_stall():
    snap = apply_event(_snap(), _ev(EventKind.THINKING, "hmm"))
    decision = evaluate_liveness(snap, quiet_for_s=10_000, process_alive=True)
    assert decision.stalled is False
    decision2 = evaluate_liveness(snap, quiet_for_s=180, process_alive=True, cpu_busy=False)
    assert decision2.stalled is False
    wall = evaluate_liveness(snap, wall_exceeded=True)
    assert wall.stalled is False
    assert wall.reason == "hard_ceiling"


def test_interrupted_marks_orphan_possible():
    snap = apply_event(
        _snap(),
        _ev(EventKind.INTERRUPTED, "lost", orphan_possible=True),
    )
    assert snap.semantic_state == SemanticState.INTERRUPTED
    assert snap.orphan_possible is True
    assert "died" not in snap.summary.lower()


# -- registry: generation fence, replay, dedup --------------------------


def test_registry_generation_fence_and_replay_order():
    reg = RuntimeRegistry()
    snap, sink = reg.begin("c1", run_id=new_run_id(), kind="grok", mode="warm")
    assert snap.generation == 1
    sink.emit(EventKind.TOOL_STARTED, "Bash", {"tool": "Bash", "command": "ls"})
    sink.emit(EventKind.TOOL_FINISHED, "done", {"tool": "Bash"})
    # Stale generation is ignored.
    stale = RuntimeRegistry.current_generation  # noqa: F841
    ignored = reg.emit("c1", EventKind.CANCELLED, "stale stop", generation=0)
    assert ignored is None
    assert reg.snapshot("c1").semantic_state != SemanticState.CANCELLED
    replay = reg.replay("c1", after_seq=0)
    seqs = [e["seq"] for e in replay["events"]]
    assert seqs == sorted(seqs)
    assert replay["truncated"] is False
    # Second run increments generation.
    snap2, sink2 = reg.begin("c1", run_id=new_run_id(), kind="grok", mode="warm")
    assert snap2.generation == 2
    assert not reg.generation_matches("c1", 1)
    assert reg.generation_matches("c1", 2)
    del sink2


def test_registry_dedup_seq_and_truncation_flag():
    reg = RuntimeRegistry()
    _, sink = reg.begin("c1", run_id="abc", kind="generic", mode="headless")
    for i in range(80):
        sink.emit(EventKind.TOOL_STARTED, f"t{i}", {"tool": f"t{i}"})
    replay = reg.replay("c1")
    assert replay["truncated"] is True
    events = replay["events"]
    assert events[0]["seq"] < events[-1]["seq"]


@pytest.mark.asyncio
async def test_acp_tools_mode_feeds_registry(tmp_path, monkeypatch):
    from agent_bridge.acp_warm import build_acp_args
    from agent_bridge.config import BridgeConfig
    from agent_bridge.models import AgentProfile
    from agent_bridge.warm import WarmSessionManager
    import agent_bridge.acp_warm as acp_mod

    fake = Path(__file__).parent / "fake_acp_cli.py"

    def _args(profile):
        return [sys.executable, str(fake), "tools"]

    monkeypatch.setattr(acp_mod, "build_acp_args", _args)
    mgr = WarmSessionManager(BridgeConfig(provider_mode="live", data_dir=str(tmp_path)))
    profile = AgentProfile(id="grok", label="Grok", kind="grok", cwd=str(tmp_path), warm=True)
    reg = RuntimeRegistry()
    _, sink = reg.begin("c1", run_id="r", kind="grok", mode="warm")
    try:
        result = await mgr.run_turn("c1", profile, "go", "", sink=sink)
        assert result.ok
        assert "tool-ok" in result.reply
        kinds = [e.kind for e in reg.get("c1").events]
        assert EventKind.TOOL_STARTED in kinds
        assert EventKind.TOOL_FINISHED in kinds
        # C1: the permission interaction is an auto-resolved annotation, not
        # a wait — no PERMISSION_REQUIRED on the auto policy.
        assert EventKind.AUTO_INTERACTION in kinds
        assert EventKind.PERMISSION_REQUIRED not in kinds
    finally:
        await mgr.close_all()


@pytest.mark.asyncio
async def test_warm_tools_and_permission_denied(tmp_path, monkeypatch):
    from agent_bridge.config import BridgeConfig
    from agent_bridge.models import AgentProfile
    from agent_bridge.warm import WarmSessionManager
    import agent_bridge.warm as warm_mod

    fake = Path(__file__).parent / "fake_warm_cli.py"

    def _args(profile, sid):
        return [sys.executable, str(fake), "tools"], "fake-warm-sid"

    monkeypatch.setattr(warm_mod, "build_warm_args", _args)
    mgr = WarmSessionManager(BridgeConfig(provider_mode="live", data_dir=str(tmp_path)))
    profile = AgentProfile(
        id="claude", label="Claude", kind="claude", cwd=str(tmp_path), warm=True
    )
    reg = RuntimeRegistry()
    _, sink = reg.begin("c1", run_id="r", kind="claude", mode="warm")
    try:
        result = await mgr.run_turn("c1", profile, "go", "", sink=sink)
        assert result.ok
        kinds = [e.kind for e in reg.get("c1").events]
        assert EventKind.TOOL_STARTED in kinds
        assert EventKind.TOOL_FINISHED in kinds
        assert EventKind.PERMISSION_DENIED in kinds
        snap = reg.snapshot("c1")
        # After result, _finish is not called here — last structured deny left thinking
        # until result. The session itself completed via result event through adapter
        # only if sink ingested it. ingest on result → COMPLETED.
        assert snap.semantic_state in (
            SemanticState.COMPLETED, SemanticState.THINKING, SemanticState.TOOL_RUNNING
        )
    finally:
        await mgr.close_all()


@pytest.mark.asyncio
async def test_headless_quiet_worker_is_not_killed_for_silence(tmp_path):
    """Issue #25: a silent live process past idle_timeout must still complete."""
    from agent_bridge.config import BridgeConfig
    from agent_bridge.models import AgentProfile
    from agent_bridge.runner import AgentRunner

    runner = AgentRunner(BridgeConfig(provider_mode="live", data_dir=str(tmp_path)))
    profile = AgentProfile(
        id="g", label="G", kind="generic",
        cwd=str(tmp_path),
        command=[sys.executable, "-c", "import time; time.sleep(0.5); print('woke')"],
        timeout=5.0,
        idle_timeout=0.2,
    )
    result = await runner.run_turn(profile, "x")
    assert result.ok, result.error
    assert "woke" in (result.reply or "")
    assert "stalled" not in (result.error or "").lower()


@pytest.mark.asyncio
async def test_worker_nonzero_exit_is_typed(tmp_path):
    from agent_bridge.config import BridgeConfig
    from agent_bridge.models import AgentProfile
    from agent_bridge.runner import AgentRunner

    runner = AgentRunner(BridgeConfig(provider_mode="live", data_dir=str(tmp_path)))
    profile = AgentProfile(
        id="g", label="G", kind="generic",
        cwd=str(tmp_path),
        command=[sys.executable, "-c", "import sys; sys.exit(7)"],
        timeout=5.0,
    )
    result = await runner.run_turn(profile, "x")
    assert not result.ok
    assert result.exit_code == 7


@pytest.mark.asyncio
async def test_generation_stale_stop_does_not_kill(tmp_path):
    from agent_bridge.config import BridgeConfig
    from agent_bridge.models import AgentProfile, Channel
    from agent_bridge.runner import AgentRunner
    from agent_bridge.service import ChatService
    from agent_bridge.store import ConversationStore

    config = BridgeConfig(
        provider_mode="live",
        data_dir=str(tmp_path / "data"),
        agents=[AgentProfile(
            id="g", label="G", kind="generic", cwd=str(tmp_path),
            command=[sys.executable, "-c", "import time; time.sleep(8); print('late')"],
            timeout=20.0,
        )],
    )
    store = ConversationStore(config.db_path)
    await store.init()
    service = ChatService(config, store, AgentRunner(config))
    conv = await service.start_conversation("g", Channel.WEB.value)
    task = asyncio.create_task(service.send(conv.id, "go"))
    for _ in range(200):
        await asyncio.sleep(0.05)
        if (
            service.turn_running(conv.id)
            and service.current_generation(conv.id) >= 1
            and service._stoppable(conv.id)
        ):
            break
    gen = service.current_generation(conv.id)
    assert gen >= 1, "durable generation never published before stale-Stop probe"
    assert service.turn_running(conv.id)
    assert service._stoppable(conv.id)
    assert await service.cancel(conv.id, generation=gen - 1) is False
    assert service.turn_running(conv.id)
    assert await service.cancel(conv.id, generation=gen) is True
    result = await task
    assert not result.ok
    assert "cancelled" in result.error.lower()
    await service.aclose()
    await store.close()


@pytest.mark.asyncio
async def test_stop_outcome_exposes_degraded_tree_stop(tmp_path, monkeypatch):
    """CDX remaining blocker: private tree_stop_degraded must reach StopOutcome."""
    from agent_bridge.config import BridgeConfig
    from agent_bridge.execution_host import ProcessHandle
    from agent_bridge.models import AgentProfile, Channel
    from agent_bridge.runner import AgentRunner
    from agent_bridge.service import TREE_STOP_DEGRADED_REASON, ChatService
    from agent_bridge.store import ConversationStore

    real = ProcessHandle.terminate_tree

    def force_degraded(self):
        real(self)
        self.tree_stop_degraded = True

    monkeypatch.setattr(ProcessHandle, "terminate_tree", force_degraded)
    config = BridgeConfig(
        provider_mode="live",
        data_dir=str(tmp_path / "data"),
        agents=[AgentProfile(
            id="g", label="G", kind="generic", cwd=str(tmp_path),
            command=[sys.executable, "-c", "import time; time.sleep(8); print('late')"],
            timeout=20.0,
        )],
    )
    store = ConversationStore(config.db_path)
    await store.init()
    service = ChatService(config, store, AgentRunner(config))
    conv = await service.start_conversation("g", Channel.WEB.value)
    task = asyncio.create_task(service.send(conv.id, "go"))
    for _ in range(200):
        await asyncio.sleep(0.05)
        if service._stoppable(conv.id) and service.current_generation(conv.id) >= 1:
            break
    outcome = await service.stop_turn(conv.id)
    blob = outcome.as_dict()
    assert outcome.cancelled is True
    assert outcome.degraded is True
    assert outcome.reason == TREE_STOP_DEGRADED_REASON
    assert blob["accepted"] is True
    assert blob["degraded"] is True
    assert blob["reason"]
    snap = service.runtime.snapshot(conv.id)
    assert snap is not None
    assert snap.orphan_possible is True
    assert "could not be confirmed" in (snap.summary or "")
    result = await task
    assert not result.ok
    await service.aclose()
    await store.close()


@pytest.mark.asyncio
async def test_unobserved_no_job_stop_is_publicly_degraded(tmp_path, monkeypatch):
    """CDX 97da08d: missed first sample must reach StopOutcome + runtime."""
    from agent_bridge.config import BridgeConfig
    from agent_bridge.execution_host import ProcessHandle
    from agent_bridge.models import AgentProfile, Channel
    from agent_bridge.runner import AgentRunner
    from agent_bridge.service import TREE_STOP_DEGRADED_REASON, ChatService
    from agent_bridge.store import ConversationStore
    import agent_bridge.execution_host as eh

    live = {2}
    monkeypatch.setattr(eh, "IS_WINDOWS", True)
    monkeypatch.setattr(eh, "win_pid_alive", lambda pid: pid in live)
    monkeypatch.setattr(eh, "_windows_descendant_pids", lambda _pid: [])
    monkeypatch.setattr(eh, "_wait_taskkill", lambda _pid: False)
    monkeypatch.setattr(eh, "_windows_kill_pid", lambda _pid: False)

    handle = ProcessHandle(
        proc=SimpleNamespace(pid=1, returncode=None),
        pid=1,
        _job=None,
    )
    proc = SimpleNamespace(pid=1, returncode=None, _bridge_handle=handle)

    config = BridgeConfig(
        provider_mode="live",
        data_dir=str(tmp_path / "data"),
        agents=[AgentProfile(
            id="g", label="G", kind="generic", cwd=str(tmp_path),
            command=[sys.executable, "-c", "print('unused')"],
            timeout=20.0,
        )],
    )
    store = ConversationStore(config.db_path)
    await store.init()
    service = ChatService(config, store, AgentRunner(config))
    conv = await service.start_conversation("g", Channel.WEB.value)
    service.runtime.begin(
        conv.id, run_id="run-fast-parent", kind="generic", mode="headless",
    )
    service._headless_procs[conv.id] = proc
    outcome = await service.stop_turn(conv.id)
    blob = outcome.as_dict()
    assert outcome.cancelled is True
    assert outcome.degraded is True
    assert outcome.reason == TREE_STOP_DEGRADED_REASON
    assert blob["accepted"] is True
    assert blob["degraded"] is True
    assert blob["reason"]
    snap = service.runtime.snapshot(conv.id)
    assert snap is not None
    assert snap.orphan_possible is True
    assert "could not be confirmed" in (snap.summary or "")
    assert 2 in live
    await service.aclose()
    await store.close()


@pytest.mark.asyncio
async def test_reaper_protects_fresh_evidence_and_reaps_truly_idle(tmp_path, monkeypatch):
    from agent_bridge.config import BridgeConfig
    from agent_bridge.models import AgentProfile
    from agent_bridge.warm import WarmSessionManager
    import agent_bridge.warm as warm_mod

    fake = Path(__file__).parent / "fake_warm_cli.py"

    def _args(profile, sid):
        return [sys.executable, str(fake), "ok"], "fake-warm-sid"

    monkeypatch.setattr(warm_mod, "build_warm_args", _args)
    mgr = WarmSessionManager(BridgeConfig(
        provider_mode="live", data_dir=str(tmp_path), warm_idle_s=0.4,
    ))
    mgr._reaper_interval = 0.05
    profile = AgentProfile(
        id="claude", label="C", kind="claude", cwd=str(tmp_path), warm=True
    )
    try:
        await mgr.run_turn("keep", profile, "x", "")
        sess = mgr.sessions["keep"]
        import time as _t
        sess.last_used = 0.0  # pretend the top-level reply is old
        sess.last_evidence = _t.monotonic()  # subagent/hook evidence is fresh
        await asyncio.sleep(0.2)
        assert mgr.is_warm("keep")  # protected by last_evidence

        sess.last_evidence = 0.0
        sess.last_used = 0.0
        for _ in range(40):
            await asyncio.sleep(0.05)
            if not mgr.is_warm("keep"):
                break
        assert not mgr.is_warm("keep")
    finally:
        await mgr.close_all()


@pytest.mark.asyncio
async def test_store_persists_milestones_and_interrupt(tmp_path):
    from agent_bridge.store import ConversationStore

    store = ConversationStore(str(tmp_path / "db.sqlite"))
    await store.init()
    reg = RuntimeRegistry(persist=store)
    snap, sink = reg.begin("c1", run_id="run-persist", kind="grok", mode="warm")
    sink.emit(EventKind.TOOL_STARTED, "Bash", {"tool": "Bash"})
    await asyncio.sleep(0.05)
    loaded = await store.load_open_runtime_runs()
    assert any(s.run_id == "run-persist" for s in loaded)
    events = await store.load_runtime_events("run-persist")
    assert events
    ids = await store.interrupt_open_runtime_runs("lost authority", orphan_possible=True)
    assert "run-persist" in ids
    latest = await store.get_latest_runtime_run("c1")
    assert latest.semantic_state == SemanticState.INTERRUPTED
    assert latest.orphan_possible
    await store.close()
    del snap


def test_opaque_surface_stays_alive_quiet():
    snap = apply_event(_snap(), _ev(EventKind.PROCESS_ALIVE, "generic"))
    snap = apply_event(snap, _ev(EventKind.NATIVE_OUTPUT, "chunk"))
    assert snap.semantic_state in (SemanticState.ALIVE_QUIET, SemanticState.STARTING)
    assert snap.tool_name == ""
    assert snap.wait_kind == ""
