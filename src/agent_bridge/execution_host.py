"""Minimal ExecutionHost seam (P0) — process/pipes backend.

Layer 1 in the accepted-for-now architecture: executable resolution, spawn,
stdio plumbing, process-tree ownership, liveness, Stop. Protocol semantics
(ACP / stream-json / JSONL) stay in adapters. A later PtyHost can sit beside
this ProcessHost behind the same handle contract.

Windows Job Objects and POSIX process groups provide *ownership* so Stop
terminates the whole tree. They do **not** couple worker lifetime to Bridge
death: JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE is never set (``KILL_ON_JOB_CLOSE``
stays false).

That flag would kill every worker when the host handle closes, including a
planned restart and any job that accidentally contains the bridge itself.
Survivable work (a reply already flushed, or a worker still editing) would
die with the listener. The safer control is an explicit stop of one stored
pid whose creation FILETIME still matches, behind ``BRIDGE_ORPHAN_CHILD_STOP``
(default off) and never inside ``REAP_MIN_AGE_S``. See ``orphan_stop.py``.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import shutil
import signal
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from agent_bridge.procs import kill_process_tree, kill_pid_tree

log = logging.getLogger("agent_bridge.execution_host")

IS_WINDOWS = os.name == "nt"
# Tripwire: spawn must not arm JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE.
KILL_ON_JOB_CLOSE = False
LOSSY_SHIM_SUFFIXES = {".cmd", ".bat", ".ps1"}

_Which = Callable[[str], str | None]
_RESOLVE_CACHE: dict[tuple[str, str], str] = {}


def clear_resolve_cache() -> None:
    """Drop memoized native-exe lookups (tests / PATH change)."""
    _RESOLVE_CACHE.clear()

# Windows creation flags. CREATE_NO_WINDOW keeps worker consoles off the desktop.
# Do not combine with CREATE_BREAKAWAY_FROM_JOB: a parent job that forbids
# breakaway can hang CreateProcess (Workstation pytest / scheduled-task hosts).
_CREATE_NO_WINDOW = 0x08000000

_EXE_IN_SHIM = re.compile(
    r'(?P<p>(?:%[~\w]+%|\$basedir)?(?:\\|/)?[^\s"\']+?\.exe)',
    re.IGNORECASE,
)
_NODE_NAMES = frozenset({"node.exe", "node"})


class ExecutionHostError(Exception):
    """Spawn / resolution failure that should surface as SPAWN_FAILURE."""


class LossyShimError(ExecutionHostError):
    """PATH resolved to a .CMD/.BAT/.PS1 shim with no native target."""


def is_lossy_shim(path: Path | str) -> bool:
    return Path(path).suffix.lower() in LOSSY_SHIM_SUFFIXES


def prompt_channel_for(kind: str) -> str:
    """Where the turn prompt travels.

    Codex `exec` / `exec resume` read stdin when the prompt arg is omitted or
    `-`. Other headless kinds keep argv (`-p` / `-t`); warm sessions use a
    protocol field and never call this.
    """
    return "stdin" if kind == "codex" else "argv"


def resolve_native_executable(
    command: str, *, which: _Which | None = None,
) -> str:
    """Resolve *command* to a native executable.

    Refuses to return `.CMD` / `.BAT` / `.PS1` shims: those invoke `cmd.exe`
    / PowerShell and truncate multiline argv at the first newline (Workstation CDX
    2026-08-19). When a shim is all PATH has, walk npm-style vendor layouts
    and parse the shim text for a sibling `.exe`. Fail truthfully if none.
    """
    command = (command or "").strip()
    if not command:
        raise ExecutionHostError("empty executable name")
    cache_key: tuple[str, str] | None = None
    if which is None:
        cache_key = (command, os.environ.get("PATH", ""))
        cached = _RESOLVE_CACHE.get(cache_key)
        if cached is not None:
            if Path(cached).is_file():
                return cached
            _RESOLVE_CACHE.pop(cache_key, None)
    # Qoder's stream-json mode is a persistent stdio protocol.  Presentation
    # wrappers commonly buffer stdout until the child exits (POSIX) or launch
    # through an interpreter-backed .cmd file (Windows), neither of which is a
    # valid transport for that protocol.  Qoder installs its native binary in
    # this stable per-user vendor directory on both supported hosts, so prefer
    # it for the bare command name.  Explicit paths still mean exactly what the
    # operator configured.
    if Path(command).parent == Path(".") and Path(command).stem.lower() == "qodercli":
        vendor = _qoder_vendor_executable()
        if vendor is not None:
            resolved = str(vendor.resolve())
            if cache_key is not None:
                _RESOLVE_CACHE[cache_key] = resolved
            return resolved

    finder = which if which is not None else shutil.which
    found = finder(command)
    if not found:
        # Absolute/relative path already pointing at a file.
        direct = Path(command)
        if direct.is_file():
            found = str(direct)
        else:
            raise ExecutionHostError(f"CLI not found on PATH: {command}")
    path = Path(found)
    if not is_lossy_shim(path):
        resolved = str(path.resolve()) if path.exists() else str(path)
        if cache_key is not None:
            _RESOLVE_CACHE[cache_key] = resolved
        return resolved
    native = _native_from_shim(path, command)
    if native is not None:
        resolved = str(native.resolve())
        if cache_key is not None:
            _RESOLVE_CACHE[cache_key] = resolved
        return resolved
    raise LossyShimError(
        f"refusing lossy Windows shim {path} "
        f"(.CMD/.BAT/.PS1); no native executable found for {command!r}"
    )


def _native_from_shim(shim: Path, command: str) -> Path | None:
    stem = Path(command).stem or shim.stem
    same = shim.with_suffix(".exe")
    if same.is_file() and same.name.lower() not in _NODE_NAMES:
        return same
    parsed = _exes_named_in_shim(shim)
    for cand in parsed:
        if cand.is_file() and cand.name.lower() not in _NODE_NAMES:
            if cand.stem.lower() == stem.lower():
                return cand
    root = shim.parent / "node_modules"
    if root.is_dir():
        hit = _find_vendor_exe(root, stem)
        if hit is not None:
            return hit
    return None


def _qoder_vendor_executable() -> Path | None:
    """Return Qoder's native per-user binary, never a presentation wrapper."""
    root = Path.home() / ".qoder" / "bin" / "qodercli"
    if not root.is_dir():
        return None
    if IS_WINDOWS:
        exact = root / "qodercli.exe"
        patterns = ("qodercli*.exe",)
    else:
        exact = root / "qodercli"
        patterns = ("qodercli", "qodercli-*")
    if exact.is_file() and (IS_WINDOWS or os.access(exact, os.X_OK)):
        return exact
    candidates: list[Path] = []
    for pattern in patterns:
        candidates.extend(
            path for path in root.glob(pattern)
            if path.is_file()
            and not is_lossy_shim(path)
            and (IS_WINDOWS or os.access(path, os.X_OK))
        )
    if not candidates:
        return None
    # Installer-created binaries have monotonically newer mtimes; this also
    # avoids lexical version mistakes such as 1.1.9 sorting after 1.1.17.
    return max(candidates, key=lambda path: (path.stat().st_mtime, path.name))


