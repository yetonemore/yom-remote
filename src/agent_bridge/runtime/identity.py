"""Run identity and PID birth markers (reuse-hazard reduction)."""

from __future__ import annotations

import os
import uuid


def new_run_id() -> str:
    return uuid.uuid4().hex


def pid_start_identity(pid: int | None, *, k32=None) -> str:
    """Best-effort process birth token.

    Windows: process creation FILETIME from ``GetProcessTimes`` (decimal).
    Linux: ``/proc/<pid>/stat`` starttime (field 22). Empty when unavailable.
    Combined with pid this is enough to reject a reused pid after restart.
    ``k32`` is a Win32 stand-in for tests; production leaves it unset.
    """
    if not pid:
        return ""
    if k32 is not None or os.name == "nt":
        return _windows_creation_token(int(pid), k32=k32)
    token = proc_start_token(int(pid))
    if token:
        return token
    try:
        return str(int(os.stat(f"/proc/{int(pid)}").st_ctime))
    except OSError:
        return ""


def parse_proc_stat_start(stat: str) -> str:
    """``/proc/<pid>/stat`` field 22 (starttime), after the comm field.

    ``comm`` is wrapped in parentheses and may itself contain spaces and
    ``)``. The last ``)`` ends it. starttime is then index 19 of what remains
    (man proc: field 22 overall).
    """
    if not stat:
        return ""
    close = stat.rfind(")")
    rest = stat[close + 2 :].split() if close != -1 else stat.split()
    if len(rest) >= 20:
        return rest[19]
    return ""


def proc_start_token(pid: int) -> str:
    """Current ``/proc/<pid>`` starttime. Empty when the file cannot be read."""
    try:
        with open(f"/proc/{int(pid)}/stat", encoding="utf-8") as fh:
            return parse_proc_stat_start(fh.read())
    except (OSError, ValueError):
        return ""


def creation_token_from_handle(k32, handle) -> str:
    """Creation FILETIME for an already-open process handle. Does not close it."""
    if not handle:
        return ""
    import ctypes
    from ctypes import wintypes

    class _FILETIME(ctypes.Structure):
        _fields_ = [
            ("dwLowDateTime", wintypes.DWORD),
            ("dwHighDateTime", wintypes.DWORD),
        ]

    _windll = getattr(ctypes, "WinDLL", None)
    if _windll is not None and isinstance(k32, _windll):
        k32.GetProcessTimes.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(_FILETIME),
            ctypes.POINTER(_FILETIME),
            ctypes.POINTER(_FILETIME),
            ctypes.POINTER(_FILETIME),
        ]
        k32.GetProcessTimes.restype = wintypes.BOOL
    created = _FILETIME()
    exited = _FILETIME()
    kernel = _FILETIME()
    user = _FILETIME()
    ok = k32.GetProcessTimes(
        handle,
        ctypes.byref(created),
        ctypes.byref(exited),
        ctypes.byref(kernel),
        ctypes.byref(user),
    )
    if not ok:
        return ""
    value = (int(created.dwHighDateTime) << 32) | int(created.dwLowDateTime)
    return str(value) if value else ""


def _windows_creation_token(pid: int, *, k32=None) -> str:
    """Creation FILETIME as a decimal string. Empty if the pid cannot be opened."""
    if pid <= 0:
        return ""
    import ctypes
    from ctypes import wintypes

    if k32 is None:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.CloseHandle.restype = wintypes.BOOL
    # PROCESS_QUERY_LIMITED_INFORMATION. Not PROCESS_TERMINATE.
    # Query-only callers close here. The stop path must not use this helper:
    # it keeps one handle open through TerminateProcess.
    handle = k32.OpenProcess(0x1000, False, int(pid))
    if not handle:
        return ""
    try:
        return creation_token_from_handle(k32, handle)
    finally:
        k32.CloseHandle(handle)


def pid_matches(pid: int | None, identity: str) -> bool:
    if not pid or not identity:
        return False
    return pid_start_identity(pid) == identity
