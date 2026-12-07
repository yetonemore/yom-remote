"""Cross-platform descendant/liveness seam (Track B C4).

Warm idle-reap must never kill a session whose worker tree is still doing
background/subagent work. The probe answers: does *pid* currently have live
descendants?

- Linux: non-blocking recursive ``/proc/<pid>/task/<pid>/children`` BFS —
  covers grandchildren without ever walking all of ``/proc`` and without
  spawning ``ps`` in the event loop.
- Windows: a stdlib-ctypes Toolhelp32 process snapshot builds a parent→child
  map (no PowerShell, no shell strings). The snapshot function is injectable
  so the seam is hermetically testable off-Windows.
- Unknown platform or probe failure returns ``None`` (unknown). Callers MUST
  degrade conservatively: never reap merely because descendant truth is
  unavailable while durable evidence says the session may still be live.
"""

from __future__ import annotations

import os
import sys
from typing import Callable, Iterable

# Traversal guards: a hostile /proc or snapshot loop must not hang the reaper.
_MAX_DEPTH = 12
_MAX_NODES = 4096

# Injectable for hermetic Windows tests: () -> iterable[(pid, ppid)].
WindowsSnapshotFn = Callable[[], Iterable[tuple[int, int]]]


def _linux_children(pid: int) -> list[int]:
    """Direct children of *pid* via /proc — one small read, never a walk."""
    try:
        with open(f"/proc/{int(pid)}/task/{int(pid)}/children",
                  encoding="utf-8") as fh:
            data = fh.read()
    except OSError:
        raise
    out: list[int] = []
    for tok in data.split():
        try:
            out.append(int(tok))
        except ValueError:
            continue
    return out


def linux_has_live_descendants(pid: int | None) -> bool | None:
    """Recursive /proc BFS. True/False are definitive; None = probe failed."""
    if not pid:
        return False
    try:
        frontier = [int(pid)]
        seen = {int(pid)}
        nodes = 0
        for _depth in range(_MAX_DEPTH):
            next_frontier: list[int] = []
            for node in frontier:
                for child in _linux_children(node):
                    if child in seen:
                        continue
                    seen.add(child)
                    nodes += 1
                    if nodes > _MAX_NODES:
                        return True  # clearly busy; stop counting
                    next_frontier.append(child)
                    # First live descendant anywhere in the tree is enough.
                    return True
            if not next_frontier:
                return False
            frontier = next_frontier
        return True  # depth limit hit with nodes still present
    except OSError:
        return None


# -- Windows ---------------------------------------------------------------

# PROCESSENTRY32W layout (tlhelp32.h). Fixed field order — ctypes only.
_WIN_PE_FIELDS = (
    ("dwSize", 4), ("cntUsage", 4), ("th32ProcessID", 4),
    ("th32DefaultHeapID", 8), ("th32ModuleID", 4),
    ("cntThreads", 4), ("th32ParentProcessID", 4),
    ("pcPriClassBase", 4), ("dwFlags", 4), ("szExeFile", 520),
)


def _windows_process_pairs() -> Iterable[tuple[int, int]]:
    """(pid, ppid) pairs from a Toolhelp32 snapshot. Stdlib ctypes only.

    ``th32ParentProcessID`` is the creation-time parent; it is stale once the
    parent exits, so callers treat an inconclusive probe conservatively.
    """
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]

    class PROCESSENTRY32(ctypes.Structure):
        _fields_ = [(name, ctypes.c_char * size) if name == "szExeFile"
                    else (name, wintypes.DWORD)
                    for name, size in _WIN_PE_FIELDS]

    TH32CS_SNAPPROCESS = 0x00000002
    INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

    snap = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if snap in (None, INVALID_HANDLE_VALUE, -1):
        raise OSError("CreateToolhelp32Snapshot failed")
    try:
        entry = PROCESSENTRY32()
        entry.dwSize = ctypes.sizeof(PROCESSENTRY32)
        pairs: list[tuple[int, int]] = []
        if not kernel32.Process32First(snap, ctypes.byref(entry)):
            return pairs
        while True:
            pairs.append((int(entry.th32ProcessID),
                          int(entry.th32ParentProcessID)))
            if not kernel32.Process32Next(snap, ctypes.byref(entry)):
                break
        return pairs
    finally:
        kernel32.CloseHandle(snap)


def _tree_has_descendant(
    root: int, pairs: Iterable[tuple[int, int]]
) -> bool | None:
    """Scan a (pid, ppid) table for any live child of *root*.

    A grandchild whose intermediate parent is alive counts via that parent;
    one whose parent already exited is not attributable to *root* on any OS
    (reparenting / stale creation-time ppid) — platform callers treat an
    inconclusive probe conservatively instead of claiming coverage.
    """
    pids: set[int] = set()
    has_child = False
    for pid, ppid in pairs:
        pids.add(pid)
        if ppid == root and pid != root:
            has_child = True
    if root not in pids:
        return None  # root gone — truth unavailable
    return has_child


# Injectable in tests (hermetic Windows seam).
_windows_snapshot: WindowsSnapshotFn = _windows_process_pairs


def set_windows_snapshot(fn: WindowsSnapshotFn | None) -> None:
    """Test hook: replace the Windows process-table source."""
    global _windows_snapshot
    _windows_snapshot = fn or _windows_process_pairs


def windows_has_live_descendants(pid: int | None) -> bool | None:
    if not pid:
        return False
    try:
        pairs = list(_windows_snapshot())
    except Exception:  # noqa: BLE001 — probe failure must degrade safely
        return None
    if not pairs:
        return None
    return _tree_has_descendant(int(pid), pairs)


def has_live_descendants(pid: int | None) -> bool | None:
    """The platform seam. True/False definitive; None = truth unavailable."""
    if not pid:
        return False
    if sys.platform.startswith("linux"):
        return linux_has_live_descendants(pid)
    if os.name == "nt":
        return windows_has_live_descendants(pid)
    return None


def descendant_protects(pid: int | None) -> bool:
    """Reaper decision helper: unknown truth protects (conservative)."""
    verdict = has_live_descendants(pid)
    return verdict is not False
