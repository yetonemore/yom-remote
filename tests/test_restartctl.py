"""Restart-request marker semantics (BL-067) — hermetic, no process kills.

The watchdog side (deploy/Watch-AgentBridge.ps1) consumes through the same
`consume` CLI these tests exercise, so consume-once and the age guard are
verified here without ever touching a live bridge.
"""

from __future__ import annotations

import json
import shutil
from datetime import datetime, timedelta, timezone

import pytest

from agent_bridge import restartctl


def test_request_writes_marker(tmp_path):
    payload = restartctl.write_request(tmp_path, requester="test-suite")
    path = restartctl.marker_path(tmp_path)
    assert path.exists()
    on_disk = json.loads(path.read_text(encoding="utf-8"))
    assert on_disk == payload
    assert payload["requester"] == "test-suite"
    assert payload["version"] == 2
    assert payload["requested_at"]
    assert payload["not_before"]


def test_consume_once(tmp_path):
    """The marker is consumed exactly once — a replay must not restart."""
    restartctl.write_request(tmp_path)
    first = restartctl.consume_request(tmp_path, min_age_s=0)
    assert first is not None
    assert not restartctl.marker_path(tmp_path).exists()
    # Second consumer (or a replayed tick) sees nothing.
    assert restartctl.consume_request(tmp_path, min_age_s=0) is None


def test_consume_removes_before_returning(tmp_path):
    """Delete-before-act: even if the caller crashes, no replay is possible."""
    restartctl.write_request(tmp_path)
    restartctl.consume_request(tmp_path, min_age_s=0)
    assert not restartctl.marker_path(tmp_path).exists()


def test_stale_marker_dropped(tmp_path):
    """A marker older than max_age must never cause a restart."""
    payload = restartctl.write_request(tmp_path)
    # Age it past the guard by consuming "in the future".
    from datetime import datetime, timezone

    future = datetime.fromisoformat(payload["requested_at"]) + timedelta(
        seconds=restartctl.DEFAULT_MAX_AGE_S + 60
    )
    assert restartctl.consume_request(tmp_path, now=future) is None
    # And it is gone — a stale file must not linger to confuse later ticks.
    assert not restartctl.marker_path(tmp_path).exists()


def test_fresh_marker_within_age(tmp_path):
    payload = restartctl.write_request(tmp_path)
    from datetime import datetime

    soon = datetime.fromisoformat(payload["requested_at"]) + timedelta(
        seconds=restartctl.DEFAULT_MIN_AGE_S + 1
    )
    got = restartctl.consume_request(tmp_path, now=soon)
    assert got is not None
    assert got["requester"] == payload["requester"]


def test_malformed_marker_ignored(tmp_path):
    path = restartctl.marker_path(tmp_path)
    path.write_text("this is not json", encoding="utf-8")
    assert restartctl.consume_request(tmp_path) is None
    assert not path.exists()  # dropped, not retried forever


def test_marker_without_timestamp_ignored(tmp_path):
    path = restartctl.marker_path(tmp_path)
    path.write_text(json.dumps({"version": 1}), encoding="utf-8")
    assert restartctl.consume_request(tmp_path) is None


def test_missing_marker_is_none(tmp_path):
    assert restartctl.consume_request(tmp_path) is None


def test_cli_request_and_consume(tmp_path, capsys):
    logs = tmp_path / "logs"
    assert restartctl.main(["request", "--logs-dir", str(logs),
                            "--requester", "cli-test"]) == 0
    out = capsys.readouterr().out
    assert restartctl.REQUESTED_REPLY in out

    assert restartctl.main(
        ["consume", "--logs-dir", str(logs), "--min-age", "0"]
    ) == 0
    payload = json.loads(capsys.readouterr().out.strip())
    assert payload["requester"] == "cli-test"

    # Nothing left — the host consumer's next tick exits 1 (no restart).
    assert restartctl.main(
        ["consume", "--logs-dir", str(logs), "--min-age", "0"]
    ) == 1