def _exes_named_in_shim(shim: Path) -> list[Path]:
    try:
        text = shim.read_text(encoding="utf-8", errors="replace")[:8000]
    except OSError:
        return []
    base = str(shim.parent)
    out: list[Path] = []
    for match in _EXE_IN_SHIM.finditer(text):
        raw = match.group("p")
        raw = raw.replace("%~dp0", base + os.sep)
        raw = raw.replace("%dp0%", base + os.sep)
        raw = raw.replace("$basedir", base)
        raw = raw.replace("/", os.sep).strip().strip('"').strip("'")
        if not raw:
            continue
        cand = Path(raw)
        if not cand.is_absolute():
            cand = shim.parent / cand
        with contextlib.suppress(OSError):
            cand = cand.resolve()
        out.append(cand)
    return out


def _find_vendor_exe(node_modules: Path, stem: str) -> Path | None:
    """Bounded walk. Skip dotted npm cache dirs (`.codex-xxxx`)."""
    target = f"{stem}.exe".lower()
    vendor_hits: list[Path] = []
    bin_hits: list[Path] = []
    other: list[Path] = []
    seen = 0
    for dirpath, dirnames, filenames in os.walk(node_modules):
        dirnames[:] = [d for d in dirnames if not d.startswith(".")]
        seen += 1
        if seen > 400:
            break
        for name in filenames:
            if name.lower() != target:
                continue
            full = Path(dirpath) / name
            parts = {p.lower() for p in full.parts}
            if "vendor" in parts:
                vendor_hits.append(full)
            elif full.parent.name.lower() == "bin":
                bin_hits.append(full)
            else:
                other.append(full)
            if len(vendor_hits) + len(bin_hits) + len(other) >= 8:
                break
        if len(vendor_hits) + len(bin_hits) + len(other) >= 8:
            break
    for group in (vendor_hits, bin_hits, other):
        if group:
            return group[0]
    return None


