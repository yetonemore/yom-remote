"""Regression coverage for warm-backend startup hangs (BL-163)."""

from __future__ import annotations

import asyncio

import pytest

from agent_bridge import warm as warm_mod
from agent_bridge.config import BridgeConfig
from agent_bridge.models import AgentProfile, TurnResult
from agent_bridge.warm import WarmSessionManager, WarmUnavailable


def _profile(tmp_path) -> AgentProfile:
    return AgentProfile(
        id="codex-astra",
        label="Codex Astra",
        kind="codex",
        warm=True,
        cwd=str(tmp_path),
        timeout=1800.0,
    )


class _BlockedStartSession:
    alive = True
    busy = False
    defunct = False
    session_id = "startup-sid"

    def __init__(self, profile: AgentProfile, entered: asyncio.Event):
        self.profile = profile
        self.entered = entered
        self.closed = False
        self.sent = False

    async def start(self, agent_session_id: str) -> None:
        del agent_session_id
        self.entered.set()
        await asyncio.Event().wait()

    async def send(self, *args, **kwargs) -> TurnResult:
        self.sent = True
        return TurnResult(ok=True, reply="must not run", warm=True)

    async def close(self) -> None:
        self.closed = True


async def test_stop_cancels_a_truly_blocked_warm_start(tmp_path, monkeypatch):
    """Stop during a wedged SDK/CLI handshake must end promptly, not after start."""
    manager = WarmSessionManager(
        BridgeConfig(provider_mode="live", data_dir=str(tmp_path / "data"))
    )
    entered = asyncio.Event()
    sess = _BlockedStartSession(_profile(tmp_path), entered)
    cancelled = False

    monkeypatch.setattr(manager, "_make_session", lambda *_args: sess)
    manager.cancel_check = lambda _cid: cancelled

    turn = asyncio.create_task(
        manager.run_turn("conv", sess.profile, "do not dispatch", "")
    )
    try:
        await asyncio.wait_for(entered.wait(), timeout=1.0)
        cancelled = True
        result = await asyncio.wait_for(turn, timeout=1.0)
        assert not result.ok
        assert result.failure_class == "cancelled"
        assert result.error == "Turn cancelled."
        assert not sess.sent
        assert sess.closed
        assert "conv" not in manager.sessions
    finally:
        if not turn.done():
            turn.cancel()
            await asyncio.gather(turn, return_exceptions=True)
        await manager.close_all()


async def test_blocked_warm_start_times_out_and_never_registers(tmp_path, monkeypatch):
    """A backend handshake can fail warm, but it cannot pin Starting forever."""
    manager = WarmSessionManager(
        BridgeConfig(provider_mode="live", data_dir=str(tmp_path / "data"))
    )
    entered = asyncio.Event()
    sess = _BlockedStartSession(_profile(tmp_path), entered)

    monkeypatch.setattr(manager, "_make_session", lambda *_args: sess)
    monkeypatch.setattr(warm_mod, "WARM_STARTUP_TIMEOUT_S", 0.05)

    try:
        with pytest.raises(WarmUnavailable, match="warm startup timed out") as exc:
            await asyncio.wait_for(
                manager.run_turn("conv", sess.profile, "do not dispatch", ""),
                timeout=1.0,
            )
        assert exc.value.agent_session_id == "startup-sid"
        assert not sess.sent
        assert sess.closed
        assert "conv" not in manager.sessions
    finally:
        await manager.close_all()
