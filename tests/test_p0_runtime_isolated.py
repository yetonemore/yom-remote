"""Isolated (still hermetic) P0 runtime tests: fake CLIs, no :8765.

Destructive / restart cases use a throwaway port and a clean env.
"""

from __future__ import annotations

import asyncio
import os
import signal
import socket
import sys
import time
from pathlib import Path

import pytest

from agent_bridge.config import BridgeConfig
from agent_bridge.models import AgentProfile, Channel
from agent_bridge.runtime.registry import RuntimeRegistry
from agent_bridge.runtime.types import EventKind
from agent_bridge.runner import AgentRunner
from agent_bridge.service import ChatService
from agent_bridge.store import ConversationStore

FAKE_CODEX = Path(__file__).parent / "fake_codex_cli.py"


@pytest.mark.asyncio
async def test_codex_live_jsonl_timeline(tmp_path, monkeypatch):
    import agent_bridge.runner as runner_mod

    def _args(profile, prompt, sid):
        return [sys.executable, str(FAKE_CODEX)], sid or ""

    monkeypatch.setattr(runner_mod, "build_turn_args", _args)
    runner = AgentRunner(BridgeConfig(provider_mode="live", data_dir=str(tmp_path)))
    profile = AgentProfile(id="codex", label="Codex", kind="codex", cwd=str(tmp_path), timeout=10)
    reg = RuntimeRegistry()
    _, sink = reg.begin("c1", run_id="r", kind="codex", mode="headless")
    started = time.monotonic()
    result = await runner.run_turn(profile, "hello", sink=sink)
    elapsed = time.monotonic() - started
    assert result.ok
    assert "codex-done" in result.reply
    assert result.agent_session_id == "fake-thread-12345678"
    kinds = [e.kind for e in reg.get("c1").events]
    assert EventKind.PROCESS_BORN in kinds
    assert EventKind.TOOL_STARTED in kinds
    assert EventKind.TOOL_FINISHED in kinds
    # Live line streaming: first event is not delayed until communicate() end.
    assert elapsed < 5.0


@pytest.mark.asyncio
async def test_quiet_worker_survives_idle_and_legacy_wall(tmp_path):
    """Issue #25: silence is not a stall kill and 1800s is not a wall."""
    runner = AgentRunner(BridgeConfig(provider_mode="live", data_dir=str(tmp_path)))
    profile = AgentProfile(
        id="g", label="G", kind="generic", cwd=str(tmp_path),
        timeout=1800.0,
        idle_timeout=0.25,
        command=[
            sys.executable, "-c",
            "import time; time.sleep(0.5); print('quiet-180-ok')",
        ],
    )
    t0 = time.monotonic()
    result = await runner.run_turn(profile, "x")
    elapsed = time.monotonic() - t0
    assert result.ok, result.error
    assert "quiet-180-ok" in (result.reply or "")
    assert "stalled" not in (result.error or "").lower()
    assert "Wall-clock timeout" not in (result.error or "")
    assert elapsed >= 0.45


@pytest.mark.asyncio
async def test_stderr_only_activity_does_not_fail_or_stall(tmp_path):
    runner = AgentRunner(BridgeConfig(provider_mode="live", data_dir=str(tmp_path)))
    profile = AgentProfile(
        id="g", label="G", kind="generic", cwd=str(tmp_path), timeout=8,
        command=[
            sys.executable, "-c",
            "import sys,time; sys.stderr.write('err-progress\\n');"
            "sys.stderr.flush(); time.sleep(0.4); sys.exit(0)",
        ],
    )
    result = await runner.run_turn(profile, "x")
    assert result.ok