def test_young_marker_is_left_in_place(tmp_path):
    """Host grace: do not consume a marker the instant it is written.

    Linux PathExists can fire before the action subprocess returns, the
    audit row is committed, and the HTTP response is delivered. The
    consumer must leave a young marker in place.
    """
    restartctl.write_request(tmp_path)
    got = restartctl.consume_request(tmp_path)
    assert got is None
    assert restartctl.marker_path(tmp_path).exists()


def test_requested_reply_is_platform_neutral():
    text = restartctl.REQUESTED_REPLY.lower()
    assert "watchdog" not in text
    assert "2 minute" not in text
    assert "restart requested" in text


def test_wait_consume_sleeps_until_ready(tmp_path):
    """wait-consume holds until min-age, then consume-once — no scheduler luck."""
    from datetime import datetime, timedelta

    payload = restartctl.write_request(tmp_path)
    clock = {"t": datetime.fromisoformat(payload["requested_at"])}
    slept = []

    def now():
        return clock["t"]

    def sleep(seconds):
        slept.append(seconds)
        clock["t"] = clock["t"] + timedelta(seconds=seconds)

    got = restartctl.wait_consume_request(
        tmp_path, min_age_s=0.4, now_fn=now, sleep_fn=sleep
    )
    assert got is not None
    assert slept
    assert sum(slept) >= 0.4
    assert not restartctl.marker_path(tmp_path).exists()
    assert restartctl.wait_consume_request(
        tmp_path, min_age_s=0.4, now_fn=now, sleep_fn=sleep
    ) is None


def test_linux_consumer_waits_before_systemctl_restart():
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    script = (root / "deploy" / "linux" / "consume-restart-request.sh").read_text(
        encoding="utf-8"
    )
    body = "\n".join(
        ln for ln in script.splitlines() if not ln.lstrip().startswith("#")
    )
    wait_at = body.find("wait-consume")
    restart_at = body.find("systemctl restart")
    assert wait_at != -1
    assert restart_at != -1
    assert wait_at < restart_at
    assert "sudo" not in body


def test_linux_timer_backup_exists():
    from pathlib import Path

    timer = Path(__file__).resolve().parents[1] / "deploy" / "linux" / "agent-bridge-restart.timer"
    text = timer.read_text(encoding="utf-8")
    assert "agent-bridge-restart.service" in text
    assert "OnUnitInactiveSec" in text


def _repo_text(relative: str) -> str:
    from pathlib import Path

    return (Path(__file__).resolve().parents[1] / relative).read_text(encoding="utf-8")


def _strip_hash_comments(script: str) -> str:
    return "\n".join(
        ln for ln in script.splitlines() if not ln.lstrip().startswith("#")
    )


def test_restart_verified_rejects_same_listen_pid():
    """Workstation 2026-10-10: /health ok on PID 5604 is not a restart."""
    assert restartctl.requested_restart_verified([5604], [5604], True) is False
    assert restartctl.requested_restart_verified("5604", "5604", True) is False
    assert restartctl.requested_restart_verified([5604], [5604, 9999], True) is False
    assert restartctl.requested_restart_verified([5604], [], True) is False
    assert restartctl.requested_restart_verified([5604], [9999], False) is False


def test_restart_verified_accepts_new_pid_and_health():
    assert restartctl.requested_restart_verified([5604], [9999], True) is True
    assert restartctl.requested_restart_verified([], [9999], True) is True
    assert restartctl.requested_restart_verified("5604,5604", "42", True) is True


def test_verdict_cli_matches_omen_false_restart(capsys):
    assert restartctl.main(
        ["verdict", "--old-pids", "5604", "--new-pids", "5604", "--health-ok", "1"]
    ) == 1
    assert capsys.readouterr().out.strip() == "failed"
    assert restartctl.main(
        ["verdict", "--old-pids", "5604", "--new-pids", "2701", "--health-ok", "1"]
    ) == 0
    assert capsys.readouterr().out.strip() == "restarted"


