"""Issue #25 — interactive native turns are not killed by elapsed time.

Hermetic. Fake CLIs only. Compressed clocks stand in for the old 180s idle
and 30-minute wall: a silent-then-healthy turn must outlive the idle window
and complete; Stop, process exit, and unattended leases stay separate.
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from agent_bridge.config import BridgeConfig
from agent_bridge.models import AgentProfile
from agent_bridge.runtime.lifetime import (
    POLICY_HANDSHAKE,
    POLICY_UNATTENDED,
    turn_clocks,
)
from agent_bridge.runtime.types import FailureKind
from agent_bridge.runner import AgentRunner
from agent_bridge.web.app import create_app

TESTS = Path(__file__).parent
FAKE_ACP = TESTS / "fake_acp_cli.py"
FAKE_WARM = TESTS / "fake_warm_cli.py"


@pytest.fixture(autouse=True)
def _no_startup_reap(monkeypatch):
    monkeypatch.setenv("BRIDGE_REAP_ORPHANS", "0")


def test_interactive_clocks_ignore_wall_and_idle():
    """The Laptop incident config (timeout 1800 + idle 180) must arm nothing."""
    clocks = turn_clocks(1800.0, 180.0)
    assert clocks.wall is None
    assert clocks.idle is None
    clocks = turn_clocks(0.4, 0.25)
    assert clocks.wall is None
    assert clocks.idle is None
    clocks = turn_clocks(0, 0)
    assert clocks.wall is None
    assert clocks.idle is None


def test_unattended_still_prefers_idle_and_ignores_legacy_walls():
    clocks = turn_clocks(1800.0, 180.0, policy=POLICY_UNATTENDED)
    assert clocks.wall is None
    assert clocks.idle == 180.0
    clocks = turn_clocks(3600.0, 0.0, policy=POLICY_UNATTENDED)
    assert clocks.wall is None
    assert clocks.idle is None
    clocks = turn_clocks(12.0, 0.0, policy=POLICY_UNATTENDED)
    assert clocks.wall == 12.0
    clocks = turn_clocks(12.0, 3.0, policy=POLICY_UNATTENDED)
    assert clocks.wall is None
    assert clocks.idle == 3.0


def test_handshake_stays_bounded():
    clocks = turn_clocks(60.0, 180.0, policy=POLICY_HANDSHAKE)
    assert clocks.wall == 60.0
    assert clocks.idle is None
    clocks = turn_clocks(0, 0, policy=POLICY_HANDSHAKE)
    assert clocks.wall is None


def _live_config(tmp_path, agents) -> BridgeConfig:
    return BridgeConfig(
        provider_mode="live",
        data_dir=str(tmp_path / "data"),
        auth_token="issue25-token",
        agents=agents,
    )


def _generic(tmp_path, script: str, **kw) -> AgentProfile:
    return AgentProfile(
        id="g", label="G", kind="generic", cwd=str(tmp_path),
        command=[sys.executable, "-c", script],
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
async def test_headless_progress_outlives_legacy_1800_and_short_idle(tmp_path):
    runner = AgentRunner(_live_config(tmp_path, []))
    script = (
        "import sys, time\n"
        "for i in range(20):\n"
        "    print(f'tick-{i}', flush=True)\n"
        "    time.sleep(0.05)\n"
        "print('progress-ok', flush=True)\n"
    )
    profile = _generic(tmp_path, script, timeout=1800.0, idle_timeout=0.25)
    started = time.monotonic()
    result = await runner.run_turn(profile, "x")
    elapsed = time.monotonic() - started
    assert result.ok, result.error
    assert "progress-ok" in result.reply
    assert elapsed >= 0.7
    assert result.failure_class != FailureKind.HARD_CEILING.value
    assert "stalled" not in (result.error or "").lower()


@pytest.mark.asyncio
async def test_headless_silent_then_output_is_not_killed(tmp_path):
    """Compressed stand-in for silent >180s then valid output."""
    runner = AgentRunner(_live_config(tmp_path, []))
    profile = _generic(
        tmp_path,
        "import time; time.sleep(0.5); print('quiet-ok')",
        timeout=1800.0,
        idle_timeout=0.2,
    )
    started = time.monotonic()
    result = await runner.run_turn(profile, "x")
    elapsed = time.monotonic() - started
    assert result.ok, result.error
    assert "quiet-ok" in result.reply
    assert result.failure_class != FailureKind.STALL_VERIFIED.value
    assert result.failure_class != FailureKind.HARD_CEILING.value
    assert elapsed >= 0.45


@pytest.mark.asyncio
async def test_unattended_idle_still_kills_silent(tmp_path):
    runner = AgentRunner(_live_config(tmp_path, []))
    profile = _generic(
        tmp_path,
        "import time; time.sleep(8); print('too-late')",
        timeout=1800.0,
        idle_timeout=0.25,
    )
    started = time.monotonic()
    result = await runner.run_turn(profile, "x", clock_policy="unattended")
    elapsed = time.monotonic() - started
    assert not result.ok
    assert result.failure_class == FailureKind.STALL_VERIFIED.value
    assert "Unattended" in (result.error or "")
    assert "Wall-clock timeout" not in (result.error or "")
    assert elapsed < 2.0


@pytest.mark.asyncio
async def test_provider_nonzero_exit_still_terminates(tmp_path):
    runner = AgentRunner(_live_config(tmp_path, []))
    profile = _generic(
        tmp_path,
        "import sys; sys.stderr.write('boom\\n'); sys.exit(7)",
        timeout=1800.0,
        idle_timeout=0.2,
    )
    result = await runner.run_turn(profile, "x")
    assert not result.ok
    assert result.failure_class != FailureKind.STALL_VERIFIED.value
    assert result.failure_class != FailureKind.HARD_CEILING.value


@pytest.mark.asyncio
async def test_acp_quiet_then_ok_survives_idle_window(tmp_path, monkeypatch):
    from agent_bridge import acp_warm as acp_mod
    from agent_bridge.warm import WarmSessionManager

    def _args(profile):
        return [sys.executable, str(FAKE_ACP), "quiet_then_ok"]

    monkeypatch.setattr(acp_mod, "build_acp_args", _args)
    mgr = WarmSessionManager(_live_config(tmp_path, []))
    profile = AgentProfile(
        id="grok", label="Grok", kind="grok",
        cwd=str(tmp_path), warm=True, timeout=1800.0, idle_timeout=0.2,
    )
    try:
        result = await mgr.run_turn("c1", profile, "hello", "")
        assert result.ok, result.error
        assert "acp-reply" in result.reply
        assert "stalled" not in (result.error or "").lower()
        assert result.failure_class != FailureKind.HARD_CEILING.value
    finally:
        await mgr.close_all()


@pytest.mark.asyncio
async def test_stream_json_quiet_then_ok_survives_idle_window(
    tmp_path, monkeypatch
):
    from agent_bridge import warm as warm_mod
    from agent_bridge.warm import WarmSessionManager

    def _args(profile, sid):
        return [sys.executable, str(FAKE_WARM), "quiet_then_ok"], sid or "fresh-sid"

    monkeypatch.setattr(warm_mod, "build_warm_args", _args)
    mgr = WarmSessionManager(_live_config(tmp_path, []))
    profile = AgentProfile(
        id="claude", label="Claude", kind="claude",
        cwd=str(tmp_path), warm=True, timeout=0.4, idle_timeout=0.2,
    )
    try:
        result = await mgr.run_turn("c1", profile, "hello", "")
        assert result.ok, result.error
        assert "quiet-ok" in result.reply
        assert result.failure_class != FailureKind.HARD_CEILING.value
    finally:
        await mgr.close_all()


@pytest.mark.asyncio
async def test_acp_progress_outlives_compressed_30min_wall(tmp_path, monkeypatch):
    from agent_bridge import acp_warm as acp_mod
    from agent_bridge.warm import WarmSessionManager

    def _args(profile):
        return [sys.executable, str(FAKE_ACP), "progress"]

    monkeypatch.setattr(acp_mod, "build_acp_args", _args)
    mgr = WarmSessionManager(_live_config(tmp_path, []))
    profile = AgentProfile(
        id="grok", label="Grok", kind="grok",
        cwd=str(tmp_path), warm=True, timeout=0.4, idle_timeout=0.25,
    )
    try:
        result = await mgr.run_turn("c1", profile, "hello", "")
        assert result.ok, result.error
        assert "progress-ok" in result.reply
        assert result.failure_class != FailureKind.HARD_CEILING.value
        assert "stalled" not in (result.error or "").lower()
    finally:
        await mgr.close_all()


@pytest.mark.asyncio
async def test_stream_json_progress_outlives_compressed_30min_wall(
    tmp_path, monkeypatch
):
    from agent_bridge import warm as warm_mod
    from agent_bridge.warm import WarmSessionManager

    def _args(profile, sid):
        return [sys.executable, str(FAKE_WARM), "progress"], sid or "fresh-sid"

    monkeypatch.setattr(warm_mod, "build_warm_args", _args)
    mgr = WarmSessionManager(_live_config(tmp_path, []))
    profile = AgentProfile(
        id="claude", label="Claude", kind="claude",
        cwd=str(tmp_path), warm=True, timeout=0.4, idle_timeout=0.25,
    )
    try:
        result = await mgr.run_turn("c1", profile, "hello", "")
        assert result.ok, result.error
        assert "progress-ok" in result.reply
        assert result.failure_class != FailureKind.HARD_CEILING.value
    finally:
        await mgr.close_all()


def test_explicit_stop_still_kills_no_wall_turn(tmp_path):
    config = _live_config(tmp_path, [
        _generic(
            tmp_path,
            "import time; time.sleep(12); print('SHOULD_NOT_APPEAR')",
            timeout=0,
            idle_timeout=30,
        ),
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
        assert "SHOULD_NOT_APPEAR" not in page
