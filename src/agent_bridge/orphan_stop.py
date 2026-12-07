"""Stop one orphan child by stored pid and creation time.

Safer than JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE: a dead host does not kill
every worker, and a reused pid (same number, different creation time) is
not terminated. The flag defaults off, so today's behavior is unchanged.
Processes younger than REAP_MIN_AGE_S are never stopped.
"""

from __future__ import annotations

import ctypes
import os
from ctypes import wintypes


def _min_age() -> float:
    from agent_bridge.reaper import REAP_MIN_AGE_S

    return REAP_MIN_AGE_S


def filetime_age_s(creation_token: str, *, now: int | None = None) -> float | None:
    """Age in seconds for a Windows FILETIME token. None when it is not one."""
    try:
        created = int(str(creation_token or "").strip())
    except (TypeError, ValueError):
        return None
    # /proc jiffies and other short tokens are not FILETIMEs. Refuse to guess.
    if created < 10**15:
        return None
    if now is None:
        now = _windows_now_filetime()
    if not now:
        return None
    return max(0.0, (int(now) - created) / 10_000_000)


def _windows_now_filetime() -> int:
    class _FILETIME(ctypes.Structure):
        _fields_ = [
            ("dwLowDateTime", wintypes.DWORD),
            ("dwHighDateTime", wintypes.DWORD),
        ]

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.GetSystemTimeAsFileTime.argtypes = [ctypes.POINTER(_FILETIME)]
    k32.GetSystemTimeAsFileTime.restype = None
    now = _FILETIME()
    k32.GetSystemTimeAsFileTime(ctypes.byref(now))
    return (int(now.dwHighDateTime) << 32) | int(now.dwLowDateTime)


# PROCESS_QUERY_LIMITED_INFORMATION | PROCESS_TERMINATE. One open does both.
_QUERY_AND_TERMINATE = 0x1000 | 0x0001


def _kernel32():
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    k32.TerminateProcess.restype = wintypes.BOOL
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.CloseHandle.restype = wintypes.BOOL
    return k32


def _own_or_parent(pid: int) -> bool:
    if pid == os.getpid():
        return True
    try:
        parent = os.getppid()
    except OSError:
        return False
    return parent > 0 and pid == parent


def _use_windows_stop(k32, read_proc) -> bool:
    """Windows FILETIME path. An injected proc reader selects the Linux path."""
    if read_proc is not None:
        return False
    if k32 is not None:
        return True
    return os.name == "nt"


def _proc_decision(pid: int, stored: str, read_proc) -> str:
    """Compare a /proc starttime. Never terminate, and never say too_young.

    A starttime is clock ticks, not a Windows FILETIME, so the filetime age
    gate does not apply. A mismatch is pid reuse. A match still does not
    kill: this stop path is the Win32 handle, and a small token must not be
    reported as too_young.
    """
    from agent_bridge.runtime.identity import proc_start_token

    reader = read_proc or proc_start_token
    try:
        current = str(reader(int(pid)) or "").strip()
    except OSError:
        return "proc_unavailable"
    if not current:
        return "proc_unavailable"
    if current != stored:
        return "creation_mismatch"
    return "not_filetime"


def _stop_with_one_handle(pid: int, stored: str, k32) -> str:
    """Query creation time and maybe terminate on the same open handle."""
    from agent_bridge.runtime.identity import creation_token_from_handle

    win = k32 if k32 is not None else _kernel32()
    handle = win.OpenProcess(_QUERY_AND_TERMINATE, False, int(pid))
    if not handle:
        return "missing"
    try:
        token = creation_token_from_handle(win, handle)
        if not token or token != stored:
            return "creation_mismatch"
        ok = bool(win.TerminateProcess(handle, 1))
        return "stopped" if ok else "stop_failed"
    finally:
        win.CloseHandle(handle)


def stop_orphan_child(
    pid: int,
    stored_creation: str,
    *,
    enabled: bool,
    age_s: float | None,
    min_age_s: float | None = None,
    k32=None,
    read_proc=None,
) -> str:
    """Return a reason. Terminate only when enabled, old enough, and creation matches.

    ``k32`` mocks OpenProcess / GetProcessTimes / TerminateProcess / CloseHandle.
    Disabled, too-young, and own-pid calls do not touch Win32. The creation
    query and TerminateProcess share one handle. A /proc starttime is compared
    and then refused (``not_filetime``); it is not ``too_young``.
    """
    if not enabled:
        return "disabled"
    if isinstance(pid, int) and not isinstance(pid, bool) and pid > 0 and _own_or_parent(pid):
        return "own_process"
    stored = str(stored_creation or "").strip()
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0 or not stored:
        return "unidentified"
    if not _use_windows_stop(k32, read_proc):
        return _proc_decision(pid, stored, read_proc)
    floor = _min_age() if min_age_s is None else float(min_age_s)
    if age_s is None or float(age_s) < floor:
        return "too_young"
    return _stop_with_one_handle(pid, stored, k32)


async def stop_confirmed_orphans(store, run_ids: list[str]) -> list[int]:
    """Stop confirmed live orphans that are old enough. Never adopts them."""
    stopped: list[int] = []
    for run_id in run_ids:
        snap = await store.get_runtime_run(run_id)
        if snap is None or not snap.orphan_possible or not snap.pid or not snap.pid_start:
            continue
        age = filetime_age_s(snap.pid_start)
        result = stop_orphan_child(
            int(snap.pid),
            snap.pid_start,
            enabled=True,
            age_s=age,
        )
        if result == "stopped":
            await store.set_orphan_possible(run_id, False)
            stopped.append(int(snap.pid))
    return stopped