def test_service_restart_verified_requires_a_new_process():
    same = dict(
        unit_type="simple",
        old_main_pid=5604,
        new_main_pid=5604,
        old_invocation="old",
        new_invocation="new",
        health_ok=True,
    )
    assert restartctl.service_restart_verified(**same) is False
    changed = dict(same, new_main_pid=9999)
    assert restartctl.service_restart_verified(**changed) is True
    assert restartctl.service_restart_verified(**dict(changed, health_ok=False)) is False
    assert restartctl.service_restart_verified(**dict(changed, health_ok=None)) is False
    assert restartctl.service_restart_verified(**dict(changed, restart_rc=1)) is False
    assert restartctl.service_restart_verified(
        unit_type="oneshot",
        old_main_pid=0,
        new_main_pid=0,
        old_invocation="",
        new_invocation="inv-2",
        health_ok=None,
    ) is True
    assert restartctl.service_restart_verified(
        unit_type="oneshot",
        old_main_pid=0,
        new_main_pid=0,
        old_invocation="inv-2",
        new_invocation="inv-2",
        health_ok=None,
    ) is False


def test_bridge_tree_root_is_the_cmd_launcher_not_the_listen_pid():
    """Workstation both-mode tree: cmd → agent-bridge.exe → python → python (port)."""
    chain = [
        {"pid": 5604, "name": "python.exe", "cmdline": r"C:\py\python.exe"},
        {"pid": 6860, "name": "python.exe", "cmdline": r"C:\py\python.exe"},
        {"pid": 2700, "name": "agent-bridge.exe", "cmdline": "agent-bridge.exe both"},
        {
            "pid": 4000,
            "name": "cmd.exe",
            "cmdline": r'cmd.exe /c "C:\agent-bridge\.venv\Scripts\agent-bridge.exe" both',
        },
        {
            "pid": 1000,
            "name": "powershell.exe",
            "cmdline": r"powershell -File Start-AgentBridge.ps1",
        },
    ]
    assert restartctl.select_bridge_tree_root(chain) == 4000


def test_bridge_tree_root_skips_conhost_and_stops_before_powershell():
    chain = [
        {"pid": 5604, "name": "python.exe", "cmdline": ""},
        {"pid": 2700, "name": "agent-bridge.exe", "cmdline": ""},
        {"pid": 9, "name": "conhost.exe", "cmdline": ""},
        {"pid": 4000, "name": "cmd.exe", "cmdline": "cmd.exe /c agent-bridge.exe serve"},
        {"pid": 1000, "name": "powershell.exe", "cmdline": "watchdog must not die"},
    ]
    assert restartctl.select_bridge_tree_root(chain) == 4000
    no_cmd_line = [
        {"pid": 5604, "name": "python.exe", "cmdline": ""},
        {"pid": 2700, "name": "agent-bridge.exe", "cmdline": ""},
        {"pid": 4000, "name": "cmd.exe", "cmdline": ""},
    ]
    assert restartctl.select_bridge_tree_root(no_cmd_line) == 2700
    unrelated = [
        {"pid": 5, "name": "python.exe", "cmdline": ""},
        {"pid": 6, "name": "cmd.exe", "cmdline": "cmd.exe /c something-else"},
    ]
    assert restartctl.select_bridge_tree_root(unrelated) == 5


def test_tree_root_cli_reads_chain_file(tmp_path, capsys):
    chain = tmp_path / "chain.json"
    chain.write_text(
        '[{"pid": 5604, "name": "python.exe", "cmdline": ""},'
        ' {"pid": 2700, "name": "agent-bridge.exe", "cmdline": ""},'
        ' {"pid": 4000, "name": "cmd.exe", "cmdline": "agent-bridge.exe both"}]',
        encoding="utf-8",
    )
    assert restartctl.main(["tree-root", "--chain-file", str(chain)]) == 0
    assert capsys.readouterr().out.strip() == "4000"


def test_tree_root_blank_cmdline_selects_agent_bridge_by_name():
    """Laptop WMI leaves CommandLine blank. The root is agent-bridge.exe, not cmd."""
    chain = [
        {"pid": 38792, "name": "python.exe", "cmdline": ""},
        {"pid": 36940, "name": "python.exe", "cmdline": ""},
        {"pid": 35968, "name": "agent-bridge.exe", "cmdline": ""},
        {"pid": 46360, "name": "cmd.exe", "cmdline": ""},
        {"pid": 40144, "name": "pwsh.exe", "cmdline": ""},
        {"pid": 111, "name": "wscript.exe", "cmdline": ""},
    ]
    root = restartctl.select_bridge_tree_root(chain)
    assert root == 35968
    assert root not in {46360, 40144, 111}