# -- Windows Job Object ----------------------------------------------------


class _WinJob:
    """Unnamed job without KILL_ON_JOB_CLOSE."""

    def __init__(self) -> None:
        self._handle = 0
        if not IS_WINDOWS:
            return
        import ctypes
        from ctypes import wintypes

        self._k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self._k32.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
        self._k32.CreateJobObjectW.restype = wintypes.HANDLE
        self._k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        self._k32.AssignProcessToJobObject.restype = wintypes.BOOL
        self._k32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
        self._k32.TerminateJobObject.restype = wintypes.BOOL
        self._k32.CloseHandle.argtypes = [wintypes.HANDLE]
        self._k32.CloseHandle.restype = wintypes.BOOL
        self._k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        self._k32.OpenProcess.restype = wintypes.HANDLE
        handle = self._k32.CreateJobObjectW(None, None)
        if not handle:
            raise OSError("CreateJobObjectW failed")
        self._handle = int(handle)

    def assign(self, pid: int) -> bool:
        if not self._handle or pid <= 0:
            return False
        PROCESS_SET_QUOTA = 0x0100
        PROCESS_TERMINATE = 0x0001
        PROCESS_SYNCHRONIZE = 0x00100000
        PROCESS_QUERY = 0x0400
        access = PROCESS_SET_QUOTA | PROCESS_TERMINATE | PROCESS_SYNCHRONIZE | PROCESS_QUERY
        proc = self._k32.OpenProcess(access, False, pid)
        if not proc:
            log.warning("OpenProcess failed for pid %s", pid)
            return False
        try:
            ok = bool(self._k32.AssignProcessToJobObject(self._handle, proc))
            if not ok:
                log.warning("AssignProcessToJobObject failed for pid %s", pid)
            return ok
        finally:
            self._k32.CloseHandle(proc)

    def pids(self) -> list[int]:
        """Best-effort PIDs currently assigned to this job. Empty on query fail."""
        if not self._handle:
            return []
        import ctypes
        from ctypes import wintypes

        job_object_basic_process_id_list = 3

        class _IdList(ctypes.Structure):
            _fields_ = [
                ("NumberOfAssignedProcesses", wintypes.DWORD),
                ("NumberOfProcessIdsInList", wintypes.DWORD),
                ("ProcessIdList", ctypes.c_void_p * 64),
            ]

        info = _IdList()
        needed = wintypes.DWORD(0)
        query = self._k32.QueryInformationJobObject
        query.argtypes = [
            wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID,
            wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
        ]
        query.restype = wintypes.BOOL
        ok = bool(query(
            self._handle, job_object_basic_process_id_list,
            ctypes.byref(info), ctypes.sizeof(info), ctypes.byref(needed),
        ))
        if not ok:
            return []
        count = min(int(info.NumberOfProcessIdsInList), 64)
        out: list[int] = []
        for i in range(count):
            val = info.ProcessIdList[i]
            if val:
                out.append(int(val))
        return out

    def contains_pid(self, pid: int) -> bool:
        if not isinstance(pid, int) or pid <= 0:
            return False
        return pid in self.pids()

    def terminate(self) -> None:
        if not self._handle:
            return
        host = os.getpid()
        if self.contains_pid(host):
            log.warning(
                "refusing TerminateJobObject: host pid %s is in the job",
                host,
            )
            return
        self._k32.TerminateJobObject(self._handle, 1)

    def close(self) -> None:
        if not self._handle:
            return
        with contextlib.suppress(OSError):
            self._k32.CloseHandle(self._handle)
        self._handle = 0


