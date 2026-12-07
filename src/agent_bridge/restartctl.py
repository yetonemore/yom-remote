"""Restart-request marker — host-mediated bridge recycle (BL-067, BL-187).

A restart must never be performed by a process whose lifetime is bound to
the bridge (the AB-D35 trap: the restarter dies mid-restart, no audit row,
no response to the phone). Instead:

1. A predefined action runs ``restartctl request``, which writes
   ``logs/restart-request.json`` and exits 0 immediately — the audit row
   lands and the phone gets a normal response while the bridge is still up.
2. A host-owned consumer (Windows ``deploy/Watch-AgentBridge.ps1``, Linux
   systemd path + oneshot + timer) waits until the marker is old enough,
   then consume-once and recycles.

Linux ``PathExists`` can fire the instant the marker appears — before the
action subprocess has returned. Consume therefore refuses a young marker
(leave-in-place) and ``wait-consume`` sleeps until that grace elapses so
the ordering is:

    marker created → action exits → audit row → HTTP response → host recycle

Consume-once and the age guard live here (tested hermetically) so a stale
or replayed marker can never cause a restart loop.

BL-187: a recycle is verified only when the decision helpers below say so.
"RESTARTED" requires a new listen PID and a healthy ``/health``. A failed
attempt rewrites the marker with a backoff (``retry_not_before``) up to
``DEFAULT_MAX_ATTEMPTS``. The consumer does one try per invocation — it
does not loop.

Stdlib-only and liftable: no dependency on the bridge core (Lego, AB-D27).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import time
import urllib.error
import urllib.request
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta, timezone
from pathlib import Path

MARKER_NAME = "restart-request.json"
ALERT_NAME = "ALERT-bridge.md"
ALERT_CLEARED_NAME = "ALERT-bridge.cleared.md"
KILL_INTENT_NAME = "kill-intent.json"
KILL_INTENT_REASONS = frozenset({"crash-recycle", "requested", "port-held"})
# Start-AgentBridge attributes an exit only while the intent is younger than this.
KILL_INTENT_MAX_AGE_S = 60.0
# Markers older than this are dropped, not acted on — a leftover file from a
# failed/abandoned request must never recycle the bridge days later.
DEFAULT_MAX_AGE_S = 600.0
# Host-side hold after marker creation. Covers action-subprocess exit, the
# ActionRunner audit write, and delivery of the HTTP response. Do not set to
# 0 on Linux PathExists — that recreates the decapitation race.
DEFAULT_MIN_AGE_S = 10.0
# Failed verification rewrites the marker at most this many times in total
# (the attempt that hits the cap does not rewrite). One try per consumer
# invocation; backoff stops a tight loop.
DEFAULT_MAX_ATTEMPTS = 3
DEFAULT_RETRY_BACKOFF_S = (30.0, 60.0)

REQUESTED_REPLY = (
    "Restart requested — the host will recycle the bridge shortly. "
    "In-flight turns end with a Retry note."
)

# Ancestors we must not taskkill. The Serve task's powershell is the parent
# of the cmd launcher; killing it from the watchdog is unnecessary and, if
# the walk is wrong, would kill the watchdog itself.
_HOST_SHELLS = frozenset({
    "powershell.exe", "powershell", "pwsh.exe", "pwsh",
    "explorer.exe", "services.exe", "svchost.exe",
    "wscript.exe", "wscript", "cscript.exe", "cscript",
})
# The watchdog is a host process. Blank WMI command lines must not make
# its name, or anything above the launcher, the taskkill target.
_NEVER_NAMES = frozenset({"watchdog", "watchdog.exe"})
_PYTHON = frozenset({"python.exe", "pythonw.exe", "python", "pythonw"})
_BRIDGE_EXE = frozenset({"agent-bridge.exe", "agent-bridge"})
_CMD = frozenset({"cmd.exe", "cmd"})
# Console host sits beside the launcher. It is not the bridge and not a
# reason to stop the walk before cmd.exe.
_SKIP = frozenset({"conhost.exe", "conhost"})


def marker_path(logs_dir: str | Path) -> Path:
    return Path(logs_dir) / MARKER_NAME


def _atomic_write(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(
        dir=str(path.parent), prefix=".restart-", suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle)
        os.replace(tmp, path)  # atomic on POSIX and Windows
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def write_request(
    logs_dir: str | Path,
    requester: str = "predefined-action",
    min_age_s: float = DEFAULT_MIN_AGE_S,
) -> dict:
    """Atomically write a fresh restart-request marker; return its payload."""
    path = marker_path(logs_dir)
    now = datetime.now(timezone.utc)
    payload = {
        "version": 2,
        "requested_at": now.isoformat(),
        "not_before": (now + timedelta(seconds=max(0.0, min_age_s))).isoformat(),
        "requester": requester,
        "attempts": 0,
    }
    _atomic_write(path, payload)
    return payload


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _aware(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def _parse_payload(raw: str) -> dict | None:
    try:
        payload = json.loads(raw)
        if not isinstance(payload, dict):
            return None
        requested_at = datetime.fromisoformat(str(payload.get("requested_at", "")))
    except (ValueError, TypeError):
        return None
    payload["_requested_at"] = _aware(requested_at)
    return payload


def _retry_hold(payload: Mapping, moment: datetime) -> bool:
    """True when a failed attempt asked us to wait before trying again."""
    raw = payload.get("retry_not_before")
    if not raw:
        return False
    try:
        hold = _aware(datetime.fromisoformat(str(raw)))
    except ValueError:
        return False
    return moment < hold


def _unlink_quiet(path: Path) -> None:
    try:
        path.unlink()
    except OSError:
        pass


def consume_request(
    logs_dir: str | Path,
    max_age_s: float = DEFAULT_MAX_AGE_S,
    now: datetime | None = None,
    min_age_s: float = DEFAULT_MIN_AGE_S,
) -> dict | None:
    """Consume a fresh, old-enough restart request exactly once.

    Returns the payload only when the marker exists, parses, is at least
    *min_age_s* old, is younger than *max_age_s*, and is not inside a
    failed-attempt backoff (``retry_not_before``). Young markers and
    backoff holds are left in place. Stale or malformed markers are dropped.
    The file is removed BEFORE the caller acts (consume-once) once it is
    eligible — a crash between acting and removing could otherwise replay
    the restart. On a verified failure the caller rewrites it via
    ``defer_restart``.
    """
    path = marker_path(logs_dir)
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return None
    payload = _parse_payload(raw)
    if payload is None:
        _unlink_quiet(path)
        return None
    requested_at = payload.pop("_requested_at")
    moment = now or _utcnow()
    age = (moment - requested_at).total_seconds()
    if age < 0 or age > max_age_s:
        _unlink_quiet(path)
        return None
    if age < min_age_s:
        return None  # still in host grace — leave the file
    if _retry_hold(payload, moment):
        return None  # bounded backoff — leave the file
    _unlink_quiet(path)
    return payload


def _hold_remaining(parsed: Mapping, moment: datetime, min_age_s: float) -> float:
    requested_at = parsed["_requested_at"]
    remaining = min_age_s - (moment - requested_at).total_seconds()
    raw = parsed.get("retry_not_before")
    if raw:
        try:
            retry_at = _aware(datetime.fromisoformat(str(raw)))
        except ValueError:
            retry_at = None
        if retry_at is not None:
            remaining = max(remaining, (retry_at - moment).total_seconds())
    return remaining


def wait_consume_request(
    logs_dir: str | Path,
    max_age_s: float = DEFAULT_MAX_AGE_S,
    min_age_s: float = DEFAULT_MIN_AGE_S,
    now_fn=None,
    sleep_fn=time.sleep,
) -> dict | None:
    """Sleep until the marker is old enough, then consume-once.

    Also sleeps through ``retry_not_before`` so a timer tick that arrives
    during backoff does not busy-spin or consume early. Does not wait for a
    marker to appear (PathExists / the watchdog tick already observed it).
    Returns the payload when consumed, or None when the marker is missing,
    stale, or malformed.
    """
    now_fn = now_fn or _utcnow
    started = now_fn()
    limit_s = max_age_s + min_age_s + 1.0
    while True:
        got = consume_request(
            logs_dir, max_age_s=max_age_s, now=now_fn(), min_age_s=min_age_s
        )
        if got is not None:
            return got
        path = marker_path(logs_dir)
        if not path.exists():
            return None
        elapsed = (now_fn() - started).total_seconds()
        if elapsed > limit_s:
            return None
        try:
            raw = path.read_text(encoding="utf-8")
            parsed = _parse_payload(raw)
            if parsed is None:
                consume_request(
                    logs_dir, max_age_s=max_age_s, now=now_fn(), min_age_s=0.0
                )
                return None
            remaining = _hold_remaining(parsed, now_fn(), min_age_s)
        except OSError:
            return None
        if remaining <= 0:
            continue
        sleep_fn(remaining)
    return None


def _as_pids(values: Sequence[int] | str) -> list[int]:
    if isinstance(values, str):
        parts = values.replace(";", ",").split(",")
    else:
        parts = list(values)
    out: list[int] = []
    for part in parts:
        try:
            pid = int(str(part).strip())
        except (TypeError, ValueError):
            continue
        if pid > 0:
            out.append(pid)
    return out


def requested_restart_verified(
    old_pids: Sequence[int] | str,
    new_pids: Sequence[int] | str,
    health_ok: bool,
) -> bool:
    """True only when /health is ok and no previous listen PID is still bound.

    The Workstation failure mode was health-ok on the same PID after a kill that
    did not land. An empty old set (nothing was listening) plus a new PID
    and health is a real start.
    """
    old = set(_as_pids(old_pids))
    new = set(_as_pids(new_pids))
    if not health_ok or not new:
        return False
    if old & new:
        return False
    return True


def service_restart_verified(
    *,
    unit_type: str,
    old_main_pid: int,
    new_main_pid: int,
    old_invocation: str,
    new_invocation: str,
    health_ok: bool | None,
    restart_rc: int = 0,
) -> bool:
    """Linux oneshot success gate.

    ``Type=simple`` (Server ``agent-bridge.service``) must come back as a
    different non-zero MainPID and /health must answer. ``health_ok is
    None`` is not success for that type — skipping the probe must not
    count. ``Type=oneshot`` (the sequencing proof's dummy unit) has no
    lasting MainPID; a new InvocationID is the new process. Health is
    required for oneshot only when the caller actually probed.
    """
    if int(restart_rc) != 0:
        return False
    kind = (unit_type or "").strip().lower()
    new_inv = (new_invocation or "").strip()
    old_inv = (old_invocation or "").strip()
    if kind == "oneshot":
        if not new_inv or new_inv == old_inv:
            return False
        if health_ok is None:
            return True
        return bool(health_ok)
    try:
        new_pid = int(new_main_pid)
        old_pid = int(old_main_pid)
    except (TypeError, ValueError):
        return False
    if new_pid <= 0 or new_pid == old_pid:
        return False
    return health_ok is True


def _unwrap_process_chain(chain: Sequence) -> list:
    """Leaf-first rows, tolerating one extra list from PowerShell JSON.

    ``ConvertTo-Json -InputObject @($chain)`` after a wrapped return writes
    ``[[{...}, ...]]``. ``chain[0]["pid"]`` then raises. One unwrap only.
    """
    if isinstance(chain, (str, bytes)) or not isinstance(chain, Sequence):
        raise TypeError("process chain must be a list")
    rows = list(chain)
    if len(rows) == 1 and isinstance(rows[0], (list, tuple)):
        rows = list(rows[0])
    return rows


def select_bridge_tree_root(chain: Sequence[Mapping]) -> int:
    """Pick the PID ``taskkill /T /F`` should target.

    *chain* is leaf-first: the listen PID, then its parent, and so on.
    The topmost bridge process is the ``cmd.exe`` launcher whose command
    line mentions ``agent-bridge``, otherwise the highest
    ``agent-bridge`` / ``python`` ancestor still below the host shell.
    ``agent-bridge.exe`` is chosen by process name when CommandLine is
    blank (WMI on Laptop). The walk stops at powershell/pwsh/wscript/explorer
    /svchost/watchdog so the Serve task host and the watchdog are never
    the kill target.
    """
    rows = _unwrap_process_chain(chain)
    if not rows:
        raise ValueError("empty process chain")
    if not isinstance(rows[0], Mapping):
        raise TypeError("process chain entries must be objects")
    root = int(rows[0]["pid"])
    for proc in rows:
        if not isinstance(proc, Mapping):
            raise TypeError("process chain entries must be objects")
        name = str(proc.get("name") or "").strip().lower()
        cmdline = str(proc.get("cmdline") or proc.get("commandline") or "")
        pid = int(proc["pid"])
        lowered = cmdline.lower()
        if (
            name in _HOST_SHELLS
            or name in _NEVER_NAMES
            or "watch-agentbridge" in lowered
        ):
            break
        if name in _SKIP:
            continue
        # Name wins when CommandLine is blank. cmd.exe is the launcher
        # only when its command line names agent-bridge.
        if name in _PYTHON or name in _BRIDGE_EXE:
            root = pid
            continue
        if name in _CMD:
            if "agent-bridge" in lowered:
                root = pid
            break
        break
    if root <= 0:
        raise ValueError("bridge tree root pid must be positive")
    return root


def defer_restart(
    logs_dir: str | Path,
    payload: Mapping,
    *,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    backoff_s: Sequence[float] = DEFAULT_RETRY_BACKOFF_S,
    now: datetime | None = None,
) -> dict:
    """Rewrite the marker for another try, or report that the cap is spent.

    The caller has already consumed the marker. This puts it back only
    when ``attempts`` (completed failures, including this one) is still
    under *max_attempts*. Backoff is ``retry_not_before``, which consume
    leaves in place. Does not loop.
    """
    if not isinstance(payload, dict) or not payload.get("requested_at"):
        return {"retry": False, "exhausted": False, "error": "bad-payload"}
    moment = _aware(now or _utcnow())
    try:
        used = int(payload.get("attempts") or 0) + 1
    except (TypeError, ValueError):
        used = 1
    cap = max(1, int(max_attempts))
    if used >= cap:
        return {"retry": False, "exhausted": True, "attempts": used}
    schedule = tuple(float(item) for item in backoff_s) or (30.0,)
    delay = schedule[min(used - 1, len(schedule) - 1)]
    fresh = {
        "version": int(payload.get("version") or 2),
        "requested_at": payload["requested_at"],
        "not_before": payload.get("not_before") or payload["requested_at"],
        "requester": payload.get("requester") or "unknown",
        "attempts": used,
        "retry_not_before": (moment + timedelta(seconds=delay)).isoformat(),
    }
    _atomic_write(marker_path(logs_dir), fresh)
    return {
        "retry": True,
        "exhausted": False,
        "attempts": used,
        "backoff_s": delay,
        "retry_not_before": fresh["retry_not_before"],
    }


def probe_health(url: str, timeout: float = 5.0, opener=None) -> bool:
    """True when URL returns HTTP 200 and JSON ``ok`` and ``db_ok``."""
    open_url = opener or urllib.request.urlopen
    try:
        with open_url(url, timeout=timeout) as resp:
            status = getattr(resp, "status", None)
            if status is None:
                status = getattr(resp, "code", None)
            if status != 200:
                return False
            raw = resp.read()
        body = json.loads(raw.decode("utf-8"))
    except (OSError, urllib.error.URLError, ValueError, json.JSONDecodeError):
        return False
    if not isinstance(body, dict):
        return False
    return bool(body.get("ok")) and bool(body.get("db_ok"))


def write_restart_alert(logs_dir: str | Path, reason: str) -> Path:
    """Write ``logs/ALERT-bridge.md`` for a restart that did not verify."""
    path = Path(logs_dir) / ALERT_NAME
    path.parent.mkdir(parents=True, exist_ok=True)
    body = (
        "# ALERT — Agent-Bridge restart failed\n\n"
        f"**When (UTC):** {_utcnow().isoformat()}\n\n"
        "## Problem\n\n"
        f"{reason}\n\n"
        "The restart marker is kept for a bounded retry unless attempts "
        "are exhausted.\n"
        "When the bridge is healthy again, this file is renamed to "
        "`ALERT-bridge.cleared.md`.\n"
    )
    path.write_text(body, encoding="utf-8")
    return path


def clear_restart_alert(logs_dir: str | Path) -> bool:
    """Rename a live alert to ``ALERT-bridge.cleared.md`` when present."""
    logs = Path(logs_dir)
    alert = logs / ALERT_NAME
    cleared = logs / ALERT_CLEARED_NAME
    if not alert.exists():
        return False
    if cleared.exists():
        cleared.unlink()
    alert.replace(cleared)
    return True


def kill_intent_path(logs_dir: str | Path) -> Path:
    return Path(logs_dir) / KILL_INTENT_NAME


def _parse_utc(text: object) -> datetime | None:
    if not isinstance(text, str) or not text.strip():
        return None
    raw = text.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def write_kill_intent(
    logs_dir: str | Path,
    pid: int,
    root_pid: int,
    reason: str,
    *,
    now: datetime | None = None,
) -> dict:
    """Write ``logs/kill-intent.json`` before a watchdog taskkill."""
    if reason not in KILL_INTENT_REASONS:
        raise ValueError(
            "kill reason must be one of " + ", ".join(sorted(KILL_INTENT_REASONS))
        )
    listen = int(pid)
    root = int(root_pid)
    if listen <= 0 or root <= 0:
        raise ValueError("pid and root_pid must be positive")
    when = now or datetime.now(timezone.utc)
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    payload = {
        "pid": listen,
        "root_pid": root,
        "reason": reason,
        "utc": when.astimezone(timezone.utc).isoformat(),
    }
    _atomic_write(kill_intent_path(logs_dir), payload)
    return payload


def consume_kill_intent(
    logs_dir: str | Path,
    pid: int,
    *,
    max_age_s: float = KILL_INTENT_MAX_AGE_S,
    now: datetime | None = None,
) -> dict | None:
    """Return a fresh intent that names ``pid`` and delete it.

    Matches the listen ``pid`` or the taskkill ``root_pid``. A different pid,
    a missing file, or an age of 60s or more leaves the file in place.
    """
    path = kill_intent_path(logs_dir)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    reason = payload.get("reason")
    if reason not in KILL_INTENT_REASONS:
        return None
    try:
        exited = int(pid)
        intent_pid = int(payload.get("pid"))
        intent_root = int(payload.get("root_pid"))
    except (TypeError, ValueError):
        return None
    if exited <= 0 or (exited != intent_pid and exited != intent_root):
        return None
    when = _parse_utc(payload.get("utc"))
    if when is None:
        return None
    now_dt = now or datetime.now(timezone.utc)
    if now_dt.tzinfo is None:
        now_dt = now_dt.replace(tzinfo=timezone.utc)
    age = (now_dt.astimezone(timezone.utc) - when).total_seconds()
    if age < 0 or age >= max_age_s:
        return None
    try:
        path.unlink()
    except OSError:
        return None
    return payload


def kill_attribution(
    logs_dir: str | Path,
    pid: int,
    *,
    max_age_s: float = KILL_INTENT_MAX_AGE_S,
    now: datetime | None = None,
) -> str:
    """Line suffix for ``agent-bridge exited code=N``."""
    payload = consume_kill_intent(
        logs_dir, pid, max_age_s=max_age_s, now=now
    )
    if payload is None:
        return "killed_by=unknown"
    return f"killed_by=watchdog reason={payload['reason']}"


def dead_port_recheck_next(*, listening: bool, health_ok: bool) -> str:
    """Next step after the 5s dead-port re-check.

    ``ok`` means ``/health`` recovered. ``recycle`` means the port is still
    closed. ``reprobe`` means the port is listening but ``/health`` is still
    down, so the caller runs the stalled-bridge loop (2 x ~10s).
    """
    if health_ok:
        return "ok"
    if listening:
        return "reprobe"
    return "recycle"


def prune_watchdog_snaps(logs_dir: str | Path, keep: int = 50) -> int:
    """Delete older ``watchdog-snap-*.txt`` files. Keep the newest ``keep``."""
    logs = Path(logs_dir)
    files = [item for item in logs.glob("watchdog-snap-*.txt") if item.is_file()]
    files.sort(key=lambda item: (item.stat().st_mtime, item.name))
    keep_n = max(0, int(keep))
    if len(files) <= keep_n:
        return 0
    extra = files[: len(files) - keep_n]
    removed = 0
    for old in extra:
        try:
            old.unlink()
            removed += 1
        except OSError:
            continue
    return removed


def _load_payload_file(path: str) -> dict | None:
    try:
        raw = Path(path).read_text(encoding="utf-8-sig")
        payload = json.loads(raw)
    except (OSError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    return payload


def _health_arg(text: str) -> bool | None:
    value = (text or "").strip().lower()
    if value in {"skip", "none", ""}:
        return None
    if value in {"1", "true", "yes"}:
        return True
    return False


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="agent_bridge.restartctl",
        description="Restart-request marker for host-mediated bridge recycle.",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_req = sub.add_parser("request", help="write a restart-request marker")
    p_req.add_argument("--logs-dir", default="logs")
    p_req.add_argument("--requester", default="predefined-action")
    p_con = sub.add_parser(
        "consume", help="consume a ready marker once (exit 0) else exit 1"
    )
    p_con.add_argument("--logs-dir", default="logs")
    p_con.add_argument("--max-age", type=float, default=DEFAULT_MAX_AGE_S)
    p_con.add_argument("--min-age", type=float, default=DEFAULT_MIN_AGE_S)
    p_wait = sub.add_parser(
        "wait-consume",
        help="wait until min-age, then consume once (exit 0) else exit 1",
    )
    p_wait.add_argument("--logs-dir", default="logs")
    p_wait.add_argument("--max-age", type=float, default=DEFAULT_MAX_AGE_S)
    p_wait.add_argument("--min-age", type=float, default=DEFAULT_MIN_AGE_S)
    p_verdict = sub.add_parser(
        "verdict",
        help="exit 0 only when listen PIDs changed and health is ok",
    )
    p_verdict.add_argument("--old-pids", default="")
    p_verdict.add_argument("--new-pids", default="")
    p_verdict.add_argument("--health-ok", choices=("0", "1"), required=True)
    p_svc = sub.add_parser(
        "service-verdict",
        help="exit 0 only when a systemd restart produced a new process",
    )
    p_svc.add_argument("--unit-type", default="simple")
    p_svc.add_argument("--old-main-pid", type=int, default=0)
    p_svc.add_argument("--new-main-pid", type=int, default=0)
    p_svc.add_argument("--old-invocation", default="")
    p_svc.add_argument("--new-invocation", default="")
    p_svc.add_argument("--health", default="skip")
    p_svc.add_argument("--restart-rc", type=int, default=0)
    p_tree = sub.add_parser(
        "tree-root",
        help="print the PID to taskkill /T /F from a leaf-first chain JSON",
    )
    p_tree.add_argument("--chain-file", required=True)
    p_defer = sub.add_parser(
        "defer",
        help="rewrite a consumed marker for a bounded retry (exit 2 if spent)",
    )
    p_defer.add_argument("--logs-dir", default="logs")
    p_defer.add_argument("--payload-file", required=True)
    p_defer.add_argument("--max-attempts", type=int, default=DEFAULT_MAX_ATTEMPTS)
    p_alert = sub.add_parser("write-alert", help="write ALERT-bridge.md")
    p_alert.add_argument("--logs-dir", default="logs")
    p_alert.add_argument("--reason", required=True)
    p_clear = sub.add_parser(
        "clear-alert", help="rename ALERT-bridge.md to ALERT-bridge.cleared.md"
    )
    p_clear.add_argument("--logs-dir", default="logs")
    p_health = sub.add_parser(
        "health", help="exit 0 when URL JSON ok and db_ok are true"
    )
    p_health.add_argument("--url", required=True)
    p_health.add_argument("--timeout", type=float, default=5.0)
    p_kill = sub.add_parser(
        "kill-intent", help="write logs/kill-intent.json before taskkill"
    )
    p_kill.add_argument("--logs-dir", default="logs")
    p_kill.add_argument("--pid", type=int, required=True)
    p_kill.add_argument("--root-pid", type=int, required=True)
    p_kill.add_argument("--reason", required=True)
    p_take = sub.add_parser(
        "take-kill",
        help="print killed_by= for a pid and consume a fresh matching intent",
    )
    p_take.add_argument("--logs-dir", default="logs")
    p_take.add_argument("--pid", type=int, required=True)
    p_dead = sub.add_parser(
        "dead-port-next",
        help="print ok, recycle, or reprobe after the 5s dead-port re-check",
    )
    p_dead.add_argument("--listening", choices=("0", "1"), required=True)
    p_dead.add_argument("--health-ok", choices=("0", "1"), required=True)
    p_prune = sub.add_parser(
        "prune-snaps", help="keep the newest N watchdog-snap-*.txt files"
    )
    p_prune.add_argument("--logs-dir", default="logs")
    p_prune.add_argument("--keep", type=int, default=50)
    args = parser.parse_args(argv)

    if args.cmd == "request":
        payload = write_request(args.logs_dir, args.requester)
        # Friendly line for the phone action panel; machine details after.
        print(REQUESTED_REPLY)
        print(json.dumps(payload))
        return 0

    if args.cmd == "verdict":
        ok = requested_restart_verified(
            args.old_pids, args.new_pids, args.health_ok == "1"
        )
        print("restarted" if ok else "failed")
        return 0 if ok else 1

    if args.cmd == "service-verdict":
        ok = service_restart_verified(
            unit_type=args.unit_type,
            old_main_pid=args.old_main_pid,
            new_main_pid=args.new_main_pid,
            old_invocation=args.old_invocation,
            new_invocation=args.new_invocation,
            health_ok=_health_arg(args.health),
            restart_rc=args.restart_rc,
        )
        print("restarted" if ok else "failed")
        return 0 if ok else 1

    if args.cmd == "tree-root":
        loaded = _load_payload_file(args.chain_file)
        raw_chain: object
        if loaded is None:
            try:
                raw_chain = json.loads(
                    Path(args.chain_file).read_text(encoding="utf-8-sig")
                )
            except (OSError, ValueError) as exc:
                print(f"tree-root: {exc}", file=sys.stderr)
                return 1
        else:
            raw_chain = loaded
        if isinstance(raw_chain, dict):
            chain = [raw_chain]
        elif isinstance(raw_chain, list):
            chain = raw_chain
        else:
            print("tree-root: chain must be a list", file=sys.stderr)
            return 1
        try:
            print(select_bridge_tree_root(chain))
        except (KeyError, TypeError, ValueError) as exc:
            print(f"tree-root: {exc}", file=sys.stderr)
            return 1
        return 0

    if args.cmd == "defer":
        payload = _load_payload_file(args.payload_file)
        if payload is None:
            print("defer: bad payload", file=sys.stderr)
            return 1
        result = defer_restart(
            args.logs_dir, payload, max_attempts=args.max_attempts
        )
        print(json.dumps(result))
        if result.get("error"):
            return 1
        if result.get("exhausted"):
            return 2
        return 0

    if args.cmd == "write-alert":
        write_restart_alert(args.logs_dir, args.reason)
        return 0

    if args.cmd == "clear-alert":
        clear_restart_alert(args.logs_dir)
        return 0

    if args.cmd == "health":
        return 0 if probe_health(args.url, timeout=args.timeout) else 1

    if args.cmd == "kill-intent":
        try:
            payload = write_kill_intent(
                args.logs_dir, args.pid, args.root_pid, args.reason
            )
        except ValueError as exc:
            print(f"kill-intent: {exc}", file=sys.stderr)
            return 1
        print(json.dumps(payload))
        return 0

    if args.cmd == "take-kill":
        print(kill_attribution(args.logs_dir, args.pid))
        return 0

    if args.cmd == "dead-port-next":
        print(
            dead_port_recheck_next(
                listening=args.listening == "1",
                health_ok=args.health_ok == "1",
            )
        )
        return 0

    if args.cmd == "prune-snaps":
        print(prune_watchdog_snaps(args.logs_dir, keep=args.keep))
        return 0

    if args.cmd == "wait-consume":
        payload = wait_consume_request(
            args.logs_dir, max_age_s=args.max_age, min_age_s=args.min_age
        )
    else:
        payload = consume_request(
            args.logs_dir, args.max_age, min_age_s=args.min_age
        )
    if payload is None:
        return 1
    print(json.dumps(payload))
    return 0


if __name__ == "__main__":
    sys.exit(main())
