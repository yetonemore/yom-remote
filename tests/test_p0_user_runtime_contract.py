"""P0 user-runtime contract: no default turn wall + live telemetry.

Hermetic. Fake CLIs + throwaway stores only. Does not touch live :8765.
"""

from __future__ import annotations

import asyncio
import sys
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from agent_bridge.config import BridgeConfig
from agent_bridge.models import AgentProfile
from agent_bridge.runtime.lifetime import (
    wait_timeout,
    wall_seconds,
    turn_clocks,
)
from agent_bridge.runtime.registry import RuntimeRegistry
from agent_bridge.runtime.types import FailureKind
from agent_bridge.runner import AgentRunner
from agent_bridge.web.app import create_app

TESTS = Path(__file__).parent
FAKE_ACP = TESTS / "fake_acp_cli.py"
FAKE_WARM = TESTS / "fake_warm_cli.py"


@pytest.fixture(autouse=True)
def _no_startup_reap(monkeypatch):
    monkeypatch.setenv("BRIDGE_REAP_ORPHANS", "0")


def test_wall_seconds_treats_non_positive_as_disabled():
    assert wall_seconds(0) is None
    assert wall_seconds(-1) is None
    assert wall_seconds(None) is None
    assert wall_seconds(0.5) == 0.5
    assert wait_timeout(None, 0.0) is None
    with pytest.raises(asyncio.TimeoutError):
        wait_timeout(1.0, 1.0)


def test_turn_clocks_interactive_ignore_wall_and_idle():
    """Issue #25: interactive native turns have no generic kill clocks."""
    armed = turn_clocks(1800, 180)
    assert armed.wall is None
    assert armed.idle is None
    omen_legacy = turn_clocks(3600, 0)
    assert omen_legacy.wall is None
    assert omen_legacy.idle is None
    opt_in = turn_clocks(0.4, 0)
    assert opt_in.wall is None
    assert opt_in.idle is None
    both = turn_clocks(12.0, 3.0)
    assert both.wall is None
    assert both.idle is None
    none = turn_clocks(0, 0)
    assert none.wall is None
    assert none.idle is None
    from agent_bridge.runtime.lifetime import POLICY_UNATTENDED
    unattended = turn_clocks(0.4, 0, policy=POLICY_UNATTENDED)
    assert unattended.wall == 0.4
    unattended_idle = turn_clocks(12.0, 3.0, policy=POLICY_UNATTENDED)
    assert unattended_idle.wall is None
    assert unattended_idle.idle == 3.0


def test_view_exposes_latest_progress_without_opening_events():
    from agent_bridge.runtime.types import EventKind

    reg = RuntimeRegistry()
    _, sink = reg.begin("c1", run_id="r1", kind="generic", mode="headless")
    sink.note_output("PROGRESS-AAA\n")
    sink.emit(EventKind.ASSISTANT_ACTIVITY, "thinking")
    view = reg.view("c1", elapsed_s=1.2, quiet_s=0.1)
    assert view is not None
    assert "PROGRESS-AAA" in view["progress"]
    assert view["elapsed_s"] == 1.2


def _live_config(tmp_path, agents) -> BridgeConfig:
    return BridgeConfig(
        provider_mode="live",
        data_dir=str(tmp_path / "data"),
        auth_token="contract-token",
        agents=agents,
    )


def _generic(tmp_path, script: str, timeout: float = 0.0, **kw) -> AgentProfile:
    return AgentProfile(
        id="g", label="G", kind="generic", cwd=str(tmp_path),
        command=[sys.executable, "-c", script],
        timeout=timeout,
        **kw,
    )


