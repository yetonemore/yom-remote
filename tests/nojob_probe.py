"""Real-process Windows no-Job cancellation regression probe."""
from __future__ import annotations

import asyncio
import ctypes
import ctypes.wintypes as wt
import json
import os
import subprocess
import sys
import time
import tempfile
from types import SimpleNamespace

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = sys.argv[1]
WORK = tempfile.TemporaryDirectory()

sys.path.insert(0, os.path.join(REPO, "src"))

import agent_bridge.execution_host as eh  # noqa: E402
from agent_bridge.execution_host import (  # noqa: E402
    ProcessHost, win_pid_alive, _windows_kill_pid,
)

PY = sys.executable
KIDS = os.path.join(HERE, "nojob_kids.py")
OUT: list[dict] = []


def handle_count() -> int:
    k32 = ctypes.windll.kernel32
    k32.GetCurrentProcess.restype = wt.HANDLE
    k32.GetProcessHandleCount.argtypes = [wt.HANDLE, ctypes.POINTER(wt.DWORD)]
    k32.GetProcessHandleCount.restype = wt.BOOL
    n = wt.DWORD()
    ok = k32.GetProcessHandleCount(k32.GetCurrentProcess(), ctypes.byref(n))
    return int(n.value) if ok else -1


def tasklist(pid: int) -> str:
    try:
        r = subprocess.run(
            ["tasklist", "/FI", "PID eq %d" % pid, "/FO", "CSV", "/NH"],
            capture_output=True, text=True, timeout=10,
        )
        return (r.stdout or "").strip().splitlines()[0][:120]
    except Exception as exc:  # pragma: no cover - evidence only
        return "tasklist failed: %s" % exc


async def spawn(argv):
    return await ProcessHost().spawn(
        argv, cwd=WORK.name,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )


async def drain(handle):
    stdout = getattr(handle.proc, "stdout", None)
    if stdout is not None:
        try:
            await asyncio.wait_for(stdout.read(), timeout=0.5)
        except Exception:
            pass
    try:
        await asyncio.wait_for(handle.proc.wait(), timeout=1.0)
    except Exception:
        pass
    tr = getattr(handle.proc, "_transport", None)
    if tr is not None:
        try:
            tr.close()
        except Exception:
            pass


async def wait_dead(pid, budget=8.0):
    end = time.monotonic() + budget
    while time.monotonic() < end and win_pid_alive(pid):
        await asyncio.sleep(0.01)
    return not win_pid_alive(pid)


def cleanup(pid):
    if not pid:
        return True
    if win_pid_alive(pid):
        _windows_kill_pid(pid)
        end = time.monotonic() + 5
        while time.monotonic() < end and win_pid_alive(pid):
            time.sleep(0.05)
    return not win_pid_alive(pid)


async def handle_level(i):
    handle = await spawn([PY, os.path.join(HERE, "nojob_immediate.py"), KIDS])
    assert handle._job is None, "no-Job fallback was not forced"
    raw = await asyncio.wait_for(handle.proc.stdout.readline(), timeout=8)
    child = int(raw.decode().strip().split("=", 1)[1])
    await wait_dead(handle.pid)
    handle.reap_on_completion()
    orphan = win_pid_alive(child)
    rec = dict(
        scenario="handle", i=i, parent=handle.pid, child=child,
        sampled=handle._sampled_while_alive, known=sorted(handle._known_descendants),
        degraded=handle.tree_stop_degraded, orphan_alive=orphan,
        evidence=tasklist(child) if orphan else "",
    )
    rec["violation"] = bool(orphan and not handle.tree_stop_degraded)
    await drain(handle)
    rec["cleanup_ok"] = cleanup(child)
    OUT.append(rec)


async def public_level(i):
    from agent_bridge.config import BridgeConfig
    from agent_bridge.models import AgentProfile, Channel
    from agent_bridge.runner import AgentRunner
    from agent_bridge.service import ChatService
    from agent_bridge.store import ConversationStore

    handle = await spawn([PY, os.path.join(HERE, "nojob_immediate.py"), KIDS])
    assert handle._job is None
    raw = await asyncio.wait_for(handle.proc.stdout.readline(), timeout=8)
    child = int(raw.decode().strip().split("=", 1)[1])
    await wait_dead(handle.pid)
    proc = SimpleNamespace(pid=handle.pid, returncode=None, _bridge_handle=handle)

    config = BridgeConfig(
        provider_mode="live",
        data_dir=os.path.join(WORK.name, "svc_%d" % i, "data"),
        agents=[AgentProfile(
            id="g", label="G", kind="generic", cwd=WORK.name,
            command=[PY, "-c", "print(1)"], timeout=20.0,
        )],
    )
    store = ConversationStore(config.db_path)
    await store.init()
    service = ChatService(config, store, AgentRunner(config))
    conv = await service.start_conversation("g", Channel.WEB.value)
    service.runtime.begin(
        conv.id, run_id="run-nojob-probe", kind="generic", mode="headless",
    )
    service._headless_procs[conv.id] = proc
    outcome = await service.stop_turn(conv.id)
    blob = outcome.as_dict()
    snap = service.runtime.snapshot(conv.id)
    orphan = win_pid_alive(child)
    rec = dict(
        scenario="public", i=i, parent=handle.pid, child=child,
        sampled=handle._sampled_while_alive,
        degraded=handle.tree_stop_degraded, orphan_alive=orphan,
        cancelled=outcome.cancelled,
        api_degraded=bool(blob.get("degraded")),
        api_reason=(blob.get("reason") or "")[:50],
        orphan_possible=bool(getattr(snap, "orphan_possible", False)),
        summary=(getattr(snap, "summary", "") or "")[:50],
        evidence=tasklist(child) if orphan else "",
    )
    rec["violation"] = bool(
        orphan and not (rec["api_degraded"] and rec["orphan_possible"])
    )
    await service.aclose()
    await store.close()
    await drain(handle)
    rec["cleanup_ok"] = cleanup(child)
    OUT.append(rec)


async def main():
    eh._WinJob.assign = lambda self, pid: False
    h0 = handle_count()
    for i in range(14):
        await handle_level(i)
    for i in range(8):
        await public_level(i)
    h1 = handle_count()
    viol = [r for r in OUT if r["violation"]]
    print(json.dumps({
        "handles_before": h0, "handles_after": h1,
        "runs": len(OUT), "violations": len(viol),
        "cleanup_all_ok": all(r["cleanup_ok"] for r in OUT),
    }))
    for r in OUT:
        print(json.dumps(r))


try:
    asyncio.run(main())
finally:
    WORK.cleanup()
