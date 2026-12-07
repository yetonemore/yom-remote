"""Hermetic tests for Codex warm sessions via the openai-codex Python SDK.

All SDK calls are mocked — no real app-server, no network, no API keys.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from agent_bridge.models import AgentProfile, TurnResult
from agent_bridge.runtime.failures import F
from agent_bridge.warm import WarmSessionManager, WarmUnavailable


def _codex_profile(**kw) -> AgentProfile:
    defaults = dict(
        id="codex", label="Codex", kind="codex", enabled=True,
        cwd="/tmp/test", model="", permission_mode="dontAsk",
        timeout=300, idle_timeout=0, extra_args=[], warm=True,
    )
    defaults.update(kw)
    return AgentProfile(**defaults)


# --- supports / dispatch ---

class TestSupportsAndDispatch:
    def test_supports_codex_kind(self):
        assert WarmSessionManager.supports(_codex_profile()) is True

    def test_resolve_codex_bin_prefers_path(self, monkeypatch, tmp_path):
        from agent_bridge.codex_warm import resolve_codex_bin
        fake = tmp_path / "codex"
        fake.write_text("", encoding="utf-8")
        monkeypatch.setattr("agent_bridge.codex_warm.shutil.which", lambda name: str(fake) if name == "codex" else None)
        assert resolve_codex_bin() == str(fake)

    def test_resolve_codex_bin_none_when_missing(self, monkeypatch):
        from agent_bridge.codex_warm import resolve_codex_bin
        monkeypatch.setattr("agent_bridge.codex_warm.shutil.which", lambda name: None)
        assert resolve_codex_bin() is None

    def test_supports_other_kinds_unchanged(self):
        assert WarmSessionManager.supports(
            AgentProfile(id="grok", label="G", kind="grok", enabled=True,
                         cwd="/tmp", warm=True)
        ) is True
        assert WarmSessionManager.supports(
            AgentProfile(id="claude", label="C", kind="claude", enabled=True,
                         cwd="/tmp", warm=True)
        ) is True

    def test_does_not_support_unknown(self):
        assert WarmSessionManager.supports(
            AgentProfile(id="x", label="X", kind="unknown", enabled=True,
                         cwd="/tmp", warm=True)
        ) is False

    def test_make_session_creates_codex_warm(self):
        from agent_bridge.codex_warm import CodexWarmSession
        mgr = WarmSessionManager(config=MagicMock())
        sess = mgr._make_session("conv1", _codex_profile())
        assert isinstance(sess, CodexWarmSession)

    def test_make_session_creates_stream_json_for_claude(self):
        from agent_bridge.warm import WarmSession
        mgr = WarmSessionManager(config=MagicMock())
        sess = mgr._make_session("conv1", AgentProfile(
            id="claude", label="C", kind="claude", enabled=True,
            cwd="/tmp", warm=True,
        ))
        assert isinstance(sess, WarmSession)

    def test_make_session_creates_acp_for_grok(self):
        from agent_bridge.acp_warm import AcpWarmSession
        mgr = WarmSessionManager(config=MagicMock())
        sess = mgr._make_session("conv1", AgentProfile(
            id="grok", label="G", kind="grok", enabled=True,
            cwd="/tmp", warm=True,
        ))
        assert isinstance(sess, AcpWarmSession)


# --- SDK import safety ---

@pytest.mark.usefixtures("requires_openai_codex")
class TestCodexWarmSessionLifecycle:
    """Test the CodexWarmSession with mocked SDK calls."""

    @pytest.fixture
    def mock_pool(self):
        """Patch CodexClientPool.instance() to return a mock pool."""
        pool = MagicMock()
        pool.closed = False
        pool.client = AsyncMock()
        return pool

    @pytest.mark.asyncio
    async def test_start_new_thread(self, mock_pool):
        from agent_bridge.codex_warm import CodexWarmSession

        mock_thread = AsyncMock()
        mock_thread.id = "thread-abc-123"
        mock_pool.client.thread_start = AsyncMock(return_value=mock_thread)

        with patch(
            "agent_bridge.codex_warm.CodexClientPool.instance",
            new_callable=lambda: AsyncMock(return_value=mock_pool),
        ):
            sess = CodexWarmSession("conv1", _codex_profile())
            await sess.start(agent_session_id="")

        assert sess.alive is True
        assert sess.session_id == "thread-abc-123"
        mock_pool.client.thread_start.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_start_resume_thread(self, mock_pool):
        from agent_bridge.codex_warm import CodexWarmSession

        mock_thread = AsyncMock()
        mock_thread.id = "thread-xyz-456"
        mock_pool.client.thread_resume = AsyncMock(return_value=mock_thread)

        with patch(
            "agent_bridge.codex_warm.CodexClientPool.instance",
            new_callable=lambda: AsyncMock(return_value=mock_pool),
        ):
            sess = CodexWarmSession("conv2", _codex_profile())
            await sess.start(agent_session_id="thread-xyz-456")

        assert sess.alive is True
        assert sess.session_id == "thread-xyz-456"
        mock_pool.client.thread_resume.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_start_failure_raises_warm_unavailable(self, mock_pool):
        from agent_bridge.codex_warm import CodexWarmSession

        mock_pool.client.thread_start = AsyncMock(
            side_effect=RuntimeError("app-server not running")
        )

        with patch(
            "agent_bridge.codex_warm.CodexClientPool.instance",
            new_callable=lambda: AsyncMock(return_value=mock_pool),
        ):
            sess = CodexWarmSession("conv3", _codex_profile())
            with pytest.raises(WarmUnavailable, match="app-server"):
                await sess.start(agent_session_id="")

    @pytest.mark.asyncio
    async def test_send_basic_turn(self, mock_pool):
        from agent_bridge.codex_warm import CodexWarmSession

        mock_thread = AsyncMock()
        mock_thread.id = "thread-001"
        mock_pool.client.thread_start = AsyncMock(return_value=mock_thread)

        # Build a stream that emits deltas + turn/completed with proper SDK types.
        from openai_codex.generated.v2_all import (
            Turn as _Turn,
            TurnCompletedNotification as _TC,
            TurnStatus as _TS,
        )

        @dataclass
        class _DeltaN:
            method: str
            payload: Any

        @dataclass
        class _DP:
            delta: str

        completed_payload = _TC(
            thread_id="thread-001",
            turn=_Turn(id="turn-001", items=[], status=_TS.completed,
                       duration_ms=100),
        )
        notifications = [
            _DeltaN("agent_message_delta", _DP("Hello from Codex!")),
            _DeltaN("turn/completed", completed_payload),
        ]

        mock_handle = AsyncMock()
        mock_handle.stream = MagicMock(
            return_value=_async_iter(notifications)
        )
        mock_thread.turn = AsyncMock(return_value=mock_handle)

        with patch(
            "agent_bridge.codex_warm.CodexClientPool.instance",
            new_callable=lambda: AsyncMock(return_value=mock_pool),
        ):
            sess = CodexWarmSession("conv4", _codex_profile())
            await sess.start(agent_session_id="")

            result = await sess.send("Write a hello world", timeout=300)

        assert isinstance(result, TurnResult)
        assert result.reply == "Hello from Codex!"
        assert result.ok is True
        assert result.agent_session_id == "thread-001"
        assert result.exit_code == 0
        assert result.duration_s > 0
        assert result.warm is True

    @pytest.mark.asyncio
    async def test_send_streaming_deltas(self, mock_pool):
        from agent_bridge.codex_warm import CodexWarmSession

        mock_thread = AsyncMock()
        mock_thread.id = "thread-002"
        mock_pool.client.thread_start = AsyncMock(return_value=mock_thread)

        # Stream with delta notifications using real SDK types for completed.
        from openai_codex.generated.v2_all import (
            Turn as _Turn,
            TurnCompletedNotification as _TC,
            TurnStatus as _TS,
        )

        @dataclass
        class FakeNotification:
            method: str
            payload: Any = None

        @dataclass
        class DeltaPayload:
            delta: str

        completed_payload = _TC(
            thread_id="thread-002",
            turn=_Turn(id="turn-002", items=[], status=_TS.completed,
                       duration_ms=100),
        )
        notifications = [
            FakeNotification("agent_message_delta", DeltaPayload("Hello ")),
            FakeNotification("agent_message_delta", DeltaPayload("world")),
            FakeNotification("turn/completed", completed_payload),
        ]

        mock_handle = AsyncMock()
        mock_handle.stream = MagicMock(
            return_value=_async_iter(notifications)
        )
        mock_thread.turn = AsyncMock(return_value=mock_handle)

        chunks = []

        with patch(
            "agent_bridge.codex_warm.CodexClientPool.instance",
            new_callable=lambda: AsyncMock(return_value=mock_pool),
        ):
            sess = CodexWarmSession("conv5", _codex_profile())
            await sess.start(agent_session_id="")
            result = await sess.send(
                "test", timeout=300, on_chunk=lambda c: chunks.append(c),
            )

        assert chunks == ["Hello ", "world"]
        assert result.reply == "Hello world"

    @pytest.mark.asyncio
    async def test_request_cancel(self, mock_pool):
        from agent_bridge.codex_warm import CodexWarmSession

        mock_thread = AsyncMock()
        mock_thread.id = "thread-003"
        mock_pool.client.thread_start = AsyncMock(return_value=mock_thread)

        mock_handle = AsyncMock()
        mock_handle.interrupt = AsyncMock()

        # Stream that blocks until cancel is requested, then yields a
        # turn/completed so the send() loop breaks cleanly.
        cancel_event = asyncio.Event()

        @dataclass
        class _CN:
            method: str
            payload: Any

        @dataclass
        class _DP:
            delta: str

        async def blocking_stream():
            while not cancel_event.is_set():
                await asyncio.sleep(0.01)
            # Emit partial delta then let the loop break via cancel check.
            yield _CN("agent_message_delta", _DP("(partial)"))

        mock_handle.stream = MagicMock(return_value=blocking_stream())
        mock_thread.turn = AsyncMock(return_value=mock_handle)

        with patch(
            "agent_bridge.codex_warm.CodexClientPool.instance",
            new_callable=lambda: AsyncMock(return_value=mock_pool),
        ):
            sess = CodexWarmSession("conv6", _codex_profile())
            await sess.start(agent_session_id="")

            # Run send in background, cancel after a beat.
            task = asyncio.create_task(
                sess.send("long task", timeout=300)
            )
            await asyncio.sleep(0.05)
            await sess.request_cancel()
            cancel_event.set()  # unblock the stream

            result = await task

        assert sess.cancelled is True
        assert result.ok is False
        assert result.reply == ""
        assert result.error == "Turn cancelled."
        assert result.failure_class == F.CANCELLED
        assert result.exit_code is None

    @pytest.mark.asyncio
    async def test_send_on_defunct_raises(self, mock_pool):
        from agent_bridge.codex_warm import CodexWarmSession

        mock_thread = AsyncMock()
        mock_thread.id = "thread-004"
        mock_pool.client.thread_start = AsyncMock(return_value=mock_thread)

        with patch(
            "agent_bridge.codex_warm.CodexClientPool.instance",
            new_callable=lambda: AsyncMock(return_value=mock_pool),
        ):
            sess = CodexWarmSession("conv7", _codex_profile())
            await sess.start(agent_session_id="")
            sess.defunct = True

            with pytest.raises(WarmUnavailable, match="defunct"):
                await sess.send("test", timeout=300)


# --- typed turn failures (P0: error text must reach TurnResult.error) ---


@dataclass
class _Note:
    method: str
    payload: Any = None


@dataclass
class _Delta:
    delta: str


async def _started_session_with_notifications(notifications):
    """CodexWarmSession on a fresh thread whose next turn streams these."""
    from agent_bridge.codex_warm import CodexWarmSession

    pool = MagicMock()
    pool.closed = False
    pool.client = AsyncMock()
    mock_thread = AsyncMock()
    mock_thread.id = "thread-tf"
    pool.client.thread_start = AsyncMock(return_value=mock_thread)

    mock_handle = AsyncMock()
    mock_handle.interrupt = AsyncMock()
    mock_handle.stream = MagicMock(return_value=_async_iter(notifications))
    mock_thread.turn = AsyncMock(return_value=mock_handle)

    with patch(
        "agent_bridge.codex_warm.CodexClientPool.instance",
        new_callable=lambda: AsyncMock(return_value=pool),
    ):
        sess = CodexWarmSession("conv-tf", _codex_profile())
        await sess.start(agent_session_id="")
    return sess


@pytest.mark.usefixtures("requires_openai_codex")
class TestTypedTurnFailures:
    """Failed warm turns must surface typed failures the service renders.

    Live defect (2026-09-01 10:28Z, conv c642ecbd64ff): a turn that
    completed WITH an app-server error produced an empty ``error: `` phone
    bubble — the error text lived in ``reply``, which the service discards
    for failed turns, and ``TurnResult.error`` stayed empty.
    """

    @pytest.mark.asyncio
    async def test_turn_error_is_typed_adapter_failure(self):
        from openai_codex.generated.v2_all import (
            Turn as _Turn,
            TurnCompletedNotification as _TC,
            TurnError as _TurnError,
            TurnStatus as _TS,
        )

        failed_turn = _Turn(
            id="turn-err", items=[], status=_TS.failed, duration_ms=50,
            error=_TurnError(message="You exceeded your usage limit"),
        )
        notifications = [
            _Note("agent_message_delta", _Delta("partial text ")),
            _Note("turn/completed", _TC(
                thread_id="thread-tf", turn=failed_turn,
            )),
        ]

        sess = await _started_session_with_notifications(notifications)
        result = await sess.send("marker", timeout=300)

        assert result.ok is False
        assert result.reply == ""
        assert "usage limit" in result.error
        assert result.failure_class == F.ADAPTER_FAILURE
        # Protocol-level failure: C7 resume recovery must not fire (AB-25).
        assert result.exit_code is None

    @pytest.mark.asyncio
    async def test_turn_error_appends_codex_error_info(self):
        from openai_codex.generated.v2_all import (
            CodexErrorInfo,
            CodexErrorInfoValue,
            Turn as _Turn,
            TurnCompletedNotification as _TC,
            TurnError as _TurnError,
            TurnStatus as _TS,
        )

        failed_turn = _Turn(
            id="turn-err2", items=[], status=_TS.failed, duration_ms=50,
            error=_TurnError(
                message="You exceeded your usage limit",
                codex_error_info=CodexErrorInfo(
                    root=CodexErrorInfoValue.usage_limit_exceeded
                ),
            ),
        )
        notifications = [
            _Note("turn/completed", _TC(
                thread_id="thread-tf", turn=failed_turn,
            )),
        ]

        sess = await _started_session_with_notifications(notifications)
        result = await sess.send("marker", timeout=300)

        assert result.ok is False
        assert "usageLimitExceeded" in result.error
        assert result.failure_class == F.ADAPTER_FAILURE

    @pytest.mark.asyncio
    async def test_stream_end_without_completed_event(self):
        notifications = [
            _Note("agent_message_delta", _Delta("partial")),
        ]

        sess = await _started_session_with_notifications(notifications)
        result = await sess.send("marker", timeout=300)

        assert result.ok is False
        assert result.reply == ""
        assert "stream ended without a completed event" in result.error
        assert result.failure_class == F.ADAPTER_FAILURE
        assert result.exit_code is None

    @pytest.mark.asyncio
    async def test_interrupted_status_is_cancelled(self):
        from openai_codex.generated.v2_all import (
            Turn as _Turn,
            TurnCompletedNotification as _TC,
            TurnStatus as _TS,
        )

        interrupted_turn = _Turn(
            id="turn-int", items=[], status=_TS.interrupted, duration_ms=50,
        )
        notifications = [
            _Note("turn/completed", _TC(
                thread_id="thread-tf", turn=interrupted_turn,
            )),
        ]

        sess = await _started_session_with_notifications(notifications)
        result = await sess.send("marker", timeout=300)

        assert result.ok is False
        assert result.error == "Turn interrupted."
        assert result.failure_class == F.CANCELLED

    @pytest.mark.asyncio
    async def test_completed_with_no_output_is_adapter_failure(self):
        from openai_codex.generated.v2_all import (
            Turn as _Turn,
            TurnCompletedNotification as _TC,
            TurnStatus as _TS,
        )

        empty_turn = _Turn(
            id="turn-empty", items=[], status=_TS.completed, duration_ms=50,
        )
        notifications = [
            _Note("turn/completed", _TC(
                thread_id="thread-tf", turn=empty_turn,
            )),
        ]

        sess = await _started_session_with_notifications(notifications)
        result = await sess.send("marker", timeout=300)

        assert result.ok is False
        assert result.error == "Codex turn produced no output"
        assert result.failure_class == F.ADAPTER_FAILURE

    @pytest.mark.asyncio
    async def test_timeout_is_hard_ceiling(self):
        from agent_bridge.codex_warm import CodexWarmSession

        pool = MagicMock()
        pool.closed = False
        pool.client = AsyncMock()
        mock_thread = AsyncMock()
        mock_thread.id = "thread-to"
        pool.client.thread_start = AsyncMock(return_value=mock_thread)
        mock_thread.turn = AsyncMock(side_effect=asyncio.TimeoutError())

        with patch(
            "agent_bridge.codex_warm.CodexClientPool.instance",
            new_callable=lambda: AsyncMock(return_value=pool),
        ):
            sess = CodexWarmSession("conv-to", _codex_profile())
            await sess.start(agent_session_id="")
            result = await sess.send("slow", timeout=300)

        assert result.ok is False
        assert result.reply == ""
        assert "timed out" in result.error
        assert result.failure_class == F.HARD_CEILING
        assert result.exit_code is None
        assert sess.defunct is True


# --- permission / sandbox mapping (P0 defect repair) ---


@pytest.mark.usefixtures("requires_openai_codex")
class TestPermissionSandboxMapping:
    """Verify warm Codex permission/sandbox matches headless semantics.

    PM defect (issue #5): deployed 2a5e1cc had ApprovalMode.full_auto
    (non-existent in SDK 0.147.0) and always-forced workspace_write sandbox,
    breaking warm Codex for the phone unattended profile.

    These tests assert the actual SDK enum values passed to thread_start
    and turn, using the real installed openai_codex enums.
    """

    def test_dontask_maps_to_auto_review(self):
        from openai_codex import ApprovalMode
        from agent_bridge.codex_warm import _approval_mode_for

        p = _codex_profile(permission_mode="dontAsk")
        assert _approval_mode_for(p) == ApprovalMode.auto_review

    def test_dontask_sandbox_is_full_access(self):
        from openai_codex import Sandbox
        from agent_bridge.codex_warm import _sandbox_for

        p = _codex_profile(permission_mode="dontAsk")
        assert _sandbox_for(p) == Sandbox.full_access

    def test_empty_permission_is_restricted(self):
        from openai_codex import ApprovalMode, Sandbox
        from agent_bridge.codex_warm import _approval_mode_for, _sandbox_for

        p = _codex_profile(permission_mode="")
        assert _approval_mode_for(p) == ApprovalMode.deny_all
        assert _sandbox_for(p) == Sandbox.read_only

    def test_default_permission_is_restricted(self):
        from openai_codex import ApprovalMode, Sandbox
        from agent_bridge.codex_warm import _approval_mode_for, _sandbox_for

        p = _codex_profile(permission_mode="default")
        assert _approval_mode_for(p) == ApprovalMode.deny_all
        assert _sandbox_for(p) == Sandbox.read_only

    def test_bypass_permissions_is_unattended(self):
        from openai_codex import ApprovalMode, Sandbox
        from agent_bridge.codex_warm import _approval_mode_for, _sandbox_for

        p = _codex_profile(permission_mode="bypass_permissions")
        assert _approval_mode_for(p) == ApprovalMode.auto_review
        assert _sandbox_for(p) == Sandbox.full_access

    def test_dangerously_bypass_is_unattended(self):
        from openai_codex import ApprovalMode, Sandbox
        from agent_bridge.codex_warm import _approval_mode_for, _sandbox_for

        p = _codex_profile(
            permission_mode="dangerously-bypass-approvals-and-sandbox"
        )
        assert _approval_mode_for(p) == ApprovalMode.auto_review
        assert _sandbox_for(p) == Sandbox.full_access

    def test_interactive_review_mode(self):
        """Unrecognized modes must not escalate privileges."""
        from openai_codex import ApprovalMode, Sandbox
        from agent_bridge.codex_warm import _approval_mode_for, _sandbox_for

        p = _codex_profile(permission_mode="some-interactive-mode")
        assert _approval_mode_for(p) == ApprovalMode.deny_all
        assert _sandbox_for(p) == Sandbox.read_only

    def test_deny_mode(self):
        from openai_codex import ApprovalMode, Sandbox
        from agent_bridge.codex_warm import _approval_mode_for, _sandbox_for

        p = _codex_profile(permission_mode="deny_all")
        assert _approval_mode_for(p) == ApprovalMode.deny_all
        assert _sandbox_for(p) == Sandbox.read_only

    def test_no_full_auto_enum_exists(self):
        """Regression: SDK 0.147.0 has no ApprovalMode.full_auto."""
        from openai_codex import ApprovalMode

        assert not hasattr(ApprovalMode, "full_auto"), (
            "SDK gained full_auto — update _approval_mode_for()"
        )

    @pytest.mark.asyncio
    async def test_thread_start_receives_correct_approval_and_sandbox(self):
        """End-to-end: start() passes the right enums to the SDK."""
        from openai_codex import ApprovalMode, Sandbox
        from agent_bridge.codex_warm import CodexWarmSession

        pool = MagicMock()
        pool.closed = False
        pool.client = AsyncMock()

        mock_thread = AsyncMock()
        mock_thread.id = "thread-perm"
        pool.client.thread_start = AsyncMock(return_value=mock_thread)

        with patch(
            "agent_bridge.codex_warm.CodexClientPool.instance",
            new_callable=lambda: AsyncMock(return_value=pool),
        ):
            sess = CodexWarmSession(
                "conv-perm", _codex_profile(permission_mode="dontAsk"),
            )
            await sess.start(agent_session_id="")

        call_kw = pool.client.thread_start.call_args.kwargs
        assert call_kw["approval_mode"] == ApprovalMode.auto_review
        assert call_kw["sandbox"] == Sandbox.full_access


# --- helpers ---

async def _async_iter(items):
    for item in items:
        yield item


def _empty_async_iter():
    async def _gen():
        return
        yield  # pragma: no cover — make it an async generator
    return _gen()