@dataclass
class ProcessHandle:
    """Ownership handle for one spawned run (direct child + descendants)."""

    proc: Any
    pid: int
    _job: _WinJob | None = field(default=None, repr=False)
    _pgid: int | None = field(default=None, repr=False)
    _ownership_closed: bool = field(default=False, repr=False)
    _known_descendants: set[int] = field(default_factory=set, repr=False)
    _tracker: Any = field(default=None, repr=False)
    _sampled_while_alive: bool = field(default=False, repr=False)
    tree_stop_degraded: bool = False

    def alive(self) -> bool:
        if self.proc is None:
            return False
        if IS_WINDOWS and isinstance(self.pid, int) and self.pid > 0:
            return win_pid_alive(self.pid)
        return self.proc.returncode is None

    def track_descendants(self) -> None:
        """Record live Windows descendants for best-effort cleanup.

        After the parent exits, PPID links are gone. Samples never prove that
        no later descendant existed; Stop truth uses taskkill /T, not this set.
        """
        if not IS_WINDOWS or not isinstance(self.pid, int) or self.pid <= 0:
            return
        if self.alive():
            self._known_descendants.update(_windows_descendant_pids(self.pid))
            self._sampled_while_alive = True
        self._known_descendants = {
            p for p in self._known_descendants
            if p != self.pid and win_pid_alive(p)
        }

    def owned_descendants(self) -> list[int]:
        self.track_descendants()
        return sorted(self._known_descendants)

    def start_descendant_tracker(self) -> None:
        if not IS_WINDOWS or self._job is not None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        if self._tracker is not None and not self._tracker.done():
            return

        async def _tick() -> None:
            while not self._ownership_closed:
                self.track_descendants()
                if not self.alive():
                    break
                await asyncio.sleep(0.02)

        self._tracker = loop.create_task(_tick())

    def _stop_tracker(self) -> None:
        task = self._tracker
        self._tracker = None
        if task is not None:
            task.cancel()

    def terminate_tree(self) -> None:
        """Stop the whole owned tree. Does not wait.

        Order: process-group / taskkill first, then Job Object terminate
        for leftover grandchildren. Warm/ACP callers release stdio before
        this so a live Proactor reader cannot deadlock. The Job handle is
        closed after terminate so Stop/timeout paths cannot leak it.
        When no Job could be assigned, Windows tree-kill is awaited so
        killing the parent cannot orphan a grandchild.
        """
        if self._pgid is not None and self._pgid > 0:
            with contextlib.suppress(ProcessLookupError, OSError, PermissionError):
                os.killpg(self._pgid, signal.SIGKILL)
        if self._job is None and IS_WINDOWS and isinstance(self.pid, int) and self.pid > 0:
            self._no_job_windows_tree(kill_parent=True)
        else:
            kill_process_tree(self.proc)
            if isinstance(self.pid, int) and self.pid > 0:
                kill_pid_tree(self.pid)
        if self._job is not None:
            with contextlib.suppress(OSError):
                self._job.terminate()
            self.close_ownership(reap=False)
        else:
            self._stop_tracker()

    def reap_on_completion(self) -> None:
        """After the direct child has exited, reap leftover descendants.

        This is run-complete hygiene, not control-plane-death coupling.
        """
        if self._job is not None:
            host = os.getpid()
            job_holds_host = self._job.contains_pid(host)
            if job_holds_host:
                log.warning(
                    "skipping Job terminate on reap: host pid %s is in the job",
                    host,
                )
            else:
                with contextlib.suppress(OSError):
                    self._job.terminate()
            self.close_ownership(reap=False)
            if job_holds_host and IS_WINDOWS and isinstance(self.pid, int) and self.pid > 0:
                self._no_job_windows_tree(kill_parent=False)
            return
        if self._pgid is not None and self._pgid > 0:
            with contextlib.suppress(ProcessLookupError, OSError, PermissionError):
                os.killpg(self._pgid, signal.SIGKILL)
            return
        if IS_WINDOWS and isinstance(self.pid, int) and self.pid > 0:
            self._no_job_windows_tree(kill_parent=False)
            return
        if isinstance(self.pid, int) and self.pid > 0:
            kill_pid_tree(self.pid)

    def _no_job_windows_tree(self, *, kill_parent: bool) -> None:
        """Best-effort no-Job tree Stop. Proof is taskkill /T, not polling.

        Known descendants are still killed after the parent dies. A live
        Toolhelp sample is never treated as proof that no later child existed.
        If the parent is already dead and taskkill /T did not succeed,
        ownership is unproven and the Stop is degraded.
        """
        descendants = self.owned_descendants()
        parent_was_alive = self.alive()
        # Incident #3: never taskkill /T a PID that already exited (rc 128
        # was the last host log line before :8765 vanished). Ownership stays
        # unproven without /T so Stop remains degraded.
        if parent_was_alive:
            taskkill_ok = _wait_taskkill(self.pid)
        else:
            taskkill_ok = False
        leftover = [p for p in descendants if win_pid_alive(p)]
        for child_pid in leftover:
            _windows_kill_pid(child_pid)
        if kill_parent and parent_was_alive and self.alive():
            kill_process_tree(self.proc)
            _windows_kill_pid(self.pid)
        leftover = self.owned_descendants()
        parent_left = kill_parent and self.alive()
        parent_dead = not self.alive()
        unproven = parent_dead and not taskkill_ok
        self.tree_stop_degraded = bool(leftover or parent_left or unproven)
        if self.tree_stop_degraded:
            log.warning(
                "no-Job tree op could not confirm descendant cleanup for pid %s "
                "(leftover=%s parent_left=%s taskkill_ok=%s)",
                self.pid, leftover, parent_left, taskkill_ok,
            )
        self._stop_tracker()

    def close_ownership(self, *, reap: bool = True) -> None:
        """Drop the job/pgroup handle.

        reap=False is the control-plane-loss path: closing must not kill.
        """
        if reap:
            self.reap_on_completion()
            return
        if self._ownership_closed:
            return
        self._ownership_closed = True
        self._stop_tracker()
        if self._job is not None:
            self._job.close()
            self._job = None
        # POSIX: dropping the parent reference does not kill the session.