def test_tree_root_unwraps_one_extra_list_from_powershell():
    """return ,$chain plus ConvertTo-Json -InputObject @($chain) nests once."""
    inner = [
        {"pid": 38792, "name": "python.exe", "cmdline": ""},
        {"pid": 35968, "name": "agent-bridge.exe", "cmdline": ""},
        {"pid": 46360, "name": "cmd.exe", "cmdline": ""},
        {"pid": 40144, "name": "pwsh.exe", "cmdline": ""},
        {"pid": 111, "name": "wscript.exe", "cmdline": ""},
    ]
    assert restartctl.select_bridge_tree_root([inner]) == 35968
    named_cmd = [
        {"pid": 5604, "name": "python.exe", "cmdline": ""},
        {"pid": 2700, "name": "agent-bridge.exe", "cmdline": ""},
        {
            "pid": 4000,
            "name": "cmd.exe",
            "cmdline": "cmd.exe /c agent-bridge.exe serve",
        },
        {"pid": 1000, "name": "powershell.exe", "cmdline": ""},
    ]
    assert restartctl.select_bridge_tree_root([named_cmd]) == 4000


def test_tree_root_never_selects_watchdog_pwsh_or_wscript():
    chain = [
        {"pid": 50, "name": "python.exe", "cmdline": ""},
        {
            "pid": 40,
            "name": "pwsh.exe",
            "cmdline": r"pwsh -File Watch-AgentBridge.ps1",
        },
        {
            "pid": 30,
            "name": "wscript.exe",
            "cmdline": "wscript.exe Watch-AgentBridge-Hidden.vbs",
        },
    ]
    assert restartctl.select_bridge_tree_root(chain) == 50
    named = [
        {"pid": 7, "name": "agent-bridge.exe", "cmdline": ""},
        {"pid": 8, "name": "watchdog.exe", "cmdline": ""},
    ]
    assert restartctl.select_bridge_tree_root(named) == 7


def test_tree_root_cli_accepts_one_extra_nesting(tmp_path, capsys):
    chain = tmp_path / "chain.json"
    chain.write_text(
        '[[{"pid": 38792, "name": "python.exe", "cmdline": ""},'
        ' {"pid": 35968, "name": "agent-bridge.exe", "cmdline": ""},'
        ' {"pid": 46360, "name": "cmd.exe", "cmdline": ""},'
        ' {"pid": 40144, "name": "pwsh.exe", "cmdline": ""}]]',
        encoding="utf-8",
    )
    assert restartctl.main(["tree-root", "--chain-file", str(chain)]) == 0
    assert capsys.readouterr().out.strip() == "35968"


def test_defer_keeps_marker_for_bounded_retry_then_stops(tmp_path):
    from datetime import datetime, timedelta

    payload = restartctl.write_request(tmp_path, requester="workstation")
    moment = datetime.fromisoformat(payload["requested_at"]) + timedelta(seconds=11)
    got = restartctl.consume_request(tmp_path, now=moment, min_age_s=10)
    assert got is not None
    assert got["attempts"] == 0
    assert not restartctl.marker_path(tmp_path).exists()

    first = restartctl.defer_restart(tmp_path, got, now=moment)
    assert first["retry"] is True
    assert first["attempts"] == 1
    assert first["backoff_s"] == 30.0
    # Still inside the backoff: do not consume, do not delete.
    assert restartctl.consume_request(
        tmp_path, now=moment + timedelta(seconds=1), min_age_s=0
    ) is None
    assert restartctl.marker_path(tmp_path).exists()

    ready = moment + timedelta(seconds=first["backoff_s"] + 1)
    got2 = restartctl.consume_request(tmp_path, now=ready, min_age_s=0)
    assert got2 is not None and got2["attempts"] == 1
    second = restartctl.defer_restart(tmp_path, got2, now=ready)
    assert second["attempts"] == 2
    assert second["backoff_s"] == 60.0

    ready3 = ready + timedelta(seconds=second["backoff_s"] + 1)
    got3 = restartctl.consume_request(tmp_path, now=ready3, min_age_s=0)
    third = restartctl.defer_restart(tmp_path, got3, now=ready3)
    assert third["retry"] is False
    assert third["exhausted"] is True
    assert third["attempts"] == 3
    assert not restartctl.marker_path(tmp_path).exists()


