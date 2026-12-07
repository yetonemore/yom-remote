"""Orphan CLI reaper (BL-064) — hermetic: synthetic snapshots, no kills.

The selection logic is pure; `reap_orphan_clis` accepts an injected snapshot
and the kill path is monkeypatched, so nothing in this file can touch a
real process.
"""

from __future__ import annotations

from agent_bridge import reaper
from agent_bridge.reaper import ProcInfo

OWN = 1000  # the "current bridge" pid for these snapshots


def _proc(pid, ppid, age, name="grok.exe", cmd=""):
    return ProcInfo(pid=pid, ppid=ppid, age_s=age, name=name, cmdline=cmd)


def test_live_startup_under_pytest_does_not_reap(config, monkeypatch):
    """I-14: a live TestClient must not start the orphan reaper."""
    monkeypatch.setenv("BRIDGE_REAP_ORPHANS", "1")
    called = []
    monkeypatch.setattr(
        reaper, "reap_orphan_clis",
        lambda *args, **kwargs: called.append(True) or [],
    )
    config.provider_mode = "live"
    from fastapi.testclient import TestClient
    from agent_bridge.web.app import create_app

    with TestClient(create_app(config, skip_auth=True)):
        pass
    assert called == []


def test_orphan_with_dead_parent_is_reaped():
    """The canonical offender: yesterday's grok whose bridge parent died."""
    snapshot = [
        _proc(OWN, 500, 3600, name="python.exe"),          # current bridge
        _proc(9999, 4242, 86400, cmd="grok agent --always-approve stdio"),
        # pid 4242 absent from the snapshot = dead parent
    ]
    victims = reaper.select_reapable(snapshot, OWN)
    assert [v.pid for v in victims] == [9999]


def test_own_children_are_never_reaped():
    """This instance's warm sessions are parented by the bridge: untouchable,
    however old the snapshot claims they are."""
    snapshot = [
        _proc(OWN, 500, 3600, name="python.exe"),
        _proc(2001, OWN, 7200, cmd="grok agent --always-approve stdio"),
        # grandchild (node worker under our grok) — also ours
        _proc(2002, 2001, 7200, name="node.exe",
              cmd="node .../chrome-devtools-mcp"),
    ]
    assert reaper.select_reapable(snapshot, OWN) == []


def test_young_processes_are_spared():
    """Age guard: a fresh CLI (startup race, or a user's new TUI) survives."""
    snapshot = [
        _proc(OWN, 500, 60, name="python.exe"),
        _proc(3001, 4242, 30),  # dead parent but too young
    ]
    assert reaper.select_reapable(snapshot, OWN) == []


def test_live_parent_means_user_session():
    """A grok parented by a living shell is somebody's TUI — not ours."""
    snapshot = [
        _proc(OWN, 500, 3600, name="python.exe"),
        _proc(600, 500, 99999, name="pwsh.exe"),            # alive parent
        _proc(4001, 600, 86400, cmd="grok"),                # user's TUI
    ]
    assert reaper.select_reapable(snapshot, OWN) == []


def test_node_only_reaped_for_known_mcp():
    """node.exe is too broad on its own; only known MCP subtrees qualify."""
    snapshot = [
        _proc(OWN, 500, 3600, name="python.exe"),
        _proc(5001, 4242, 86400, name="node.exe",
              cmd="npx chrome-devtools-mcp"),               # reap
        _proc(5002, 4242, 86400, name="node.exe",
              cmd="node server.js"),                        # spare
    ]
    victims = reaper.select_reapable(snapshot, OWN)
    assert [v.pid for v in victims] == [5001]


def test_unrelated_images_ignored():
    snapshot = [
        _proc(OWN, 500, 3600, name="python.exe"),
        _proc(7001, 4242, 86400, name="claude.exe"),
        _proc(7002, 4242, 86400, name="chrome.exe"),
    ]
    assert reaper.select_reapable(snapshot, OWN) == []


def test_reap_orphan_clis_kills_only_victims(monkeypatch):
    killed: list[int] = []
    monkeypatch.setattr(
        reaper.procs, "kill_pid_tree", lambda pid: killed.append(pid)
    )
    snapshot = [
        _proc(OWN, 500, 3600, name="python.exe"),
        _proc(9999, 4242, 86400, cmd="grok agent"),
        _proc(2001, OWN, 86400, cmd="grok agent"),  # ours — spare
    ]
    reaped = reaper.reap_orphan_clis(own_pid=OWN, snapshot=snapshot)
    assert reaped == [9999]
    assert killed == [9999]


def test_kill_pid_tree_rejects_garbage(monkeypatch):
    """No pid, no kill — the taskkill footgun guard."""
    from agent_bridge import procs

    calls: list[int] = []
    monkeypatch.setattr(procs, "_spawn_taskkill", lambda pid: calls.append(pid))
    procs.kill_pid_tree(0)
    procs.kill_pid_tree(-5)
    procs.kill_pid_tree("nope")  # type: ignore[arg-type]
    assert calls == []