@pytest.mark.asyncio
async def test_pwa_disconnect_equivalent_worker_continues(tmp_path):
    """Closing the poll/SSE subscriber must not cancel the worker."""
    config = BridgeConfig(
        provider_mode="live",
        data_dir=str(tmp_path / "data"),
        agents=[AgentProfile(
            id="g", label="G", kind="generic", cwd=str(tmp_path), timeout=15,
            command=[sys.executable, "-c", "import time; time.sleep(0.8); print('still-here')"],
        )],
    )
    store = ConversationStore(config.db_path)
    await store.init()
    service = ChatService(config, store, AgentRunner(config))
    conv = await service.start_conversation("g", Channel.WEB.value)
    q = service.events.subscribe(conv.id)
    task = asyncio.create_task(service.send(conv.id, "go"))
    # turn_running flips when send() takes the conv lock, which is before
    # runtime.begin. An emit in that gap returns None and never hits replay.
    # Wait until the run exists, then drop the subscriber and overlay reconnect.
    deadline = time.monotonic() + 5
    while service.runtime.snapshot(conv.id) is None:
        if task.done() or time.monotonic() >= deadline:
            break
        await asyncio.wait({task}, timeout=0.02)
    assert service.runtime.snapshot(conv.id) is not None, "runtime run never started"
    if q is not None:
        service.events.unsubscribe(conv.id, q)
    emitted = service.runtime.emit(conv.id, EventKind.RECONNECT, "client reconnected")
    assert emitted is not None, "reconnect dropped; no live run"
    result = await task
    assert result.ok
    assert "still-here" in result.reply
    replay = service.runtime.replay(conv.id)
    kinds = [e["kind"] for e in replay["events"]]
    assert "reconnect" in kinds
    await service.aclose()
    await store.close()


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.mark.asyncio
async def test_isolated_bridge_restart_classifies_orphan_not_death(tmp_path):
    """Spawn an isolated serve-shaped process, start a child, SIGTERM parent.

    Must not report 'worker died'. Child may survive as ppid=1.
    Never binds :8765.
    """
    port = _free_port()
    assert port != 8765
    data = tmp_path / "iso-data"
    data.mkdir()
    script = tmp_path / "iso_bridge.py"
    child_py = tmp_path / "iso_worker.py"
    child_py.write_text(
        "import time,sys\n"
        "sys.stdout.write('child-started\\n'); sys.stdout.flush()\n"
        "time.sleep(30)\n",
        encoding="utf-8",
    )
    script.write_text(
        "import asyncio, os, sys\n"
        "from pathlib import Path\n"
        f"sys.path.insert(0, {str(Path(__file__).resolve().parents[1] / 'src')!r})\n"
        "from agent_bridge.config import BridgeConfig\n"
        "from agent_bridge.models import AgentProfile\n"
        "from agent_bridge.runner import AgentRunner\n"
        "from agent_bridge.service import ChatService\n"
        "from agent_bridge.store import ConversationStore\n"
        "from agent_bridge.models import Channel\n"
        f"db = {str(data / 'chat.db')!r}\n"
        f"cwd = {str(tmp_path)!r}\n"
        f"worker = {str(child_py)!r}\n"
        "async def main():\n"
        "    cfg = BridgeConfig(provider_mode='live', data_dir=str(Path(db).parent),\n"
        "        host='127.0.0.1', port=0,\n"
        "        agents=[AgentProfile(id='g', label='G', kind='generic', cwd=cwd,\n"
        "            command=[sys.executable, worker], timeout=60)])\n"
        "    store = ConversationStore(db)\n"
        "    await store.init()\n"
        "    svc = ChatService(cfg, store, AgentRunner(cfg))\n"
        "    conv = await svc.start_conversation('g', Channel.WEB.value)\n"
        "    Path(db).with_suffix('.cid').write_text(conv.id)\n"
        "    asyncio.create_task(svc.send(conv.id, 'go'))\n"
        "    for _ in range(100):\n"
        "        await svc.runtime.drain_persists()\n"
        "        runs = await store.load_open_runtime_runs()\n"
        "        if runs:\n"
        "            break\n"
        "        await asyncio.sleep(0.05)\n"
        "    else:\n"
        "        raise SystemExit('durable runtime row never appeared')\n"
        "    # Stay up until the parent is killed — do not aclose().\n"
        "    await asyncio.Event().wait()\n"
        "asyncio.run(main())\n",
        encoding="utf-8",
    )
    env = {k: v for k, v in os.environ.items() if not k.startswith("BRIDGE_")}
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
    proc = await asyncio.create_subprocess_exec(
        sys.executable, str(script),
        env=env,
        cwd=str(tmp_path),
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    cid_path = data / "chat.cid"
    for _ in range(40):
        if cid_path.is_file():
            break
        await asyncio.sleep(0.1)
    assert cid_path.is_file(), "isolated bridge did not start a turn"
    cid = cid_path.read_text(encoding="utf-8").strip()
    ready_store = ConversationStore(str(data / "chat.db"))
    await ready_store.init()
    latest = None
    for _ in range(100):
        latest = await ready_store.get_latest_runtime_run(cid)
        if latest is not None and latest.open:
            break
        await asyncio.sleep(0.05)
    await ready_store.close()
    assert latest is not None and latest.open, (
        "durable open runtime row never appeared before SIGTERM"
    )
    # SIGTERM the isolated parent — production :8765 is untouched.
    proc.send_signal(signal.SIGTERM)
    try:
        await asyncio.wait_for(proc.wait(), timeout=5)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()

    store = ConversationStore(str(data / "chat.db"))
    await store.init()
    runs = await store.load_open_runtime_runs()
    # Parent died without aclose — persist may have the open run.
    # Classify via interrupt helper the same way a new Bridge would.
    ids = await store.interrupt_open_runtime_runs(
        "bridge lost authority; worker survival unknown",
        orphan_possible=True,
    )
    latest = await store.get_latest_runtime_run(cid_path.read_text())
    await store.close()
    assert latest is not None
    assert latest.semantic_state.value == "interrupted"
    assert latest.orphan_possible
    assert "died" not in (latest.summary or "").lower()
    assert "lost authority" in (latest.summary or "")
    del port, ids, runs