def _wait_running(client, conv_url, timeout=5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if client.get(f"{conv_url}/turn").json()["state"] == "running":
            return
        time.sleep(0.02)
    raise AssertionError("turn never started")


def _wait_idle(client, conv_url, timeout=15.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if client.get(f"{conv_url}/turn").json()["state"] == "idle":
            return
        time.sleep(0.02)
    raise AssertionError("turn never went idle")


@pytest.mark.asyncio
async def test_headless_timeout_zero_outlives_short_interval(tmp_path):
    runner = AgentRunner(_live_config(tmp_path, []))
    profile = _generic(
        tmp_path,
        "import time; time.sleep(0.7); print('no-wall-ok')",
        timeout=0,
    )
    started = time.monotonic()
    result = await runner.run_turn(profile, "x")
    elapsed = time.monotonic() - started
    assert result.ok, result.error
    assert "no-wall-ok" in result.reply
    assert elapsed >= 0.55
    assert result.failure_class != FailureKind.HARD_CEILING.value


@pytest.mark.asyncio
async def test_interactive_positive_timeout_is_not_a_kill(tmp_path):
    runner = AgentRunner(_live_config(tmp_path, []))
    profile = _generic(
        tmp_path,
        "import time; time.sleep(0.6); print('no-wall-ok')",
        timeout=0.4,
        idle_timeout=0,
    )
    result = await runner.run_turn(profile, "x")
    assert result.ok, result.error
    assert "no-wall-ok" in result.reply
    assert result.failure_class != FailureKind.HARD_CEILING.value


@pytest.mark.asyncio
async def test_unattended_positive_timeout_still_hard_ceiling(tmp_path):
    runner = AgentRunner(_live_config(tmp_path, []))
    profile = _generic(
        tmp_path,
        "import time; time.sleep(8); print('too-late')",
        timeout=0.4,
        idle_timeout=0,
    )
    started = time.monotonic()
    result = await runner.run_turn(profile, "x", clock_policy="unattended")
    elapsed = time.monotonic() - started
    assert not result.ok
    assert result.failure_class == FailureKind.HARD_CEILING.value
    assert "Wall-clock timeout" in (result.error or "")
    assert elapsed < 3.0


@pytest.mark.asyncio
async def test_silent_alive_headless_is_not_killed(tmp_path):
    runner = AgentRunner(_live_config(tmp_path, []))
    profile = _generic(
        tmp_path,
        "import time; time.sleep(0.8); print('quiet-ok')",
        timeout=0,
        idle_timeout=0,
    )
    result = await runner.run_turn(profile, "x")
    assert result.ok, result.error
    assert "quiet-ok" in result.reply
    assert "stalled" not in (result.error or "").lower()
    assert result.failure_class != FailureKind.HARD_CEILING.value


@pytest.mark.asyncio
async def test_stream_json_warm_timeout_zero_has_no_wall(tmp_path, monkeypatch):
    from agent_bridge import warm as warm_mod
    from agent_bridge.warm import WarmSessionManager

    def _args(profile, sid):
        return [sys.executable, str(FAKE_WARM), "sleep"], sid or "fresh-sid"

    monkeypatch.setattr(warm_mod, "build_warm_args", _args)
    mgr = WarmSessionManager(_live_config(tmp_path, []))
    profile = AgentProfile(
        id="claude", label="Claude", kind="claude",
        cwd=str(tmp_path), warm=True, timeout=0, idle_timeout=0,
    )
    try:
        turn = asyncio.create_task(mgr.run_turn("c1", profile, "hello", ""))
        for _ in range(80):
            await asyncio.sleep(0.05)
            sess = mgr.sessions.get("c1")
            if sess and getattr(sess, "busy", False):
                break
        await asyncio.sleep(0.45)
        assert mgr.is_warm("c1")
        sess = mgr.sessions.get("c1")
        assert sess is not None and getattr(sess, "busy", False)
        assert await mgr.cancel("c1")
        result = await turn
        assert result.failure_class != FailureKind.HARD_CEILING.value
        assert "stalled" not in (result.error or "").lower()
    finally:
        await mgr.close_all()


@pytest.mark.asyncio
async def test_acp_warm_timeout_zero_has_no_wall(tmp_path, monkeypatch):
    from agent_bridge import acp_warm as acp_mod
    from agent_bridge.warm import WarmSessionManager

    def _args(profile):
        return [sys.executable, str(FAKE_ACP), "sleep"]

    monkeypatch.setattr(acp_mod, "build_acp_args", _args)
    mgr = WarmSessionManager(_live_config(tmp_path, []))
    profile = AgentProfile(
        id="grok", label="Grok", kind="grok",
        cwd=str(tmp_path), warm=True, timeout=0, idle_timeout=0,
    )
    try:
        turn = asyncio.create_task(mgr.run_turn("c1", profile, "hello", ""))
        for _ in range(80):
            await asyncio.sleep(0.05)
            sess = mgr.sessions.get("c1")
            if sess and getattr(sess, "busy", False):
                break
        await asyncio.sleep(0.45)
        assert mgr.is_warm("c1")
        sess = mgr.sessions.get("c1")
        assert sess is not None and getattr(sess, "busy", False)
        assert await mgr.cancel("c1")
        result = await turn
        assert result.failure_class != FailureKind.HARD_CEILING.value
        assert "stalled" not in (result.error or "").lower()
    finally:
        await mgr.close_all()


def test_manual_stop_terminates_no_wall_turn(tmp_path):
    config = _live_config(tmp_path, [
        _generic(tmp_path, "import time; time.sleep(12); print('NO_WALL_SHOULD_NOT_APPEAR')", timeout=0),
    ])
    with TestClient(create_app(config, skip_auth=True)) as client:
        r = client.post("/new", data={"agent_id": "g"}, follow_redirects=False)
        conv_url = r.headers["location"]
        client.post(f"{conv_url}/send", data={"text": "go"},
                    headers={"HX-Request": "true"})
        _wait_running(client, conv_url)
        turn = client.get(f"{conv_url}/turn").json()
        gen = turn["generation"]
        run_id = (turn.get("turn") or {}).get("run_id") or ""
        ok = client.post(
            f"{conv_url}/stop?generation={gen}&run_id={run_id}"
        ).json()
        assert ok["accepted"] is True
        _wait_idle(client, conv_url)
        page = client.get(conv_url).text
        assert "NO_WALL_SHOULD_NOT_APPEAR" not in page


def test_headless_live_progress_visible_before_completion(tmp_path):
    release = tmp_path / "finish-progress"
    script = (
        "from pathlib import Path\n"
        "import time\n"
        f"release = Path({str(release)!r})\n"
        "print('PROGRESS-AAA', flush=True)\n"
        "deadline = time.monotonic() + 15\n"
        "while not release.exists() and time.monotonic() < deadline:\n"
        "    time.sleep(0.01)\n"
        "print('done', flush=True)\n"
    )
    config = _live_config(tmp_path, [_generic(tmp_path, script, timeout=0)])
    with TestClient(create_app(config, skip_auth=True)) as client:
        r = client.post("/new", data={"agent_id": "g"}, follow_redirects=False)
        conv_url = r.headers["location"]
        client.post(f"{conv_url}/send", data={"text": "go"},
                    headers={"HX-Request": "true"})
        _wait_running(client, conv_url)
        seen = False
        try:
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                turn = client.get(f"{conv_url}/turn").json()
                view = turn.get("turn") or {}
                blob = " ".join([
                    str(view.get("progress") or ""),
                    str(view.get("summary") or ""),
                    " ".join((view.get("tail") or {}).get("lines") or []),
                ])
                poll = client.get(f"{conv_url}/new?after_id=0").text
                if "PROGRESS-AAA" in blob or "PROGRESS-AAA" in poll:
                    seen = True
                    assert turn["state"] == "running"
                    assert "turn-progress-line" in poll or "PROGRESS-AAA" in poll
                    break
                time.sleep(0.05)
            assert seen, "live progress never appeared before completion"
        finally:
            release.touch()
        _wait_idle(client, conv_url)


def test_disconnect_reconnect_recovers_run_and_tail(tmp_path):
    script = (
        "import sys, time\n"
        "print('REPLAY-TAIL', flush=True)\n"
        "time.sleep(1.4)\n"
        "print('done', flush=True)\n"
    )
    config = _live_config(tmp_path, [_generic(tmp_path, script, timeout=0)])
    with TestClient(create_app(config, skip_auth=True)) as client:
        r = client.post("/new", data={"agent_id": "g"}, follow_redirects=False)
        conv_url = r.headers["location"]
        conv_id = conv_url.rstrip("/").split("/")[-1]
        client.post(f"{conv_url}/send", data={"text": "go"},
                    headers={"HX-Request": "true"})
        _wait_running(client, conv_url)
        first = client.get(f"{conv_url}/turn").json()
        run_id = (first.get("turn") or {}).get("run_id") or ""
        assert run_id
        # Phone reload / reconnect path.
        page = client.get(conv_url).text
        assert "working" in page.lower() or "alive" in page.lower() or "Starting" in page
        replay = client.get(f"{conv_url}/runtime").json()
        assert replay.get("run") is not None
        assert replay["run"]["run_id"] == run_id
        deadline = time.monotonic() + 1.2
        recovered = False
        while time.monotonic() < deadline:
            replay = client.get(f"{conv_url}/runtime").json()
            tail_lines = (replay.get("tail") or {}).get("lines") or []
            progress = (client.get(f"{conv_url}/turn").json().get("turn") or {}).get(
                "progress"
            ) or ""
            if any("REPLAY-TAIL" in str(x) for x in tail_lines) or "REPLAY-TAIL" in progress:
                recovered = True
                break
            time.sleep(0.05)
        assert recovered, replay
        _wait_idle(client, conv_url)
