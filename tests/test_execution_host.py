"""ExecutionHost seam — native exe resolution, stdin prompt, tree Stop.

Hermetic: fake shims, fake CLI, local Python sleepers. No real vendor CLIs,
no network, no :8765.
"""
from __future__ import annotations

import asyncio
import contextlib
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_bridge.config import BridgeConfig
from agent_bridge.execution_host import (
    ExecutionHostError,
    LossyShimError,
    ProcessHandle,
    ProcessHost,
    clear_resolve_cache,
    is_lossy_shim,
    prompt_channel_for,
    resolve_native_executable,
)
from agent_bridge.models import AgentProfile
from agent_bridge.procs import CHILD_CONSTRAINT
from agent_bridge.runner import AgentRunner, _wait_direct_child_exit, build_turn_args


FAKE_CAPTURE = Path(__file__).resolve().parent / "fake_capture_cli.py"
BANNER_AND_ASSIGNMENT = (
    CHILD_CONSTRAINT + "Line two of the assignment.\nReply TOKEN_P0_STDIN"
)


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        k32 = ctypes.windll.kernel32
        handle = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return False
        code = wintypes.DWORD()
        ok = k32.GetExitCodeProcess(handle, ctypes.byref(code))
        k32.CloseHandle(handle)
        return bool(ok) and code.value == STILL_ACTIVE
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def _write_shim(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    return path


def _profile(**kw) -> AgentProfile:
    base = dict(id="codex", label="Codex", kind="codex", cwd=str(Path.cwd()))
    base.update(kw)
    return AgentProfile(**base)


# -- resolution -----------------------------------------------------------


def test_lossy_shim_suffixes():
    assert is_lossy_shim(Path("codex.CMD"))
    assert is_lossy_shim(Path("claude.bat"))
    assert is_lossy_shim(Path("tool.PS1"))
    assert not is_lossy_shim(Path("codex.exe"))
    assert not is_lossy_shim(Path("grok"))


def test_resolve_uses_native_exe_when_which_is_already_native(tmp_path):
    native = tmp_path / "grok.exe"
    native.write_bytes(b"MZ")
    got = resolve_native_executable("grok", which=lambda _n: str(native))
    assert Path(got) == native.resolve()
    assert not is_lossy_shim(Path(got))


def test_resolve_prefers_vendor_exe_over_cmd_shim(tmp_path):
    shim_dir = tmp_path / "npm"
    shim = _write_shim(
        shim_dir / "codex.CMD",
        '@ECHO off\n"%dp0%\\node.exe" "%dp0%\\node_modules\\@acme\\codex\\bin\\codex.js" %*\n',
    )
    native = (
        shim_dir / "node_modules" / "@acme" / "codex"
        / "vendor" / "x86_64-pc-windows-msvc" / "bin" / "codex.exe"
    )
    native.parent.mkdir(parents=True)
    native.write_bytes(b"MZ")
    (shim_dir / "node.exe").write_bytes(b"MZ")

    got = resolve_native_executable("codex", which=lambda _n: str(shim))
    assert Path(got) == native.resolve()
    assert got.lower().endswith("codex.exe")


def test_resolve_follows_quoted_exe_inside_cmd_shim(tmp_path):
    shim_dir = tmp_path / "npm"
    native = shim_dir / "node_modules" / "@acme" / "claude" / "bin" / "claude.exe"
    native.parent.mkdir(parents=True)
    native.write_bytes(b"MZ")
    shim = _write_shim(
        shim_dir / "claude.cmd",
        '@ECHO off\n"%dp0%\\node_modules\\@acme\\claude\\bin\\claude.exe" %*\n',
    )
    got = resolve_native_executable("claude", which=lambda _n: str(shim))
    assert Path(got) == native.resolve()


def test_resolve_qoder_prefers_native_vendor_binary_over_path_wrapper(
    tmp_path, monkeypatch,
):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    clear_resolve_cache()
    vendor_dir = tmp_path / ".qoder" / "bin" / "qodercli"
    native = vendor_dir / ("qodercli.exe" if os.name == "nt" else "qodercli-1.1.17")
    native.parent.mkdir(parents=True)
    native.write_bytes(b"MZ" if os.name == "nt" else b"#!/bin/sh\n")
    if os.name != "nt":
        native.chmod(0o755)
    wrapper = _write_shim(
        tmp_path / ("qodercli.cmd" if os.name == "nt" else "qodercli"),
        "wrapper that buffers persistent stdout\n",
    )

    got = resolve_native_executable("qodercli", which=lambda _n: str(wrapper))

    assert Path(got) == native.resolve()


def test_resolve_refuses_interpreter_backed_shim_without_matching_native(
    tmp_path, monkeypatch,
):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    interpreter = tmp_path / "python.exe"
    interpreter.write_bytes(b"MZ")
    shim = _write_shim(
        tmp_path / "qodercli.cmd",
        f'@echo off\n"{interpreter}" "%~dp0qodercli-agency.py" %*\n',
    )

    with pytest.raises(LossyShimError, match="no native executable"):
        resolve_native_executable("qodercli", which=lambda _n: str(shim))


def test_resolve_refuses_cmd_bat_ps1_when_no_native(tmp_path):
    for name in ("tool.CMD", "tool.BAT", "tool.PS1"):
        shim = _write_shim(tmp_path / name, "@echo hi %*\n")
        with pytest.raises(LossyShimError) as ei:
            resolve_native_executable("tool", which=lambda _n, p=shim: str(p))
        msg = str(ei.value).lower()
        assert "lossy" in msg or "shim" in msg
        assert name.split(".")[-1].lower() in msg or "cmd" in msg or "bat" in msg or "ps1" in msg


def test_resolve_missing_command_is_truthful():
    with pytest.raises(ExecutionHostError, match="not found"):
        resolve_native_executable("definitely-not-on-path-zzzz", which=lambda _n: None)


# -- Codex prompt channel -------------------------------------------------


def test_codex_prompt_channel_is_stdin_not_argv():
    assert prompt_channel_for("codex") == "stdin"
    assert prompt_channel_for("claude") == "argv"
    assert prompt_channel_for("grok") == "argv"

    p = _profile(permission_mode="dontAsk", model="o3")
    args, sid = build_turn_args(p, BANNER_AND_ASSIGNMENT, "")
    assert args[0:2] == ["codex", "exec"]
    assert "--json" in args
    assert args[-1] == "-"
    assert BANNER_AND_ASSIGNMENT not in args
    assert "Line two of the assignment" not in " ".join(args)
    assert sid == ""

    args2, sid2 = build_turn_args(p, BANNER_AND_ASSIGNMENT, "thread-abc")
    assert args2[:4] == ["codex", "exec", "resume", "thread-abc"]
    assert args2[-1] == "-"
    assert BANNER_AND_ASSIGNMENT not in args2
    assert sid2 == "thread-abc"


@pytest.mark.asyncio
async def test_codex_run_turn_delivers_constraint_and_assignment_on_stdin(
    tmp_path, monkeypatch,
):
    capture = tmp_path / "cap.txt"
    monkeypatch.setenv("BRIDGE_CAPTURE_OUT", str(capture))
    fake_argv = [sys.executable, str(FAKE_CAPTURE), "exec", "--json", "-"]
    monkeypatch.setattr(
        "agent_bridge.runner.build_turn_args",
        lambda *a, **k: (fake_argv, ""),
    )
    cfg = BridgeConfig(provider_mode="live", data_dir=str(tmp_path / "d"))
    runner = AgentRunner(cfg)
    result = await runner.run_turn(_profile(cwd=str(tmp_path)), BANNER_AND_ASSIGNMENT, "")
    assert result.ok, result.error
    assert "CAPTURE_OK" in result.reply
    text = capture.read_text(encoding="utf-8")
    assert "STDIN=" in text
    stdin = text.split("STDIN=", 1)[1]
    assert "[System — Agent-Bridge child]" in stdin
    assert "Line two of the assignment" in stdin
    assert "TOKEN_P0_STDIN" in stdin
    assert "ARGV=" in text
    argv_line = text.splitlines()[0]
    assert "TOKEN_P0_STDIN" not in argv_line
    assert "Line two of the assignment" not in argv_line


# -- tree ownership / Stop ------------------------------------------------


def _tree_script() -> str:
    return (
        "import subprocess, sys, time\n"
        "time.sleep(0.6)\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(90)'])\n"
        "print(f'CHILD={child.pid}', flush=True)\n"
        "time.sleep(90)\n"
    )


async def _spawn_sleeper_tree(tmp_path) -> tuple:
    script = tmp_path / "tree.py"
    script.write_text(_tree_script(), encoding="utf-8")
    host = ProcessHost()
    handle = await host.spawn(
        [sys.executable, str(script)],
        cwd=str(tmp_path),
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    assert handle.proc.stdout is not None
    raw = await asyncio.wait_for(handle.proc.stdout.readline(), timeout=5)
    line = raw.decode("utf-8", errors="replace").strip()
    assert line.startswith("CHILD="), line
    child_pid = int(line.split("=", 1)[1])
    return host, handle, child_pid


async def _drain_and_wait(handle, timeout: float = 8) -> None:
    """Windows asyncio wait() stays blocked until stdout is drained/closed."""
    if handle.proc.stdout is not None:
        with contextlib.suppress(Exception):
            await asyncio.wait_for(handle.proc.stdout.read(), timeout=1)
    await asyncio.wait_for(handle.proc.wait(), timeout=timeout)


@pytest.mark.asyncio
async def test_stop_terminates_direct_child_and_grandchild(tmp_path):
    _host, handle, child_pid = await _spawn_sleeper_tree(tmp_path)
    assert _pid_alive(handle.pid)
    assert _pid_alive(child_pid)
    handle.terminate_tree()
    try:
        await _drain_and_wait(handle, timeout=8)
    except asyncio.TimeoutError as exc:
        pytest.fail(f"direct child did not exit after terminate_tree: {exc}")
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline and (
        _pid_alive(handle.pid) or _pid_alive(child_pid)
    ):
        await asyncio.sleep(0.1)
    assert not _pid_alive(handle.pid), f"parent {handle.pid} still alive"
    assert not _pid_alive(child_pid), f"grandchild {child_pid} still alive"


@pytest.mark.asyncio
async def test_stale_handle_stop_does_not_kill_newer_run(tmp_path):
    _h1, old, old_child = await _spawn_sleeper_tree(tmp_path)
    _h2, new, new_child = await _spawn_sleeper_tree(tmp_path)
    old.terminate_tree()
    await _drain_and_wait(old, timeout=8)
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and _pid_alive(old_child):
        await asyncio.sleep(0.05)
    assert not _pid_alive(old.pid)
    assert _pid_alive(new.pid)
    assert _pid_alive(new_child)
    new.terminate_tree()
    await _drain_and_wait(new, timeout=8)


@pytest.mark.asyncio
async def test_normal_completion_reaps_leftover_tree(tmp_path):
    script = tmp_path / "orphan.py"
    # Parent starts a grandchild then exits 0 immediately — classic leak.
    script.write_text(
        "import subprocess, sys, time\n"
        "time.sleep(0.6)\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(90)'])\n"
        "print(f'CHILD={child.pid}', flush=True)\n"
        "import os\n"
        "os._exit(0)\n",
        encoding="utf-8",
    )
    handle = await ProcessHost().spawn(
        [sys.executable, str(script)],
        cwd=str(tmp_path),
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    raw = await asyncio.wait_for(handle.proc.stdout.readline(), timeout=5)
    child_pid = int(raw.decode().strip().split("=", 1)[1])
    await _drain_and_wait(handle, timeout=8)
    handle.reap_on_completion()
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline and _pid_alive(child_pid):
        await asyncio.sleep(0.1)
    assert not _pid_alive(child_pid), "grandchild leaked after parent exit"


@pytest.mark.asyncio
async def test_closing_ownership_without_terminate_does_not_kill(tmp_path):
    """No JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE: dropping the handle is not Stop."""
    script = tmp_path / "stay.py"
    script.write_text("import time; time.sleep(90)\n", encoding="utf-8")
    handle = await ProcessHost().spawn(
        [sys.executable, str(script)],
        cwd=str(tmp_path),
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    pid = handle.pid
    handle.close_ownership(reap=False)
    await asyncio.sleep(0.4)
    assert _pid_alive(pid), "control-plane handle close must not kill the worker"
    handle.terminate_tree()
    await _drain_and_wait(handle, timeout=8)


@pytest.mark.asyncio
async def test_job_object_assign_failure_falls_back_to_tree_kill(tmp_path, monkeypatch):
    """Assignment/nesting failure must not abort spawn; Stop still kills the tree."""
    script = tmp_path / "stay.py"
    script.write_text(_tree_script(), encoding="utf-8")

    import agent_bridge.execution_host as eh

    if eh.IS_WINDOWS:
        monkeypatch.setattr(eh._WinJob, "assign", lambda self, pid: False)

    handle = await ProcessHost().spawn(
        [sys.executable, str(script)],
        cwd=str(tmp_path),
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    assert handle.alive()
    assert handle._job is None
    raw = await asyncio.wait_for(handle.proc.stdout.readline(), timeout=5)
    child_pid = int(raw.decode().strip().split("=", 1)[1])
    pid = handle.pid
    assert _pid_alive(pid)
    assert _pid_alive(child_pid)
    handle.terminate_tree()
    if eh.IS_WINDOWS:
        assert handle.tree_stop_degraded is False
    await _drain_and_wait(handle, timeout=8)
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline and (
        _pid_alive(pid) or _pid_alive(child_pid)
    ):
        await asyncio.sleep(0.05)
    assert not _pid_alive(pid), "tree-kill fallback must still Stop the worker"
    assert not _pid_alive(child_pid), "tree-kill fallback must Stop the grandchild"


def test_fake_capture_cli_decodes_stdin_as_utf8_independent_of_locale(tmp_path):
    """CLD F1: the fixture must not depend on PYTHONUTF8 / console code page."""
    capture = tmp_path / "cap.txt"
    payload = "[System — Agent-Bridge child] Привет\nTOKEN_UTF8_OK\n"
    env = os.environ.copy()
    env["BRIDGE_CAPTURE_OUT"] = str(capture)
    env["PYTHONUTF8"] = "0"
    env["PYTHONIOENCODING"] = "cp1251"
    env.pop("PYTHONLEGACYWINDOWSSTDIO", None)
    completed = subprocess.run(
        [sys.executable, "-I", str(FAKE_CAPTURE)],
        input=payload.encode("utf-8"),
        env=env,
        capture_output=True,
        timeout=15,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr.decode("utf-8", "replace")
    text = capture.read_text(encoding="utf-8")
    assert "[System — Agent-Bridge child]" in text
    assert "Привет" in text
    assert "TOKEN_UTF8_OK" in text


def test_resolve_native_is_cached_across_status_calls(tmp_path, monkeypatch):
    """CDX F4: available()/status must not re-walk node_modules every call."""
    shim_dir = tmp_path / "npm"
    native = (
        shim_dir / "node_modules" / "@acme" / "p0cacheprobe"
        / "vendor" / "x86_64-pc-windows-msvc" / "bin" / "p0cacheprobe.exe"
    )
    native.parent.mkdir(parents=True)
    native.write_bytes(b"MZ")
    shim = _write_shim(
        shim_dir / "p0cacheprobe.CMD",
        '@ECHO off\n"%dp0%\\node.exe" "%dp0%\\node_modules\\@acme\\p0cacheprobe\\bin\\x.js" %*\n',
    )
    if os.name != "nt":
        shim.chmod(0o755)
    (shim_dir / "node.exe").write_bytes(b"MZ")
    monkeypatch.setenv("PATH", str(shim_dir) + os.pathsep + os.environ.get("PATH", ""))
    if os.name == "nt":
        monkeypatch.setenv("PATHEXT", ".COM;.EXE;.BAT;.CMD;.VBS;.JS;.MSC")
        lookup = "p0cacheprobe"
    else:
        # POSIX which does not apply PATHEXT; look up the shim by exact name.
        lookup = "p0cacheprobe.CMD"
    walks = {"n": 0}
    real_walk = os.walk

    def counting_walk(*a, **k):
        walks["n"] += 1
        yield from real_walk(*a, **k)

    monkeypatch.setattr(os, "walk", counting_walk)
    clear_resolve_cache()
    first = resolve_native_executable(lookup)
    n_first = walks["n"]
    assert n_first >= 1
    second = resolve_native_executable(lookup)
    assert Path(second) == Path(first)
    assert walks["n"] == n_first, "second resolve must not walk node_modules again"


def test_resolve_cache_evicts_deleted_resolved_target(tmp_path, monkeypatch):
    """If a cached resolved path is gone, look up the command again.

    Mirrors Claude Code auto-updates: the stable launcher on PATH stays,
    but the versioned ELF Path.resolve() cached is removed.
    """
    clear_resolve_cache()
    stable_dir = tmp_path / "bin"
    versions = tmp_path / "versions"
    stable_dir.mkdir()
    versions.mkdir()
    old = versions / "2.1.332"
    new = versions / "2.1.337"
    old.write_bytes(b"#!/bin/sh\n")
    old.chmod(0o755)
    new.write_bytes(b"#!/bin/sh\n")
    new.chmod(0o755)
    launcher = stable_dir / ("claude.exe" if os.name == "nt" else "claude")
    try:
        launcher.symlink_to(old)
    except OSError:
        pytest.skip("symlinks required to reproduce versioned-target cache pin")
    monkeypatch.setenv("PATH", str(stable_dir))

    first = resolve_native_executable("claude")
    assert Path(first) == old.resolve()

    old.unlink()
    launcher.unlink()
    launcher.symlink_to(new)

    second = resolve_native_executable("claude")
    assert Path(second) == new.resolve()


def _handle_count() -> int:
    import ctypes
    from ctypes import wintypes

    k32 = ctypes.windll.kernel32
    k32.GetProcessHandleCount.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    k32.GetProcessHandleCount.restype = wintypes.BOOL
    count = wintypes.DWORD()
    ok = k32.GetProcessHandleCount(k32.GetCurrentProcess(), ctypes.byref(count))
    assert ok, "GetProcessHandleCount failed"
    return int(count.value)


@pytest.mark.skipif(os.name != "nt", reason="Job Object handle accounting is Windows-only")
@pytest.mark.asyncio
async def test_terminate_tree_does_not_leak_job_handles(tmp_path):
    """CDX F2 / CLD F2: Stop/timeout teardown must close the Job Object handle."""
    script = tmp_path / "stay.py"
    script.write_text("import time; time.sleep(90)\n", encoding="utf-8")
    before = _handle_count()
    for _ in range(12):
        handle = await ProcessHost().spawn(
            [sys.executable, str(script)],
            cwd=str(tmp_path),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        handle.terminate_tree()
        await _drain_and_wait(handle, timeout=8)
    after = _handle_count()
    assert after - before < 6, (
        f"Job Object handles leaked across terminate_tree churn: "
        f"{before} -> {after} (delta {after - before})"
    )


@pytest.mark.parametrize("name", ["npm", "npx"])
@pytest.mark.asyncio
async def test_spawn_resolve_false_runs_bare_npm_style_wrapper(
    tmp_path, monkeypatch, name,
):
    """CDX F3: bare npm/npx PATH shims must run as fixed-argv wrappers."""
    shim_dir = tmp_path / "bin"
    shim_dir.mkdir()
    if os.name == "nt":
        shim = shim_dir / f"{name}.cmd"
        shim.write_text(f"@echo {name.upper()}_OK\n", encoding="utf-8")
        monkeypatch.setenv("PATHEXT", ".COM;.EXE;.BAT;.CMD;.VBS;.JS;.MSC")
    else:
        shim = shim_dir / name
        shim.write_text(f"#!/bin/sh\necho {name.upper()}_OK\n", encoding="utf-8")
        shim.chmod(0o755)
    monkeypatch.setenv("PATH", str(shim_dir) + os.pathsep + os.environ.get("PATH", ""))
    handle = await ProcessHost().spawn(
        [name],
        cwd=str(tmp_path),
        resolve=False,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    try:
        stdout, _ = await asyncio.wait_for(handle.proc.communicate(), timeout=8)
    finally:
        handle.close_ownership(reap=False)
    text = stdout.decode("utf-8", errors="replace")
    assert handle.proc.returncode == 0, text
    assert f"{name.upper()}_OK" in text


@pytest.mark.skipif(os.name != "nt", reason="taskkill fallback is Windows-only")
@pytest.mark.asyncio
async def test_taskkill_failure_marks_tree_stop_degraded(tmp_path, monkeypatch):
    """CDX F6 / QDR F-Q3: degrade only when an owned process still lives."""
    script = tmp_path / "stay.py"
    script.write_text(_tree_script(), encoding="utf-8")
    import agent_bridge.execution_host as eh

    monkeypatch.setattr(eh._WinJob, "assign", lambda self, pid: False)

    class _Failed:
        returncode = 1

    monkeypatch.setattr(eh.subprocess, "run", lambda *a, **k: _Failed())
    real_kill = eh._windows_kill_pid
    monkeypatch.setattr(eh, "_windows_kill_pid", lambda _pid: False)
    handle = await ProcessHost().spawn(
        [sys.executable, str(script)],
        cwd=str(tmp_path),
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    assert handle._job is None
    raw = await asyncio.wait_for(handle.proc.stdout.readline(), timeout=5)
    child_pid = int(raw.decode().strip().split("=", 1)[1])
    handle.terminate_tree()
    assert handle.tree_stop_degraded
    real_kill(handle.pid)
    real_kill(child_pid)
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline and (
        _pid_alive(handle.pid) or _pid_alive(child_pid)
    ):
        await asyncio.sleep(0.05)
    assert not _pid_alive(handle.pid)
    assert not _pid_alive(child_pid)


@pytest.mark.skipif(os.name != "nt", reason="no-Job PPID-reparent is Windows-only")
@pytest.mark.asyncio
async def test_no_job_reap_after_parent_exit_kills_grandchild(tmp_path, monkeypatch):
    """QDR F-Q2: descendants tracked while parent lived must be reaped after exit."""
    import agent_bridge.execution_host as eh

    monkeypatch.setattr(eh._WinJob, "assign", lambda self, pid: False)
    script = tmp_path / "hold.py"
    script.write_text(
        "import os, subprocess, sys, time\n"
        "time.sleep(0.25)\n"
        "child = subprocess.Popen("
        "[sys.executable, '-c', 'import time; time.sleep(90)'])\n"
        "print(f'CHILD={child.pid}', flush=True)\n"
        "time.sleep(0.25)\n"
        "os._exit(0)\n",
        encoding="utf-8",
    )
    handle = await ProcessHost().spawn(
        [sys.executable, str(script)],
        cwd=str(tmp_path),
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    assert handle._job is None
    raw = await asyncio.wait_for(handle.proc.stdout.readline(), timeout=5)
    child_pid = int(raw.decode().strip().split("=", 1)[1])
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and handle.alive():
        handle.track_descendants()
        await asyncio.sleep(0.02)
    assert not handle.alive()
    assert _pid_alive(child_pid)
    handle.reap_on_completion()
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline and _pid_alive(child_pid):
        await asyncio.sleep(0.05)
    assert not _pid_alive(child_pid), "grandchild leaked after parent-exit reap"
    assert handle.tree_stop_degraded is True


@pytest.mark.skipif(os.name != "nt", reason="no-Job taskkill noise is Windows-only")
@pytest.mark.asyncio
async def test_no_job_dead_parent_without_taskkill_is_degraded(tmp_path, monkeypatch):
    """Dead parent + failed taskkill /T is unproven even with no leftover."""
    import agent_bridge.execution_host as eh

    monkeypatch.setattr(eh._WinJob, "assign", lambda self, pid: False)
    script = tmp_path / "ok.py"
    script.write_text("print('ok', flush=True)\n", encoding="utf-8")
    handle = await ProcessHost().spawn(
        [sys.executable, str(script)],
        cwd=str(tmp_path),
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    await _drain_and_wait(handle, timeout=8)
    handle.reap_on_completion()
    assert handle.tree_stop_degraded is True


@pytest.mark.asyncio
async def test_dead_parent_failed_taskkill_degrades_even_if_sampled(monkeypatch):
    """CLD f00ad95: a prior live sample is not proof no later child existed."""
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
    handle._sampled_while_alive = True
    handle._no_job_windows_tree(kill_parent=True)
    assert handle.tree_stop_degraded is True
    assert 2 in live


@pytest.mark.asyncio
async def test_dead_parent_reap_does_not_invoke_taskkill(monkeypatch):
    """Incident #3: skip taskkill /T on a PID that already exited."""
    import agent_bridge.execution_host as eh

    called: list[int] = []
    monkeypatch.setattr(eh, "IS_WINDOWS", True)
    monkeypatch.setattr(eh, "win_pid_alive", lambda _pid: False)
    monkeypatch.setattr(eh, "_windows_descendant_pids", lambda _pid: [])
    monkeypatch.setattr(
        eh, "_wait_taskkill", lambda pid: called.append(pid) or False
    )
    monkeypatch.setattr(eh, "_windows_kill_pid", lambda _pid: False)

    handle = ProcessHandle(
        proc=SimpleNamespace(pid=31056, returncode=0),
        pid=31056,
        _job=None,
    )
    handle.reap_on_completion()
    assert called == []
    assert handle.tree_stop_degraded is True


def test_job_terminate_skips_when_host_pid_listed():
    """Incident #3: never TerminateJobObject if the Bridge host is in the job."""
    import agent_bridge.execution_host as eh

    terminated: list[int] = []
    job = eh._WinJob.__new__(eh._WinJob)
    job._handle = 99
    job._k32 = SimpleNamespace(
        TerminateJobObject=lambda handle, _code: terminated.append(handle) or True
    )
    job.contains_pid = lambda _pid: True
    job.terminate()
    assert terminated == []


@pytest.mark.skipif(os.name != "nt", reason="no-Job PPID-reparent is Windows-only")
@pytest.mark.asyncio
async def test_no_job_immediate_parent_exit_kills_or_degrades(tmp_path, monkeypatch):
    """CDX 97da08d: child spawn + parent exit with no observation delay."""
    import agent_bridge.execution_host as eh

    monkeypatch.setattr(eh._WinJob, "assign", lambda self, pid: False)
    script = tmp_path / "fast.py"
    script.write_text(
        "import os, subprocess, sys\n"
        "child = subprocess.Popen("
        "[sys.executable, '-c', 'import time; time.sleep(90)'])\n"
        "print(f'CHILD={child.pid}', flush=True)\n"
        "os._exit(0)\n",
        encoding="utf-8",
    )
    handle = await ProcessHost().spawn(
        [sys.executable, str(script)],
        cwd=str(tmp_path),
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    assert handle._job is None
    raw = await asyncio.wait_for(handle.proc.stdout.readline(), timeout=5)
    child_pid = int(raw.decode().strip().split("=", 1)[1])
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and handle.alive():
        await asyncio.sleep(0.02)
    handle.reap_on_completion()
    gc_alive = _pid_alive(child_pid)
    assert handle.tree_stop_degraded, (
        "dead parent + failed taskkill /T is not a clean no-Job Stop"
    )
    if gc_alive:
        eh._windows_kill_pid(child_pid)
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline and _pid_alive(child_pid):
        await asyncio.sleep(0.05)
    assert not _pid_alive(child_pid)


@pytest.mark.asyncio
async def test_wait_direct_child_exit_uses_returncode_not_pipe_wait():
    """CDX F1: do not wait on asyncio pipe-lifetime wait() once returncode is set."""

    class _PipeBlocked:
        pid = 424242
        returncode = 0

        async def wait(self):
            await asyncio.Future()

    await asyncio.wait_for(_wait_direct_child_exit(_PipeBlocked()), timeout=0.5)


@pytest.mark.asyncio
async def test_spawn_resolve_false_allows_cmd_wrapper(tmp_path):
    """CDX F3: actions/jobs must be able to spawn a fixed .cmd/.bat wrapper."""
    if os.name == "nt":
        wrapper = tmp_path / "wrap.cmd"
        wrapper.write_text("@echo WRAPPER_OK\n", encoding="utf-8")
        argv = [str(wrapper)]
    else:
        wrapper = tmp_path / "wrap.cmd"
        wrapper.write_text("#!/bin/sh\necho WRAPPER_OK\n", encoding="utf-8")
        wrapper.chmod(0o755)
        argv = [str(wrapper)]
    handle = await ProcessHost().spawn(
        argv,
        cwd=str(tmp_path),
        resolve=False,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    try:
        stdout, _ = await asyncio.wait_for(handle.proc.communicate(), timeout=8)
    finally:
        handle.close_ownership(reap=False)
    text = stdout.decode("utf-8", errors="replace")
    assert handle.proc.returncode == 0, text
    assert "WRAPPER_OK" in text


@pytest.mark.asyncio
async def test_spawn_resolve_true_still_refuses_lossy_shim(tmp_path):
    shim = _write_shim(tmp_path / "tool.CMD", "@echo hi %*\n")
    with pytest.raises(LossyShimError):
        await ProcessHost().spawn(
            [str(shim)],
            cwd=str(tmp_path),
            resolve=True,
        )


@pytest.mark.asyncio
async def test_stdin_write_failure_preserves_child_stderr_and_exit(tmp_path):
    """CDX F5: a failed stdin write must not mask the child's own diagnostic."""
    script = tmp_path / "diag.py"
    script.write_text(
        "import sys\n"
        "sys.stderr.write('AUTH_SENTINEL_CHILD_DIAGNOSTIC\\n')\n"
        "sys.stderr.flush()\n"
        "sys.exit(7)\n",
        encoding="utf-8",
    )
    with pytest.raises(ExecutionHostError) as ei:
        await ProcessHost().spawn(
            [sys.executable, str(script)],
            cwd=str(tmp_path),
            stdin_data=b"x" * (4 * 1024 * 1024),
            resolve=False,
        )
    msg = str(ei.value)
    assert "AUTH_SENTINEL_CHILD_DIAGNOSTIC" in msg
    assert "7" in msg


@pytest.mark.asyncio
async def test_headless_parent_exit_does_not_false_hard_ceiling(tmp_path, monkeypatch):
    """CDX F1: leftover grandchild holding stdout must not become hard_ceiling."""
    script = tmp_path / "holdpipe.py"
    script.write_text(
        "import os, subprocess, sys\n"
        "child = subprocess.Popen(\n"
        "    [sys.executable, '-c', 'import time; time.sleep(90)'],\n"
        ")\n"
        "print(f'CHILD={child.pid}', flush=True)\n"
        "print('PARENT_OK', flush=True)\n"
        "os._exit(0)\n",
        encoding="utf-8",
    )
    fake_argv = [sys.executable, str(script)]
    monkeypatch.setattr(
        "agent_bridge.runner.build_turn_args",
        lambda *a, **k: (fake_argv, ""),
    )
    cfg = BridgeConfig(provider_mode="live", data_dir=str(tmp_path / "d"))
    runner = AgentRunner(cfg)
    profile = _profile(kind="generic", cwd=str(tmp_path), timeout=3.0, command=fake_argv)
    started = time.monotonic()
    result = await runner.run_turn(profile, "go", "")
    elapsed = time.monotonic() - started
    assert result.failure_class != "hard_ceiling", result.error
    assert result.ok, result.error
    assert "PARENT_OK" in (result.reply or "")
    assert elapsed < 2.8
    child_line = next(
        line for line in (result.reply or "").splitlines() if line.startswith("CHILD=")
    )
    child_pid = int(child_line.split("=", 1)[1])
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and _pid_alive(child_pid):
        await asyncio.sleep(0.05)
    assert not _pid_alive(child_pid), "grandchild must be reaped on parent completion"