class ProcessHost:
    """Native process/pipes ExecutionHost backend."""

    async def spawn(
        self,
        argv: list[str],
        *,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        stdin: Any = asyncio.subprocess.DEVNULL,
        stdout: Any = asyncio.subprocess.PIPE,
        stderr: Any = asyncio.subprocess.PIPE,
        limit: int | None = None,
        stdin_data: bytes | None = None,
        resolve: bool = True,
    ) -> ProcessHandle:
        if not argv:
            raise ExecutionHostError("empty argv")
        exe = argv[0]
        rest = list(argv[1:])
        if resolve:
            exe = resolve_native_executable(exe)
            if is_lossy_shim(exe):
                raise LossyShimError(f"refusing to spawn lossy shim: {exe}")
        else:
            exe, rest = _unresolved_argv(exe, rest)
        kwargs: dict[str, Any] = {
            "stdout": stdout,
            "stderr": stderr,
            "stdin": asyncio.subprocess.PIPE if stdin_data is not None else stdin,
            "cwd": cwd or None,
            "env": env,
        }
        if limit is not None:
            kwargs["limit"] = limit
        if IS_WINDOWS:
            # Job Object owns the tree. CREATE_NEW_PROCESS_GROUP is not
            # required and has hung console Python children in isolation.
            kwargs["creationflags"] = _CREATE_NO_WINDOW
        else:
            kwargs["start_new_session"] = True
        try:
            proc = await asyncio.create_subprocess_exec(exe, *rest, **kwargs)
        except FileNotFoundError as exc:
            raise ExecutionHostError(f"CLI not found on PATH: {exe}") from exc
        except OSError as exc:
            raise ExecutionHostError(f"Failed to start {exe}: {exc}") from exc
        job: _WinJob | None = None
        pgid: int | None = None
        pid = int(proc.pid or 0)
        if IS_WINDOWS and pid > 0:
            try:
                job = _WinJob()
                if not job.assign(pid):
                    log.warning(
                        "Job Object assign failed for pid %s; "
                        "falling back to process-tree Stop",
                        pid,
                    )
                    job.close()
                    job = None
            except OSError as exc:
                log.warning(
                    "Job Object create/assign failed for pid %s (%s); "
                    "falling back to process-tree Stop",
                    pid,
                    exc,
                )
                job = None
        elif pid > 0:
            pgid = pid
        handle = ProcessHandle(proc=proc, pid=pid, _job=job, _pgid=pgid)
        if IS_WINDOWS and job is None and pid > 0:
            handle.start_descendant_tracker()
        if stdin_data is not None:
            if proc.stdin is None:
                handle.terminate_tree()
                raise ExecutionHostError("stdin pipe missing")
            try:
                proc.stdin.write(stdin_data)
                if not stdin_data.endswith(b"\n"):
                    proc.stdin.write(b"\n")
                await proc.stdin.drain()
                proc.stdin.close()
            except (BrokenPipeError, ConnectionResetError, OSError) as exc:
                diagnostic = await _child_stdio_diagnostic(proc)
                handle.terminate_tree()
                extra = f"; {diagnostic}" if diagnostic else ""
                raise ExecutionHostError(
                    f"failed to write stdin: {exc}{extra}"
                ) from exc
        return handle