def test_wait_consume_sleeps_through_retry_backoff(tmp_path):
    from datetime import datetime, timedelta

    payload = restartctl.write_request(tmp_path)
    moment = datetime.fromisoformat(payload["requested_at"]) + timedelta(seconds=11)
    got = restartctl.consume_request(tmp_path, now=moment, min_age_s=10)
    deferred = restartctl.defer_restart(tmp_path, got, now=moment)
    clock = {"t": moment}
    slept: list[float] = []

    def now():
        return clock["t"]

    def sleep(seconds):
        slept.append(seconds)
        clock["t"] = clock["t"] + timedelta(seconds=seconds)

    again = restartctl.wait_consume_request(
        tmp_path, min_age_s=0, now_fn=now, sleep_fn=sleep
    )
    assert again is not None
    assert again["attempts"] == 1
    assert slept == [deferred["backoff_s"]]
    assert not restartctl.marker_path(tmp_path).exists()


def test_stale_marker_dropped_even_with_future_retry_hold(tmp_path):
    from datetime import datetime, timedelta

    payload = restartctl.write_request(tmp_path)
    moment = datetime.fromisoformat(payload["requested_at"]) + timedelta(seconds=11)
    got = restartctl.consume_request(tmp_path, now=moment, min_age_s=10)
    restartctl.defer_restart(tmp_path, got, now=moment)
    future = datetime.fromisoformat(payload["requested_at"]) + timedelta(
        seconds=restartctl.DEFAULT_MAX_AGE_S + 60
    )
    assert restartctl.consume_request(tmp_path, now=future, min_age_s=0) is None
    assert not restartctl.marker_path(tmp_path).exists()


def test_restart_alert_round_trip(tmp_path):
    path = restartctl.write_restart_alert(tmp_path, "RESTART FAILED: old_pids=5604")
    assert path.name == "ALERT-bridge.md"
    assert "5604" in path.read_text(encoding="utf-8")
    assert restartctl.clear_restart_alert(tmp_path) is True
    assert not path.exists()
    assert (tmp_path / "ALERT-bridge.cleared.md").exists()
    assert restartctl.clear_restart_alert(tmp_path) is False


def test_probe_health_requires_ok_and_db_ok():
    class Resp:
        def __init__(self, body: bytes, status: int = 200):
            self.status = status
            self._body = body

        def read(self):
            return self._body

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def opener(url, timeout=5):
        assert url == "http://127.0.0.1:8765/health"
        return Resp(b'{"ok": true, "db_ok": true}')

    assert restartctl.probe_health("http://127.0.0.1:8765/health", opener=opener)

    def sick(url, timeout=5):
        return Resp(b'{"ok": true, "db_ok": false}')

    assert restartctl.probe_health("http://127.0.0.1:8765/health", opener=sick) is False


def test_watchdog_kills_launcher_tree_and_gates_restarted_log():
    text = _repo_text("deploy/Watch-AgentBridge.ps1")
    assert "Stop-Process" not in text
    assert "taskkill.exe /PID $RootPid /T /F" in text
    verdict = text.find("agent_bridge.restartctl verdict")
    restarted = text.find('Write-WatchLog "RESTARTED by request')
    failed = text.find('$reason = "RESTART FAILED:')
    healthy = text.find('Write-WatchLog "OK healthy')
    defer = text.find("agent_bridge.restartctl defer")
    assert -1 not in (verdict, restarted, failed, healthy, defer)
    assert verdict < restarted < failed < healthy
    assert "Write-Alert -Reason $reason" in text
    assert "exit 1" in text[failed:healthy]


