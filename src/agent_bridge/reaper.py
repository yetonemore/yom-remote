"""Orphan CLI reaper — startup hygiene for warm processes (BL-064).

When the bridge dies ungracefully (crash, watchdog kill, an agent that killed
its own host on 2026-08-02), the warm CLI processes it spawned survive it:
`grok agent --always-approve stdio` trees pinning RAM — sometimes with an
`npx chrome-devtools-mcp` subtree — for days. This module reaps them ONCE,
at serve start, before the app takes traffic.

Safety rules (the 2026-08-02 post-mortem made these non-negotiable):

- Startup-only. A *periodic* reaper was rejected (CLD verification of
  BL-060): a live in-flight turn has the same on-disk/process signature as
  an orphan, and a periodic sweep already stamped a live conversation once.
- Never touches anything parented (directly or transitively) by the current
  bridge process — those are this instance's own warm sessions.
- Never touches processes whose parent is still alive — a grok running in a
  desktop TUI belongs to the user, not to us.
- Age guard: only processes older than REAP_MIN_AGE_S qualify, which also
  protects freshly-started sessions from a startup race.

Windows-first (taskkill tree kill takes the MCP subtree with it); the
selection logic is pure and hermetically tested, the process listing is an
injected seam.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
from dataclasses import dataclass

from agent_bridge import procs

log = logging.getLogger("agent_bridge.reaper")

# Process images that a previous bridge instance may have left behind.
# Deliberately narrow: `node.exe` alone would be a footgun, so node only
# qualifies when its command line names an MCP the bridge's CLIs spawn.
REAPABLE_NAMES = frozenset({"grok.exe", "goose.exe", "hermes.exe", "hermes-acp.exe"})
_MCP_CMDLINE_HINTS = ("chrome-devtools-mcp", "figma-developer-mcp")

# Younger than this = leave alone (user TUI, startup race, or a turn that
# somehow survived). The observed offenders were hours to a day old.
REAP_MIN_AGE_S = 600.0


@dataclass
class ProcInfo:
    pid: int
    ppid: int
    age_s: float
    name: str
    cmdline: str = ""


def select_reapable(
    snapshot: list[ProcInfo],
    own_pid: int,
    min_age_s: float = REAP_MIN_AGE_S,
) -> list[ProcInfo]:
    """Pure selection: which processes from *snapshot* may be reaped.

    A process qualifies when ALL hold:
      1. its image is a known bridge-spawned CLI (or node running a known
         MCP subtree);
      2. it is old enough (age guard);
      3. it is not the current bridge, and not descended from it;
      4. its parent process is gone — the signature of a bridge orphan.
         A live parent means a user session (TUI, terminal) or another
         supervisor, and we do not touch those.
    """
    by_pid = {p.pid: p for p in snapshot}
    alive = set(by_pid)

    def _descends_from_own(pid: int) -> bool:
        seen: set[int] = set()
        cur = by_pid.get(pid)
        while cur is not None and cur.pid not in seen:
            seen.add(cur.pid)
            if cur.ppid == own_pid:
                return True
            cur = by_pid.get(cur.ppid)
        return False

    out: list[ProcInfo] = []
    for p in snapshot:
        if p.pid == own_pid:
            continue
        name = p.name.lower()
        is_cli = name in REAPABLE_NAMES
        is_mcp = name in ("node.exe", "node") and any(
            h in p.cmdline for h in _MCP_CMDLINE_HINTS
        )
        if not (is_cli or is_mcp):
            continue
        if p.age_s < min_age_s:
            continue
        if _descends_from_own(p.pid):
            continue
        if p.ppid in alive:
            continue  # parented by something alive — not an orphan
        out.append(p)
    return out


def list_processes() -> list[ProcInfo]:
    """Best-effort process snapshot for the current platform."""
    if os.name == "nt":
        return _list_processes_windows()
    return _list_processes_posix()


def _list_processes_windows() -> list[ProcInfo]:
    shell = None
    for candidate in ("pwsh", "powershell"):
        try:
            import shutil as _shutil

            shell = _shutil.which(candidate)
        except Exception:  # noqa: BLE001
            shell = None
        if shell:
            break
    if not shell:
        return []
    script = (
        "Get-CimInstance Win32_Process |"
        " Select-Object ProcessId,ParentProcessId,Name,CommandLine,"
        "@{n='AgeS';e={[math]::Max(0,((Get-Date)-$_.CreationDate).TotalSeconds)}}"
        " | ConvertTo-Json -Compress"
    )
    try:
        raw = subprocess.run(  # noqa: S603 — fixed argv, no user input
            [shell, "-NoProfile", "-Command", script],
            capture_output=True, text=True, timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        log.warning("orphan reaper: process listing failed: %s", exc)
        return []
    text = (raw.stdout or "").strip()
    if not text:
        return []
    try:
        rows = json.loads(text)
    except ValueError:
        return []
    if isinstance(rows, dict):
        rows = [rows]  # ConvertTo-Json flattens a single row
    out: list[ProcInfo] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        try:
            out.append(
                ProcInfo(
                    pid=int(row.get("ProcessId") or 0),
                    ppid=int(row.get("ParentProcessId") or 0),
                    age_s=float(row.get("AgeS") or 0.0),
                    name=str(row.get("Name") or ""),
                    cmdline=str(row.get("CommandLine") or ""),
                )
            )
        except (TypeError, ValueError):
            continue
    return out


def _list_processes_posix() -> list[ProcInfo]:
    try:
        raw = subprocess.run(  # noqa: S603 — fixed argv, no user input
            ["ps", "-eo", "pid=,ppid=,etimes=,comm=,args="],
            capture_output=True, text=True, timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        log.warning("orphan reaper: process listing failed: %s", exc)
        return []
    out: list[ProcInfo] = []
    for line in (raw.stdout or "").splitlines():
        parts = line.split(None, 4)
        if len(parts) < 4:
            continue
        try:
            out.append(
                ProcInfo(
                    pid=int(parts[0]),
                    ppid=int(parts[1]),
                    age_s=float(parts[2]),
                    name=parts[3],
                    cmdline=parts[4] if len(parts) > 4 else "",
                )
            )
        except ValueError:
            continue
    return out


def reap_orphan_clis(
    own_pid: int | None = None,
    min_age_s: float = REAP_MIN_AGE_S,
    snapshot: list[ProcInfo] | None = None,
) -> list[int]:
    """Reap orphan bridge CLIs once; return the pids that were killed.

    Called from the app lifespan (startup only). The listing is injectable
    for hermetic tests; the kill itself goes through the Windows tree-kill
    so an orphan's MCP subtree dies with it.
    """
    if own_pid is None:
        own_pid = os.getpid()
    if snapshot is None:
        snapshot = list_processes()
    victims = select_reapable(snapshot, own_pid, min_age_s)
    killed: list[int] = []
    for victim in victims:
        log.info(
            "reaping orphan CLI: pid=%s name=%s age=%.0fs cmd=%.120s",
            victim.pid, victim.name, victim.age_s, victim.cmdline,
        )
        procs.kill_pid_tree(victim.pid)
        killed.append(victim.pid)
    return killed