def process_host() -> ProcessHost:
    return ProcessHost()


def win_pid_alive(pid: int) -> bool:
    """OS-level liveness. asyncio's proc.wait() can stay blocked on Windows
    while a descendant still holds stdout/stderr."""
    if pid <= 0:
        return False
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


def _unresolved_argv(exe: str, rest: list[str]) -> tuple[str, list[str]]:
    """Fixed-argv launch for actions/jobs. Wrappers stay legal here.

    Agent CLIs use ``resolve=True`` and still refuse a lossy shim. Predefined
    actions/jobs must keep bare ``npm``/``npx`` and explicit ``.cmd`` paths.
    """
    if not IS_WINDOWS:
        return exe, rest
    target = exe
    if not is_lossy_shim(target):
        found = shutil.which(exe)
        if found:
            target = found
    if is_lossy_shim(target):
        return _windows_wrapper_argv(target, rest)
    return target, rest


def _windows_wrapper_argv(exe: str, rest: list[str]) -> tuple[str, list[str]]:
    """Fixed-argv launch for operator .cmd/.bat/.ps1 wrappers (not agent CLIs)."""
    suffix = Path(exe).suffix.lower()
    if suffix in {".cmd", ".bat"}:
        comspec = os.environ.get("COMSPEC") or "cmd.exe"
        return comspec, ["/d", "/c", exe, *rest]
    if suffix == ".ps1":
        return "powershell.exe", ["-NoProfile", "-File", exe, *rest]
    return exe, rest


def _windows_descendant_pids(root_pid: int) -> list[int]:
    """Best-effort Windows process-tree snapshot via parent links."""
    if not IS_WINDOWS or root_pid <= 0:
        return []
    import ctypes
    from ctypes import wintypes

    TH32CS_SNAPPROCESS = 0x00000002
    invalid = ctypes.c_void_p(-1).value

    class PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", ctypes.c_long),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * 260),
        ]

    k32 = ctypes.windll.kernel32
    snap = k32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if not snap or snap == invalid:
        return []
    children: dict[int, list[int]] = {}
    try:
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        if not k32.Process32FirstW(snap, ctypes.byref(entry)):
            return []
        more = True
        while more:
            ppid = int(entry.th32ParentProcessID)
            pid = int(entry.th32ProcessID)
            children.setdefault(ppid, []).append(pid)
            more = bool(k32.Process32NextW(snap, ctypes.byref(entry)))
    finally:
        k32.CloseHandle(snap)
    out: list[int] = []
    stack = list(children.get(root_pid, []))
    seen = {root_pid}
    while stack:
        pid = stack.pop()
        if pid in seen:
            continue
        seen.add(pid)
        out.append(pid)
        stack.extend(children.get(pid, []))
    return out


def _windows_kill_pid(pid: int) -> bool:
    if not IS_WINDOWS or pid <= 0:
        return False
    import ctypes

    PROCESS_TERMINATE = 0x0001
    k32 = ctypes.windll.kernel32
    handle = k32.OpenProcess(PROCESS_TERMINATE, False, pid)
    if not handle:
        return False
    try:
        return bool(k32.TerminateProcess(handle, 1))
    finally:
        k32.CloseHandle(handle)


def _wait_taskkill(pid: int) -> bool:
    """Awaited Windows tree-kill. True only when taskkill exits 0."""
    try:
        completed = subprocess.run(
            ["taskkill", "/PID", str(pid), "/T", "/F"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=8,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        log.warning("taskkill failed for pid %s: %s", pid, exc)
        return False
    if completed.returncode != 0:
        log.warning(
            "taskkill exited %s for pid %s (tree Stop degraded)",
            completed.returncode,
            pid,
        )
        return False
    return True


async def _child_stdio_diagnostic(proc: Any) -> str:
    """Best-effort stderr + exit after a stdin write failure."""
    bits: list[str] = []
    if getattr(proc, "returncode", None) is None:
        with contextlib.suppress(Exception):
            await asyncio.wait_for(proc.wait(), timeout=0.4)
    code = getattr(proc, "returncode", None)
    if code is not None:
        bits.append(f"exit {code}")
    err = b""
    stderr = getattr(proc, "stderr", None)
    if stderr is not None:
        with contextlib.suppress(Exception):
            err = await asyncio.wait_for(stderr.read(4096), timeout=0.4)
    text = err.decode("utf-8", errors="replace").strip()
    if text:
        bits.append(text[:800])
    return "; ".join(bits)