def test_watchdog_writes_a_flat_chain_logs_stderr_reprobes_and_snaps():
    """I-18: nested JSON, discarded stderr, and a single 5s miss killed the bridge."""
    text = _repo_text("deploy/Watch-AgentBridge.ps1")
    assert "return ,$chain" not in text
    assert "ConvertTo-Json -InputObject @($chain)" not in text
    assert "function ConvertTo-FlatChainJson" in text
    assert "restartctl tree-root stderr" in text
    assert "watchdog-snap-" in text
    assert "connection refused" in text
    assert "re-probe up to 2 more times" in text
    assert "Start-Sleep -Seconds 5" in text
    snap = text.find("watchdog-snap-")
    kill = text.find("taskkill.exe /PID $RootPid /T /F")
    requested = text.find("RESTART REQUESTED by")
    reprobe = text.find("re-probe up to 2 more times")
    unhealthy = text.find('Write-WatchLog "UNHEALTHY:')
    assert -1 not in (snap, kill, requested, reprobe, unhealthy)
    assert snap < kill
    assert requested < reprobe < unhealthy


def _powershell_exe() -> str | None:
    """First of powershell, pwsh. None when Server/Linux has neither."""
    for name in ("powershell", "pwsh"):
        found = shutil.which(name)
        if found:
            return found
    return None


def _require_powershell() -> str:
    shell = _powershell_exe()
    if shell is None:
        pytest.skip("neither powershell nor pwsh is on PATH")
    return shell


