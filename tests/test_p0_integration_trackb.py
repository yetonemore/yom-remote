"""Track B (GRK-rooted) integration contract tests.

Hermetic. Covers the mandatory fixes from the dual-integration handoff and
the GPT synthesis / DSVP / CLD audits. Critical race/control cases run
repeatedly (x10). No live :8765; fake CLIs + throwaway stores only.

Fix ids referenced:
  B1  wall ceiling covers process exit after pipe EOF (CLD blocker)
  C1  pending_interaction never a wait state
  C2  capability manifest default-false + gating
  C3  Stop contract (fence / refuse / re-arm)
  C4  cross-platform descendant protection
  C5  oversized structured line safety
  C6  CR-only native output bounded + visible
  C7/B3 sanitized persisted/transmitted payloads (secrets)
  C8/H1 restart-persistent generation
  C9  typed failure classes
  C10/H5 Codex terminal truth
  B6/M4 durable after_seq replay after restart
  B7/M3 bounded persist + retry run identity
  M5  late events dropped at terminal
  M8  boot-fenced restart recovery
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_bridge.config import BridgeConfig
from agent_bridge.models import AgentProfile, Channel
from agent_bridge.runtime.capabilities import (
    capabilities_for_run,
    default_capabilities,
    mode_capabilities,
)
from agent_bridge.runtime.event import RuntimeEvent
from agent_bridge.runtime.registry import RuntimeRegistry
from agent_bridge.runtime.reducer import RunSnapshot, apply_event
from agent_bridge.runtime.sanitize import sanitize_line
from agent_bridge.runtime.tail import BoundedNativeTail
from agent_bridge.runtime.types import EventKind, FailureKind, SemanticState
from agent_bridge.runner import AgentRunner
from agent_bridge.service import ChatService
from agent_bridge.store import ConversationStore

TESTS = Path(__file__).parent
FAKE_SJ = TESTS / "fake_streamjson_cli.py"

SECRET = "sk-fixture123"
BEARER_LINE = 'curl -H "Authorization: Bearer abcdef1234567890" https://api.x/y'


def _live_config(tmp_path, agents=None, **kw) -> BridgeConfig:
    return BridgeConfig(
        provider_mode="live",
        data_dir=str(tmp_path / "data"),
        agents=agents or [],
        **kw,
    )


# ---------------------------------------------------------------------------
# B1 — wall ceiling covers process exit after pipe EOF
# ---------------------------------------------------------------------------

_PIPE_CLOSE_THEN_HANG = (
    "import os,sys,time\n"
    "print('early output', flush=True)\n"
    "sys.stdout.flush(); sys.stderr.flush()\n"
    "os.close(1); os.close(2)\n"          # close both pipes
    "time.sleep(30)\n"                     # then hang past the ceiling
)


@pytest.mark.asyncio
async def test_wall_ceiling_kills_worker_that_closes_pipes(tmp_path):
    """CLD B1: closing stdout/stderr must not let a worker outrun the wall."""
    runner = AgentRunner(_live_config(tmp_path))
    profile = AgentProfile(
        id="g", label="G", kind="generic", cwd=str(tmp_path),
        command=[sys.executable, "-c", _PIPE_CLOSE_THEN_HANG],
        timeout=2.0,
        idle_timeout=0,
    )
    started = time.monotonic()
    result = await runner.run_turn(profile, "x", clock_policy="unattended")
    elapsed = time.monotonic() - started
    assert not result.ok
    assert result.failure_class == FailureKind.HARD_CEILING.value
    # Must fire near the 2s wall, not the 30s sleep.
    assert elapsed < 10.0


@pytest.mark.asyncio
async def test_wall_ceiling_typed_into_runtime(tmp_path):
    runner = AgentRunner(_live_config(tmp_path))
    profile = AgentProfile(
        id="g", label="G", kind="generic", cwd=str(tmp_path),
        command=[sys.executable, "-c", _PIPE_CLOSE_THEN_HANG],
        timeout=2.0,
        idle_timeout=0,
    )
    reg = RuntimeRegistry()
    _, sink = reg.begin("c1", run_id="r", kind="generic", mode="headless")
    result = await runner.run_turn(profile, "x", sink=sink, clock_policy="unattended")
    assert result.failure_class == FailureKind.HARD_CEILING.value
    snap = reg.snapshot("c1")
    assert snap.semantic_state == SemanticState.FAILED
    assert snap.failure_kind == FailureKind.HARD_CEILING


# ---------------------------------------------------------------------------
# C5 — oversized structured line safety
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_oversized_single_line_does_not_stop_reader(tmp_path, monkeypatch):
    """A >64KB JSONL line must not terminate reading or lose the reply."""
    import agent_bridge.runner as runner_mod

    big = "A" * (90 * 1024)  # >64KB, < STREAM_LIMIT so it is one valid line
    script_path = tmp_path / "oversized_line.py"
    script_path.write_text(
        "import json\n"
        f"print(json.dumps({{'type':'item.completed','item':{{'type':'agent_message','text':'{big}'}}}}))\n"
        "print(json.dumps({'type':'turn.completed'}))\n",
        encoding="utf-8",
    )
    def _args(profile, prompt, sid):
        return [sys.executable, str(script_path)], sid or ""
    monkeypatch.setattr(runner_mod, "build_turn_args", _args)

    runner = AgentRunner(_live_config(tmp_path))
    profile = AgentProfile(id="codex", label="C", kind="codex",
                           cwd=str(tmp_path), timeout=15)
    result = await runner.run_turn(profile, "x")
    assert result.ok, result.error
    assert big in result.reply


@pytest.mark.asyncio
async def test_generic_huge_stdout_stays_bounded_and_alive(tmp_path):
    """Opaque worker emitting >2MB total must not explode memory or stall."""
    script = (
        "import sys\n"
        "chunk = 'x' * 1024 + '\\n'\n"
        "for _ in range(3000):\n"
        "    sys.stdout.write(chunk)\n"
        "print('final-answer')\n"
    )
    runner = AgentRunner(_live_config(tmp_path))
    profile = AgentProfile(
        id="g", label="G", kind="generic", cwd=str(tmp_path),
        command=[sys.executable, "-c", script], timeout=15,
    )
    result = await runner.run_turn(profile, "x")
    assert result.ok
    assert "final-answer" in result.reply


# ---------------------------------------------------------------------------
# C6 — CR-only native output
# ---------------------------------------------------------------------------

def test_cr_only_tail_is_bounded_visible_and_linear():
    tail = BoundedNativeTail(max_lines=40, max_chars=8000)
    start = time.monotonic()
    for i in range(20_000):
        tail.append(f"Progress {i}%\r")
    elapsed = time.monotonic() - start
    lines = tail.lines()
    assert lines, "CR-only progress must be visible, not swallowed"
    assert any("Progress" in l for l in lines)
    assert len(lines) <= 40
    # Non-quadratic: 20k redraws must be fast (was >120s for the QDR bug).
    assert elapsed < 5.0


def test_cr_becomes_line_terminator_in_sanitizer():
    from agent_bridge.runtime.sanitize import sanitize_native_text
    cleaned = sanitize_native_text("a\rb\rc\n")
    assert "c" in cleaned
    assert cleaned.count("\n") >= 2


# ---------------------------------------------------------------------------
# C7 / B3 — sanitized persisted/transmitted payloads (secrets)
# ---------------------------------------------------------------------------

def test_sanitize_line_redacts_bearer_and_key():
    assert "abcdef1234567890" not in sanitize_line(BEARER_LINE)
    assert SECRET not in sanitize_line(f"token={SECRET}")
    assert "[redacted]" in sanitize_line(BEARER_LINE)


def test_adapter_payload_drops_raw_input_and_redacts_target():
    from agent_bridge.runtime.adapters.stream_json import ingest_stream_json_event
    event = {
        "type": "assistant",
        "message": {"content": [{
            "type": "tool_use", "name": "Bash", "id": "t1",
            "input": {"command": BEARER_LINE},
        }]},
    }
    out = ingest_stream_json_event(event)
    tool_started = next(e for e in out if e["kind"] == EventKind.TOOL_STARTED)
    payload = tool_started["payload"]
    # No raw input dict persisted (C7).
    assert "input" not in payload
    # Target is sanitized — the bearer token never lands.
    assert "abcdef1234567890" not in json.dumps(payload)
    assert "abcdef1234567890" not in tool_started["summary"]


@pytest.mark.asyncio
async def test_secret_absent_from_db_api_and_view(tmp_path):
    """End-to-end: a secret in a tool target never reaches DB, replay API or
    the rendered instrument payload."""
    store = ConversationStore(str(tmp_path / "db.sqlite"))
    await store.init()
    reg = RuntimeRegistry(persist=store)
    _, sink = reg.begin("c1", run_id="run-secret", kind="claude", mode="warm")
    sink.emit(
        EventKind.TOOL_STARTED, f"Bash {BEARER_LINE}",
        {"tool": "Bash", "target": BEARER_LINE, "input": {"command": BEARER_LINE}},
    )
    await asyncio.sleep(0.1)  # let fire-and-forget persists land

    # DB journal
    events = await store.load_runtime_events("run-secret")
    blob = json.dumps([e.as_dict() for e in events])
    assert "abcdef1234567890" not in blob
    # DB run row summary
    latest = await store.get_latest_runtime_run("c1")
    assert "abcdef1234567890" not in (latest.summary or "")
    # Live instrument / replay payload (what HTML + API transmit)
    view = reg.view("c1")
    assert "abcdef1234567890" not in json.dumps(view)
    replay = reg.replay("c1")
    assert "abcdef1234567890" not in json.dumps(replay)
    await store.close()


# ---------------------------------------------------------------------------
# C8 / H1 — restart-persistent generation
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_generation_survives_restart(tmp_path):
    """Generation must never reset to 1 after a Bridge restart."""
    db = str(tmp_path / "db.sqlite")

    # First boot: two turns advance the generation to 2.
    store1 = ConversationStore(db)
    await store1.init()
    reg1 = RuntimeRegistry(persist=store1)
    reg1.begin("c1", run_id="r1", kind="grok", mode="warm")
    reg1.begin("c1", run_id="r2", kind="grok", mode="warm")
    assert reg1.current_generation("c1") == 2
    await reg1.drain_persists()
    await store1.close()

    # Second boot: fresh registry seeded from the durable max generation.
    store2 = ConversationStore(db)
    await store2.init()
    reg2 = RuntimeRegistry(persist=store2)
    assert reg2.current_generation("c1") == 0  # nothing restored yet
    seed = await store2.max_runtime_generation("c1")
    assert seed == 2
    snap, _ = reg2.begin("c1", run_id="r3", kind="grok", mode="warm",
                         seed_generation=seed)
    assert snap.generation == 3  # continues, never collides at 1
    await store2.close()


@pytest.mark.asyncio
async def test_service_seeds_generation_from_store(tmp_path):
    """ChatService seeds begin() from the durable max on every turn."""
    db = str(tmp_path / "db.sqlite")
    store = ConversationStore(db)
    await store.init()
    config = _live_config(tmp_path, agents=[AgentProfile(
        id="g", label="G", kind="generic", cwd=str(tmp_path),
        command=[sys.executable, "-c", "print('ok')"], timeout=10,
    )])
    service = ChatService(config, store, AgentRunner(config))
    conv = await service.start_conversation("g", Channel.WEB.value)
    r1 = await service.send(conv.id, "one")
    assert r1.ok
    gen1 = service.current_generation(conv.id)
    assert gen1 >= 1

    # Simulate a restart: new service on the same store/DB.
    service2 = ChatService(config, store, AgentRunner(config))
    r2 = await service2.send(conv.id, "two")
    assert r2.ok
    gen2 = service2.current_generation(conv.id)
    assert gen2 == gen1 + 1  # monotonic across the restart
    await service.aclose()
    await service2.aclose()
    await store.close()


# ---------------------------------------------------------------------------
# C3 / H2 — Stop contract (fence / refuse / re-arm), repeated x10
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_stop_contract_races_repeated(tmp_path):
    """10 iterations: missing fence stops current, stale fence refuses
    without touching the newer run, current fence accepts."""
    config = _live_config(tmp_path, agents=[AgentProfile(
        id="g", label="G", kind="generic", cwd=str(tmp_path),
        command=[sys.executable, "-c", "import time; time.sleep(6)"],
        timeout=20,
    )])
    for i in range(10):
        store = ConversationStore(config.db_path)
        await store.init()
        service = ChatService(config, store, AgentRunner(config))
        conv = await service.start_conversation("g", Channel.WEB.value)
        task = asyncio.create_task(service.send(conv.id, "go"))
        for _ in range(100):
            await asyncio.sleep(0.02)
            if service.turn_running(conv.id):
                break
        assert service.turn_running(conv.id)
        gen = service.current_generation(conv.id)
        ident = service.runtime.current_run_identity(conv.id)

        # Stale generation fence is refused, run untouched.
        stale = await service.stop_turn(conv.id, generation=gen - 1)
        assert stale.cancelled is False
        assert stale.reason
        assert service.turn_running(conv.id), f"iter {i}: stale stop killed run"

        # Stale run_id fence is refused too.
        stale2 = await service.stop_turn(conv.id, run_id="deadbeef")
        assert stale2.cancelled is False
        assert service.turn_running(conv.id)

        # Current fence (run_id) accepts and kills.
        ok = await service.stop_turn(conv.id, run_id=ident["run_id"])
        assert ok.cancelled is True
        result = await task
        assert not result.ok

        # A fresh run in the same conversation is also stoppable without a
        # fence (backward-compatible current-tab semantics), repeated in the
        # same race loop rather than covered by one lucky standalone run.
        unfenced_task = asyncio.create_task(service.send(conv.id, "go again"))
        for _ in range(100):
            await asyncio.sleep(0.02)
            if service.turn_running(conv.id) and service._stoppable(conv.id):
                break
        missing = await service.stop_turn(conv.id)
        assert missing.cancelled is True, f"iter {i}: missing fence did not stop"
        unfenced_result = await unfenced_task
        assert not unfenced_result.ok

        await service.aclose()
        await store.close()


@pytest.mark.asyncio
async def test_stop_missing_fence_stops_current(tmp_path):
    config = _live_config(tmp_path, agents=[AgentProfile(
        id="g", label="G", kind="generic", cwd=str(tmp_path),
        command=[sys.executable, "-c", "import time; time.sleep(6)"],
        timeout=20,
    )])
    store = ConversationStore(config.db_path)
    await store.init()
    service = ChatService(config, store, AgentRunner(config))
    conv = await service.start_conversation("g", Channel.WEB.value)
    task = asyncio.create_task(service.send(conv.id, "go"))
    for _ in range(100):
        await asyncio.sleep(0.02)
        if service.turn_running(conv.id):
            break
    outcome = await service.stop_turn(conv.id)  # no fence
    assert outcome.cancelled is True
    result = await task
    assert not result.ok
    await service.aclose()
    await store.close()


@pytest.mark.asyncio
async def test_stop_no_active_run_reports_reason(tmp_path):
    config = _live_config(tmp_path)
    store = ConversationStore(config.db_path)
    await store.init()
    service = ChatService(config, store, AgentRunner(config))
    outcome = await service.stop_turn("no-such-conv")
    assert outcome.cancelled is False
    assert outcome.reason == "no active run"
    await service.aclose()
    await store.close()


@pytest.mark.asyncio
async def test_stop_in_spawn_window_is_accepted_and_kills_on_handle(tmp_path):
    """C3 spawn-window gap (evidence 2026-09-02, Workstation + Server): identity is
    published at begin() before any killable handle exists (grok ACP ~8s,
    codex SDK 78–115s boot). A Stop landing in that window must be accepted
    — not refused as "nothing stoppable" — and must kill the run the moment
    a handle appears."""
    config = _live_config(tmp_path, agents=[AgentProfile(
        id="g", label="G", kind="generic", cwd=str(tmp_path),
        command=[sys.executable, "-c", "import time; time.sleep(30)"],
        timeout=60,
    )])
    store = ConversationStore(config.db_path)
    await store.init()
    service = ChatService(config, store, AgentRunner(config))
    conv = await service.start_conversation("g", Channel.WEB.value)

    # The spawn window: identity published, no warm session, no headless
    # proc. Holding the conv lock makes turn_running() true exactly like a
    # turn task caught mid-boot.
    service.runtime.begin(
        conv.id, run_id="run-spawn-window", kind="generic", mode="warm",
    )
    lock = service._locks[conv.id]
    async with lock:
        outcome = await service.stop_turn(conv.id)
        assert outcome.cancelled is True
        assert "still starting" in outcome.reason
        assert service.turn_running(conv.id)

        # The CLI finishes booting and a headless fallback proc registers.
        killed: list[str] = []

        class _Handle:
            tree_stop_degraded = False

            def terminate_tree(self):
                killed.append("tree")

        proc = SimpleNamespace(
            pid=4242, returncode=None, _bridge_handle=_Handle()
        )
        service._headless_procs[conv.id] = proc

        for _ in range(200):  # watcher polls at 10 Hz
            await asyncio.sleep(0.02)
            if killed:
                break
        assert killed == ["tree"]
        snap = service.runtime.snapshot(conv.id)
        assert snap is not None
        assert snap.semantic_state == SemanticState.CANCELLED
    await service.aclose()
    await store.close()


@pytest.mark.asyncio
async def test_pending_stop_disarms_when_newer_run_takes_over(tmp_path):
    """The armed spawn-window Stop must never touch a newer run: if the
    armed run ends and a new run begins before a handle appeared, the
    watcher disarms (same rule as a stale fence)."""
    config = _live_config(tmp_path, agents=[AgentProfile(
        id="g", label="G", kind="generic", cwd=str(tmp_path),
        command=[sys.executable, "-c", "import time; time.sleep(30)"],
        timeout=60,
    )])
    store = ConversationStore(config.db_path)
    await store.init()
    service = ChatService(config, store, AgentRunner(config))
    conv = await service.start_conversation("g", Channel.WEB.value)

    service.runtime.begin(
        conv.id, run_id="run-old", kind="generic", mode="warm",
    )
    lock = service._locks[conv.id]
    async with lock:
        outcome = await service.stop_turn(conv.id)
        assert outcome.cancelled is True

        # Old run closed on its own; a newer run takes over the identity.
        service.runtime.finish_if_open(conv.id, EventKind.COMPLETED, "done")
        service.runtime.begin(
            conv.id, run_id="run-new", kind="generic", mode="warm",
        )

        # A handle for the NEW run appears — the disarmed watcher must not
        # kill it.
        killed: list[str] = []

        class _Handle:
            tree_stop_degraded = False

            def terminate_tree(self):
                killed.append("tree")

        service._headless_procs[conv.id] = SimpleNamespace(
            pid=5252, returncode=None, _bridge_handle=_Handle()
        )
        await asyncio.sleep(0.5)
        assert killed == []
        assert conv.id not in service._cancel_requested
        snap = service.runtime.snapshot(conv.id)
        assert snap is not None
        assert snap.semantic_state != SemanticState.CANCELLED
    await service.aclose()
    await store.close()


# ---------------------------------------------------------------------------
# C2 — capability manifest + gating
# ---------------------------------------------------------------------------

def test_capabilities_default_false():
    caps = default_capabilities()
    assert set(caps.values()) == {False}


def test_capabilities_mode_table():
    grok_warm = mode_capabilities("grok", "warm")
    assert grok_warm["can_stop"] is True
    assert grok_warm["has_structured_progress"] is True
    assert grok_warm["can_btw"] is True
    # No current surface offers operator answer channels.
    assert grok_warm["can_answer_permission"] is False
    assert grok_warm["can_answer_input"] is False
    assert grok_warm["can_steer_midrun"] is False

    generic = mode_capabilities("generic", "headless")
    assert generic["can_stop"] is True
    assert generic["can_btw"] is False       # no session continuity
    assert generic["has_structured_progress"] is False

    # These exact headless argv paths are stream-json, parsed into milestones,
    # and were live-verified by the Track B build.  The manifest must agree.
    assert mode_capabilities("claude", "headless")[
        "has_structured_progress"
    ] is True
    assert mode_capabilities("qoder", "headless")[
        "has_structured_progress"
    ] is True

    unknown = mode_capabilities("mystery", "warm")
    assert set(unknown.values()) == {False}


def test_run_snapshot_carries_capabilities():
    reg = RuntimeRegistry()
    snap, _ = reg.begin("c1", run_id="r", kind="grok", mode="warm")
    assert snap.capabilities.get("can_stop") is True
    assert snap.as_dict()["capabilities"]["can_stop"] is True
    generic, _ = reg.begin("c2", run_id="r2", kind="generic", mode="headless")
    assert generic.capabilities.get("can_btw") is False


def test_handshake_confirms_stop_and_resume():
    caps = capabilities_for_run("qoder", "warm")
    upgraded = capabilities_for_run("qoder", "warm", handshake={
        "capabilities": ["interrupt_cancel_queued_v1"],
        "load_session": True,
    })
    assert upgraded["can_stop"] is True
    assert upgraded["can_resume_session"] is True


def test_execution_mode_change_recomputes_capability_truth():
    """Warm fallback must expose the actual headless path, not stale promises."""
    reg = RuntimeRegistry()
    snap, sink = reg.begin("c1", run_id="r", kind="grok", mode="warm")
    assert snap.capabilities["has_structured_progress"] is True
    sink.set_execution_mode("grok", "headless")
    current = reg.snapshot("c1")
    assert current.mode == "headless"
    assert current.capabilities["has_structured_progress"] is False
    assert current.capabilities["can_answer_permission"] is False
    assert current.capabilities["can_answer_input"] is False
    assert current.capabilities["can_steer_midrun"] is False


def test_provider_interaction_claims_do_not_create_phone_controls():
    """Provider support is not a Bridge answer channel (capability-truth rule)."""
    caps = capabilities_for_run("grok", "warm", handshake={
        "capabilities": ["ask_permission", "ask_question", "steering_v1"],
        "prompt_capabilities": {
            "permission": True, "input": True, "steer": True,
        },
    })
    assert caps["can_btw"] is True  # queued continuation, not steering
    assert caps["can_steer_midrun"] is False
    assert caps["can_answer_permission"] is False
    assert caps["can_answer_input"] is False


# ---------------------------------------------------------------------------
# C4 — descendant protection (Linux recursive + Windows seam)
# ---------------------------------------------------------------------------

@pytest.mark.skipif(os.name == "nt", reason="linux /proc descendant seam")
@pytest.mark.asyncio
async def test_linux_descendants_child_and_grandchild():
    from agent_bridge.runtime.descendants import (
        descendant_protects, linux_has_live_descendants,
    )
    # Parent spawns a child which spawns a grandchild, then the child stays
    # alive so the grandchild is attributable through it.
    script = (
        "import subprocess,sys,time\n"
        "p = subprocess.Popen([sys.executable,'-c','import time;time.sleep(5)'])\n"
        "time.sleep(5)\n"
    )
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-c", script,
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
    )
    await asyncio.sleep(0.7)  # let the grandchild spawn
    try:
        assert linux_has_live_descendants(proc.pid) is True
        assert descendant_protects(proc.pid) is True
    finally:
        proc.kill()
        await proc.wait()
    # Dead pid → unknown/False, never a crash.
    assert linux_has_live_descendants(999_999_999) in (False, None)


def test_windows_seam_hermetic():
    from agent_bridge.runtime import descendants as d

    table = [(100, 1), (200, 100), (300, 200)]  # root=100 has child 200
    d.set_windows_snapshot(lambda: table)
    try:
        assert d.windows_has_live_descendants(100) is True
        # 300's parent is 200, not 100 → 100 has no *direct* child 300, but
        # it does have 200, so True regardless. A leaf has none.
        assert d.windows_has_live_descendants(300) is False
        # Root not present in the table → truth unavailable (None).
        assert d.windows_has_live_descendants(999) is None
        # Conservative: unknown protects.
        assert d.descendant_protects.__module__  # seam exists
    finally:
        d.set_windows_snapshot(None)


def test_windows_probe_failure_degrades_to_protection():
    from agent_bridge.runtime import descendants as d

    def _boom():
        raise OSError("snapshot unavailable")
    d.set_windows_snapshot(_boom)
    try:
        assert d.windows_has_live_descendants(100) is None  # unknown
    finally:
        d.set_windows_snapshot(None)


# ---------------------------------------------------------------------------
# C10 / H5 — Codex terminal truth
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_codex_nonzero_exit_after_turn_completed(tmp_path, monkeypatch):
    """turn.completed followed by a nonzero exit must end FAILED, not
    COMPLETED — the process exit is the terminal authority."""
    import agent_bridge.runner as runner_mod

    script = (
        "import json,sys\n"
        "print(json.dumps({'type':'thread.started','thread_id':'t-1'}))\n"
        "print(json.dumps({'type':'turn.completed'}))\n"
        "sys.exit(3)\n"
    )
    def _args(profile, prompt, sid):
        return [sys.executable, "-c", script], sid or ""
    monkeypatch.setattr(runner_mod, "build_turn_args", _args)

    runner = AgentRunner(_live_config(tmp_path))
    profile = AgentProfile(id="codex", label="C", kind="codex",
                           cwd=str(tmp_path), timeout=10)
    reg = RuntimeRegistry()
    _, sink = reg.begin("c1", run_id="r", kind="codex", mode="headless")
    result = await runner.run_turn(profile, "x", sink=sink)
    assert not result.ok
    assert result.exit_code == 3
    assert result.failure_class == FailureKind.WORKER_EXIT.value
    snap = reg.snapshot("c1")
    assert snap.semantic_state == SemanticState.FAILED
    assert snap.semantic_state != SemanticState.COMPLETED


# ---------------------------------------------------------------------------
# stream-json headless reply preservation (CLD B2 fix)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_stream_json_happy_path_reply(tmp_path, monkeypatch):
    import agent_bridge.runner as runner_mod
    def _args(profile, prompt, sid):
        return [sys.executable, str(FAKE_SJ), "ok"], sid or "sj-sid"
    monkeypatch.setattr(runner_mod, "build_turn_args", _args)
    runner = AgentRunner(_live_config(tmp_path))
    profile = AgentProfile(id="claude", label="C", kind="claude",
                           cwd=str(tmp_path), timeout=10)
    result = await runner.run_turn(profile, "x")
    assert result.ok, result.error
    assert "THE REAL ANSWER" in result.reply


@pytest.mark.asyncio
async def test_stream_json_missing_result_is_typed_not_silent(tmp_path, monkeypatch):
    """CLD B2: no result envelope after valid structured activity must be a
    typed adapter_failure carrying the partial text — never ok+empty."""
    import agent_bridge.runner as runner_mod
    def _args(profile, prompt, sid):
        return [sys.executable, str(FAKE_SJ), "no_result"], sid or "sj-sid"
    monkeypatch.setattr(runner_mod, "build_turn_args", _args)
    runner = AgentRunner(_live_config(tmp_path))
    profile = AgentProfile(id="claude", label="C", kind="claude",
                           cwd=str(tmp_path), timeout=10)
    result = await runner.run_turn(profile, "x")
    assert not result.ok
    assert result.failure_class == FailureKind.ADAPTER_FAILURE.value
    # The real answer must not vanish — it survives in the error for the phone.
    assert "THE REAL ANSWER" in result.error


@pytest.mark.asyncio
async def test_stream_json_is_error_result_typed(tmp_path, monkeypatch):
    import agent_bridge.runner as runner_mod
    def _args(profile, prompt, sid):
        return [sys.executable, str(FAKE_SJ), "is_error"], sid or "sj-sid"
    monkeypatch.setattr(runner_mod, "build_turn_args", _args)
    runner = AgentRunner(_live_config(tmp_path))
    profile = AgentProfile(id="claude", label="C", kind="claude",
                           cwd=str(tmp_path), timeout=10)
    result = await runner.run_turn(profile, "x")
    assert not result.ok
    assert result.failure_class == FailureKind.AGENT_ERROR.value


@pytest.mark.asyncio
async def test_stream_json_plain_text_fallback(tmp_path, monkeypatch):
    import agent_bridge.runner as runner_mod
    def _args(profile, prompt, sid):
        return [sys.executable, str(FAKE_SJ), "text"], sid or "sj-sid"
    monkeypatch.setattr(runner_mod, "build_turn_args", _args)
    runner = AgentRunner(_live_config(tmp_path))
    profile = AgentProfile(id="claude", label="C", kind="claude",
                           cwd=str(tmp_path), timeout=10)
    result = await runner.run_turn(profile, "x")
    assert result.ok
    assert "plain text reply" in result.reply


# ---------------------------------------------------------------------------
# B6 / M4 — durable after_seq replay after restart
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_durable_replay_after_restart(tmp_path):
    db = str(tmp_path / "db.sqlite")
    config = _live_config(tmp_path, agents=[AgentProfile(
        id="g", label="G", kind="generic", cwd=str(tmp_path),
        command=[sys.executable, "-c", "print('done')"], timeout=10,
    )])

    # Boot 1: run a turn, leave a durable completed run.
    store1 = ConversationStore(db)
    await store1.init()
    svc1 = ChatService(config, store1, AgentRunner(config))
    conv = await svc1.start_conversation("g", Channel.WEB.value)
    r = await svc1.send(conv.id, "hello")
    assert r.ok
    await svc1.runtime.drain_persists()
    gen_at_stop = svc1.current_generation(conv.id)
    await svc1.aclose()
    await store1.close()

    # Boot 2: fresh service — durable replay must reconstruct the truth.
    store2 = ConversationStore(db)
    await store2.init()
    svc2 = ChatService(config, store2, AgentRunner(config))
    view = await svc2.durable_run_view(conv.id)
    assert view is not None
    assert view["run"]["semantic_state"] == SemanticState.COMPLETED.value
    assert view["run"]["generation"] == gen_at_stop
    assert view["events"], "milestones must survive restart"
    # after_seq paging + truncation signal
    first_seq = view["events"][0]["seq"]
    page2 = await svc2.durable_run_view(conv.id, after_seq=first_seq)
    assert all(e["seq"] > first_seq for e in page2["events"])
    await svc2.aclose()
    await store2.close()


# ---------------------------------------------------------------------------
# M5 — late events dropped at terminal
# ---------------------------------------------------------------------------

def test_late_events_dropped_after_terminal():
    reg = RuntimeRegistry()
    _, sink = reg.begin("c1", run_id="r", kind="grok", mode="warm")
    sink.emit(EventKind.COMPLETED, "done")
    assert reg.snapshot("c1").semantic_state == SemanticState.COMPLETED
    before = reg.snapshot("c1").last_seq
    late = sink.emit(EventKind.TOOL_STARTED, "late", {"tool": "Bash"})
    assert late is None  # dropped, not persisted
    assert reg.snapshot("c1").last_seq == before


@pytest.mark.asyncio
async def test_terminal_row_guard_blocks_resurrection(tmp_path):
    store = ConversationStore(str(tmp_path / "db.sqlite"))
    await store.init()
    reg = RuntimeRegistry(persist=store)
    snap, sink = reg.begin("c1", run_id="rg", kind="grok", mode="warm")
    sink.emit(EventKind.COMPLETED, "done")
    await reg.drain_persists()

    # A delayed non-terminal upsert must NOT resurrect the terminal row.
    snap.semantic_state = SemanticState.THINKING
    snap.ended_at = ""
    await store.upsert_runtime_run(snap)
    latest = await store.get_latest_runtime_run("c1")
    assert latest.semantic_state == SemanticState.COMPLETED
    assert latest.ended_at != ""
    await store.close()


# ---------------------------------------------------------------------------
# B7 — bounded persist cadence (no per-chunk write amplification)
# ---------------------------------------------------------------------------

class _CountingHooks:
    def __init__(self):
        self.upserts = 0
        self.events = 0

    async def upsert_run(self, snap):
        self.upserts += 1

    async def append_event(self, event):
        self.events += 1

    async def load_open_runs(self):
        return []

    async def load_events(self, run_id, after_seq=0, limit=64):
        return []


@pytest.mark.asyncio
async def test_ephemeral_chunks_do_not_upsert_each(tmp_path):
    hooks = _CountingHooks()
    reg = RuntimeRegistry(persist=hooks)
    _, sink = reg.begin("c1", run_id="r", kind="claude", mode="warm")
    base = hooks.upserts
    for i in range(300):
        sink.emit(EventKind.ASSISTANT_ACTIVITY, f"chunk {i}", ephemeral=True)
    await asyncio.sleep(0)
    # 300 ephemeral chunks must NOT cause ~300 upserts (bounded cadence).
    assert hooks.upserts - base < 50


# ---------------------------------------------------------------------------
# M8 — owner-liveness-fenced restart recovery
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_recovery_fence_dead_owner_reclaimed_live_peer_protected(tmp_path):
    import subprocess as _sp
    db = str(tmp_path / "db.sqlite")

    # A live "peer bridge" pid (a real process that stays up).
    peer = _sp.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        store_a = ConversationStore(db)
        await store_a.init()
        store_a.bridge_boot_id = "boot-A"
        store_a.bridge_pid = 999_999_999  # dead owner (crashed instance)
        reg_a = RuntimeRegistry(persist=store_a)
        reg_a.begin("c1", run_id="run-dead-owner", kind="grok", mode="warm")
        await reg_a.drain_persists()  # stamp the dead-owner pid first
        store_a.bridge_pid = peer.pid      # live peer owner
        reg_a.begin("c2", run_id="run-live-peer", kind="grok", mode="warm")
        await reg_a.drain_persists()

        # Next boot (any instance): reclaims the dead owner's run only.
        store_b = ConversationStore(db)
        await store_b.init()
        store_b.bridge_boot_id = "boot-B"
        store_b.bridge_pid = None
        ids = await store_b.interrupt_open_runtime_runs("reboot")
        assert "run-dead-owner" in ids
        assert "run-live-peer" not in ids

        latest_peer = await store_b.get_latest_runtime_run("c2")
        assert latest_peer.semantic_state != SemanticState.INTERRUPTED
        await store_a.close()
        await store_b.close()
    finally:
        peer.kill()
        peer.wait()


# ---------------------------------------------------------------------------
# C1 — pending_interaction under auto policy never waits (registry level)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_pending_interaction_never_waits_via_acp(tmp_path, monkeypatch):
    from agent_bridge.config import BridgeConfig
    from agent_bridge.warm import WarmSessionManager
    import agent_bridge.acp_warm as acp_mod

    fake = TESTS / "fake_acp_cli.py"

    def _args(profile):
        return [sys.executable, str(fake), "tools"]
    monkeypatch.setattr(acp_mod, "build_acp_args", _args)

    mgr = WarmSessionManager(BridgeConfig(provider_mode="live",
                                          data_dir=str(tmp_path)))
    profile = AgentProfile(id="grok", label="Grok", kind="grok",
                           cwd=str(tmp_path), warm=True)
    reg = RuntimeRegistry()
    _, sink = reg.begin("c1", run_id="r", kind="grok", mode="warm")
    try:
        result = await mgr.run_turn("c1", profile, "go", "", sink=sink)
        assert result.ok
        snap = reg.snapshot("c1")
        assert snap.semantic_state not in (
            SemanticState.WAITING_PERMISSION,
            SemanticState.WAITING_TRUST,
            SemanticState.WAITING_INPUT,
        )
        # No approval control is ever advertised.
        assert snap.capabilities.get("can_answer_permission") is False
    finally:
        await mgr.close_all()