def _parse_ps1(relative: str) -> None:
    """Parser.ParseFile must accept the script. Skip when no PowerShell host."""
    import os
    import subprocess
    from pathlib import Path

    shell = _require_powershell()
    script = Path(__file__).resolve().parents[1] / relative
    runner = (
        "$errs = $null; $tok = $null; "
        "[void][System.Management.Automation.Language.Parser]::ParseFile("
        "$env:WATCH_SCRIPT, [ref]$tok, [ref]$errs); "
        "if ($errs -and @($errs).Count -gt 0) { "
        "$errs | ForEach-Object { Write-Output $_.ToString() }; exit 1 }; exit 0"
    )
    env = os.environ.copy()
    env["WATCH_SCRIPT"] = str(script)
    completed = subprocess.run(
        [shell, "-NoProfile", "-Command", runner],
        capture_output=True,
        text=True,
        timeout=60,
        env=env,
        check=False,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr


def test_powershell_parse_skips_when_neither_shell_is_on_path(monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda _name: None)
    with pytest.raises(pytest.skip.Exception):
        _require_powershell()


def test_watchdog_script_parses():
    """Pester-free: the scheduled-task host must be able to parse the script."""
    _parse_ps1("deploy/Watch-AgentBridge.ps1")


def test_start_script_parses():
    """Start-AgentBridge.ps1 is the other scheduled-task script. Same skip."""
    _parse_ps1("deploy/Start-AgentBridge.ps1")


def test_linux_consumer_does_not_report_success_without_a_new_process():
    body = _strip_hash_comments(_repo_text("deploy/linux/consume-restart-request.sh"))
    wait_at = body.find("wait-consume")
    restart_at = body.find("systemctl restart")
    verdict_at = body.find("service-verdict")
    failed_at = body.find("RESTART FAILED")
    assert -1 not in (wait_at, restart_at, verdict_at, failed_at)
    assert wait_at < restart_at < verdict_at
    assert "sudo" not in body
    assert "defer" in body
    assert "write-alert" in body
    # A oneshot proof has no lasting MainPID; simple units must pass health.
    assert "oneshot" in body
    assert "/health" in body


def test_windows_scripts_are_ascii_only():
    """Windows PowerShell 5.1 reads BOM-less UTF-8 as ANSI: one em dash broke
    the watchdog's parse on Workstation/Laptop (2026-10-10). Keep deploy scripts ASCII."""
    from pathlib import Path

    deploy = Path(__file__).resolve().parents[1] / "deploy"
    for f in list(deploy.glob("*.ps1")) + list(deploy.glob("*.vbs")):
        data = f.read_bytes()
        assert all(b < 128 for b in data), f"{f.name} has non-ASCII bytes"


def _fn_body(text: str, name: str, end_name: str) -> str:
    start = text.find(f"function {name}")
    end = text.find(f"function {end_name}")
    assert start != -1 and end != -1 and start < end, name
    return text[start:end]


def test_watchdog_snaps_once_per_pass_and_prunes_to_50():
    """AG P3: one snap per recycle pass, then keep the newest 50 files."""
    text = _repo_text("deploy/Watch-AgentBridge.ps1")
    assert "$script:WatchdogSnapWritten = $false" in text
    snap = _fn_body(text, "Write-WatchdogSnap", "Invoke-TaskkillTree")
    guard = snap.find("if ($script:WatchdogSnapWritten) { return }")
    arm = snap.find("$script:WatchdogSnapWritten = $true")
    write = snap.find("[System.IO.File]::WriteAllText")
    prune = snap.find("Remove-OldWatchdogSnaps")
    assert -1 not in (guard, arm, write, prune)
    assert guard < arm < write < prune
    prune_fn = _fn_body(text, "Remove-OldWatchdogSnaps", "Write-WatchdogSnap")
    assert "prune-snaps" in prune_fn
    assert "--keep 50" in prune_fn
    assert "watchdog-snap-*.txt" in prune_fn
    # Retries still kill. They must not be the thing that writes another snap.
    wait = _fn_body(text, "Wait-PortFree", "Read-RequestedRestartRaw")
    assert "Stop-OneListenerTree" in wait
    assert "Write-WatchdogSnap" not in wait


def test_prune_watchdog_snaps_keeps_newest_50(tmp_path):
    import os

    for i in range(55):
        path = tmp_path / f"watchdog-snap-{i:04d}.txt"
        path.write_text("x", encoding="utf-8")
        stamp = 1_700_000_000 + i
        os.utime(path, (stamp, stamp))
    (tmp_path / "other.txt").write_text("keep", encoding="utf-8")
    (tmp_path / "loop-lag-0001.log").write_text("keep", encoding="utf-8")
    removed = restartctl.prune_watchdog_snaps(tmp_path, keep=50)
    left = sorted(p.name for p in tmp_path.glob("watchdog-snap-*.txt"))
    assert removed == 5
    assert left[0] == "watchdog-snap-0005.txt"
    assert left[-1] == "watchdog-snap-0054.txt"
    assert len(left) == 50
    assert (tmp_path / "other.txt").read_text(encoding="utf-8") == "keep"
    assert (tmp_path / "loop-lag-0001.log").exists()


def test_dead_port_recheck_next_action():
    assert restartctl.dead_port_recheck_next(listening=True, health_ok=False) == "reprobe"
    assert restartctl.dead_port_recheck_next(listening=False, health_ok=False) == "recycle"
    assert restartctl.dead_port_recheck_next(listening=True, health_ok=True) == "ok"
    assert restartctl.dead_port_recheck_next(listening=False, health_ok=True) == "ok"


def test_dead_port_recheck_falls_through_to_stalled_reprobe():
    """AG P3: listening + unhealthy after the 5s re-check is a stall, not a kill."""
    text = _repo_text("deploy/Watch-AgentBridge.ps1")
    fn = text[text.find("function Get-BridgeHealthForRecycle"):text.find("# --- main ---")]
    assert "return (Test-BridgeHealth)" not in fn
    sleep = fn.find("Start-Sleep -Seconds 5")
    decide = fn.find("dead-port-next")
    fall = fn.find("port listening after dead-port re-check; stalled re-probe")
    reprobe = fn.find("re-probe up to 2 more times")
    assert -1 not in (sleep, decide, fall, reprobe)
    assert sleep < decide < fall < reprobe
    assert 'if ($next -eq "reprobe")' in fn
    assert "if ($Recheck.listening) { return \"reprobe\" }" in fn


def test_write_kill_intent_schema_and_reasons(tmp_path):
    now = datetime(2026, 10, 20, 12, 0, tzinfo=timezone.utc)
    payload = restartctl.write_kill_intent(
        tmp_path, pid=4242, root_pid=1000, reason="crash-recycle", now=now
    )
    on_disk = json.loads(
        restartctl.kill_intent_path(tmp_path).read_text(encoding="utf-8")
    )
    assert on_disk == payload
    assert set(on_disk) == {"pid", "root_pid", "reason", "utc"}
    assert on_disk["pid"] == 4242
    assert on_disk["root_pid"] == 1000
    assert on_disk["reason"] == "crash-recycle"
    assert on_disk["utc"]
    for reason in ("requested", "port-held"):
        again = restartctl.write_kill_intent(
            tmp_path, pid=7, root_pid=8, reason=reason, now=now
        )
        assert again["reason"] == reason
    with pytest.raises(ValueError):
        restartctl.write_kill_intent(
            tmp_path, pid=1, root_pid=1, reason="stale listener"
        )


def test_kill_attribution_matches_pid_or_root_and_consumes(tmp_path):
    now = datetime(2026, 10, 20, 12, 0, tzinfo=timezone.utc)
    restartctl.write_kill_intent(
        tmp_path, pid=4242, root_pid=1000, reason="requested", now=now
    )
    fresh = now + timedelta(seconds=59)
    assert (
        restartctl.kill_attribution(tmp_path, 4242, now=fresh)
        == "killed_by=watchdog reason=requested"
    )
    assert not restartctl.kill_intent_path(tmp_path).exists()

    restartctl.write_kill_intent(
        tmp_path, pid=4242, root_pid=1000, reason="port-held", now=now
    )
    assert (
        restartctl.kill_attribution(tmp_path, 1000, now=fresh)
        == "killed_by=watchdog reason=port-held"
    )
    assert not restartctl.kill_intent_path(tmp_path).exists()


def test_kill_attribution_unknown_keeps_the_file(tmp_path):
    now = datetime(2026, 10, 20, 12, 0, tzinfo=timezone.utc)
    restartctl.write_kill_intent(
        tmp_path, pid=4242, root_pid=1000, reason="crash-recycle", now=now
    )
    assert restartctl.kill_attribution(tmp_path, 9999, now=now) == "killed_by=unknown"
    assert restartctl.kill_intent_path(tmp_path).exists()
    stale = now + timedelta(seconds=60)
    assert (
        restartctl.kill_attribution(tmp_path, 4242, now=stale) == "killed_by=unknown"
    )
    assert restartctl.kill_intent_path(tmp_path).exists()
    # A missing file is an unknown death (I-1), not a watchdog kill.
    restartctl.kill_intent_path(tmp_path).unlink()
    assert restartctl.kill_attribution(tmp_path, 4242, now=now) == "killed_by=unknown"


def test_kill_attribution_uses_wall_clock_when_now_omitted(tmp_path):
    restartctl.write_kill_intent(
        tmp_path, pid=5, root_pid=6, reason="crash-recycle"
    )
    assert (
        restartctl.kill_attribution(tmp_path, 5)
        == "killed_by=watchdog reason=crash-recycle"
    )
    assert not restartctl.kill_intent_path(tmp_path).exists()


def test_watchdog_writes_kill_intent_before_every_taskkill():
    text = _repo_text("deploy/Watch-AgentBridge.ps1")
    killer = _fn_body(text, "Invoke-TaskkillTree", "Stop-OneListenerTree")
    intent = killer.find("Write-KillIntent")
    kill = killer.find("taskkill.exe /PID $RootPid /T /F")
    assert intent != -1 and kill != -1 and intent < kill
    reason = _fn_body(text, "ConvertTo-KillReason", "Write-KillIntent")
    assert '"crash-recycle"' in reason
    assert '"port-held"' in reason
    assert '"requested"' in reason
    writer = _fn_body(text, "Write-KillIntent", "Invoke-TaskkillTree")
    assert "kill-intent.json" in writer
    assert "restartctl kill-intent" in writer
    start = _repo_text("deploy/Start-AgentBridge.ps1")
    assert 'Write-ServeLog "agent-bridge exited code=$exit $attr"' in start
    assert "restartctl take-kill" in start
    assert '$attr = "killed_by=unknown"' in start
