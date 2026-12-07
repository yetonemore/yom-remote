"""Grok ACP warm sessions — hermetic via tests/fake_acp_cli.py."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

from agent_bridge import acp_warm as acp_mod
from agent_bridge.config import BridgeConfig
from agent_bridge.models import AgentProfile, Channel, TurnResult
from agent_bridge.runner import build_turn_args
from agent_bridge.service import ChatService
from agent_bridge.store import ConversationStore
from agent_bridge.warm import WarmSessionManager, WarmUnavailable

FAKE_CLI = str(Path(__file__).parent / "fake_acp_cli.py")


def _profile(**kw) -> AgentProfile:
    base = dict(
        id="grok", label="Grok Build", kind="grok",
        warm=True, timeout=10.0,
        idle_timeout=0.0,  # tests opt into idle explicitly
    )
    base.update(kw)
    return AgentProfile(**base)


def _fake_args(mode: str = "ok"):
    def _build(profile):
        return [sys.executable, FAKE_CLI, mode]
    return _build


@pytest.fixture
def warm_config(tmp_path) -> BridgeConfig:
    return BridgeConfig(
        provider_mode="live", data_dir=str(tmp_path / "data"),
        warm_idle_s=900.0, warm_max_sessions=3,
    )


@pytest.fixture
async def manager(warm_config):
    m = WarmSessionManager(warm_config)
    yield m
    await m.close_all()


def test_supports_grok_acp():
    assert WarmSessionManager.supports(_profile())
    assert WarmSessionManager.supports(_profile(kind="claude"))
    assert not WarmSessionManager.supports(_profile(kind="generic"))


def test_build_acp_args_shape():
    args = acp_mod.build_acp_args(_profile(model="grok-4.5", extra_args=["--debug"]))
    assert args[:4] == ["grok", "--permission-mode", "default", "agent"]
    assert "--always-approve" not in args
    assert "-m" in args and "grok-4.5" in args
    assert args[args.index("-m") + 1] == "grok-4.5"
    assert "stdio" in args
    assert args[-1] == "--debug"


def _permission_mode_value(argv: list[str]):
    if "--permission-mode" not in argv:
        return None
    idx = argv.index("--permission-mode")
    assert idx + 1 < len(argv)
    return argv[idx + 1]


@pytest.mark.parametrize(
    "mode,expect_mode,expect_always",
    [
        ("plan", "plan", False),
        ("default", "default", False),
        ("dontAsk", "dontAsk", True),
        ("bypassPermissions", "bypassPermissions", True),
        ("", None, False),
    ],
)
def test_grok_warm_argv_honours_permission_mode(mode, expect_mode, expect_always):
    """The permission mode is a root option, before the agent subcommand."""
    profile = _profile(permission_mode=mode, model="grok-4.7")
    warm = acp_mod.build_acp_args(profile)
    head, _sid = build_turn_args(profile, "hi", "")

    assert warm[0] == "grok"
    assert "agent" in warm and "stdio" in warm
    assert warm.index("stdio") > warm.index("agent")
    assert _permission_mode_value(warm) == expect_mode
    assert _permission_mode_value(head) == expect_mode
    if expect_mode is None:
        assert "--permission-mode" not in warm
        assert "--permission-mode" not in head
    else:
        assert warm.index("--permission-mode") < warm.index("agent")
    if expect_always:
        agent_at = warm.index("agent")
        assert warm[agent_at + 1] == "--always-approve"
    else:
        assert "--always-approve" not in warm


def _permission_request(title: str = "Write probe.txt") -> dict:
    return {
        "jsonrpc": "2.0",
        "id": 7,
        "method": "session/request_permission",
        "params": {
            "toolCall": {"toolCallId": "t1", "title": title},
            "options": [
                {"optionId": "allow-once", "name": "Allow", "kind": "allow_once"},
                {"optionId": "allow-always", "name": "Always", "kind": "allow_always"},
                {"optionId": "reject-once", "name": "Reject", "kind": "reject_once"},
                {"optionId": "reject-always", "name": "Reject all", "kind": "reject_always"},
            ],
        },
    }


async def _answered_permission(mode: str) -> dict:
    sess = acp_mod.AcpWarmSession("c1", _profile(permission_mode=mode))
    written: list[dict] = []

    async def _capture(obj):
        written.append(obj)

    sess._write = _capture
    await sess._handle_server_request(_permission_request())
    assert len(written) == 1
    return written[0]["result"]["outcome"]


@pytest.mark.parametrize("mode", ["", "plan", "default", "Plan"])
async def test_restricted_grok_permission_is_rejected(mode):
    outcome = await _answered_permission(mode)
    assert outcome == {"outcome": "selected", "optionId": "reject-once"}


@pytest.mark.parametrize("mode", ["dontAsk", "bypassPermissions"])
async def test_unattended_grok_permission_stays_auto_allowed(mode):
    outcome = await _answered_permission(mode)
    assert outcome == {"outcome": "selected", "optionId": "allow-once"}


async def test_plan_without_reject_option_cancels_instead_of_allowing():
    sess = acp_mod.AcpWarmSession("c1", _profile(permission_mode="plan"))
    written: list[dict] = []

    async def _capture(obj):
        written.append(obj)

    sess._write = _capture
    msg = _permission_request()
    msg["params"]["options"] = [
        {"optionId": "allow-once", "name": "Allow", "kind": "allow_once"},
    ]
    await sess._handle_server_request(msg)
    assert written[0]["result"]["outcome"] == {"outcome": "cancelled"}


def test_plan_warm_strips_extra_always_approve():
    """extra_args must not put --always-approve back on a plan launch."""
    args = acp_mod.build_acp_args(
        _profile(
            permission_mode="plan",
            extra_args=["--always-approve", "--debug"],
        )
    )
    assert "--always-approve" not in args
    assert "--permission-mode" in args
    assert args[args.index("--permission-mode") + 1] == "plan"
    assert args[-1] == "--debug"


def test_build_acp_args_goose():
    args = acp_mod.build_acp_args(
        _profile(id="goose", kind="goose", model="anthropic/claude-sonnet-4",
                 extra_args=["--with-builtin", "developer"])
    )
    assert args[:2] == ["goose", "acp"]
    assert "--with-builtin" in args and "developer" in args
    # model is env-based for goose, not argv
    assert "anthropic/claude-sonnet-4" not in args


def test_supports_goose_acp():
    assert WarmSessionManager.supports(
        _profile(id="goose", kind="goose", warm=True)
    )


async def test_acp_roundtrip_and_process_reuse(manager, tmp_path, monkeypatch):
    monkeypatch.setattr(acp_mod, "build_acp_args", _fake_args("ok"))
    profile = _profile(cwd=str(tmp_path))

    r1 = await manager.run_turn("c1", profile, "hello", "")
    r2 = await manager.run_turn("c1", profile, "again", "")

    assert r1.ok and r2.ok
    assert r1.warm and r2.warm
    assert "acp-reply-1" in r1.reply
    assert "acp-reply-2" in r2.reply
    pid1 = r1.reply.split("pid=")[1]
    pid2 = r2.reply.split("pid=")[1]
    assert pid1 == pid2
    assert r1.agent_session_id == "fake-acp-sid"
    assert manager.is_warm("c1")


async def test_acp_session_load_on_reconnect(manager, tmp_path, monkeypatch):
    monkeypatch.setattr(acp_mod, "build_acp_args", _fake_args("ok"))
    profile = _profile(cwd=str(tmp_path))

    r1 = await manager.run_turn("c1", profile, "first", "")
    assert r1.ok
    await manager.drop("c1")
    assert not manager.is_warm("c1")

    r2 = await manager.run_turn("c1", profile, "second", r1.agent_session_id)
    assert r2.ok
    assert r2.reply.startswith("loaded-acp-reply-1")


async def test_acp_death_raises_unavailable(manager, tmp_path, monkeypatch):
    monkeypatch.setattr(acp_mod, "build_acp_args", _fake_args("die"))
    profile = _profile(cwd=str(tmp_path))
    with pytest.raises(WarmUnavailable):
        await manager.run_turn("c1", profile, "hello", "")
    assert not manager.is_warm("c1")


async def test_acp_interactive_has_no_wall_on_sleep(manager, tmp_path, monkeypatch):
    monkeypatch.setattr(acp_mod, "build_acp_args", _fake_args("sleep"))
    profile = _profile(cwd=str(tmp_path), timeout=0.5, idle_timeout=0)
    turn = asyncio.create_task(manager.run_turn("c1", profile, "hello", ""))
    for _ in range(100):
        await asyncio.sleep(0.05)
        sess = manager.sessions.get("c1")
        if sess and getattr(sess, "busy", False):
            break
    await asyncio.sleep(0.6)
    assert manager.is_warm("c1")
    sess = manager.sessions.get("c1")
    assert sess is not None and getattr(sess, "busy", False)
    assert await manager.cancel("c1")
    result = await turn
    assert not result.ok
    assert "cancelled" in result.error.lower()
    assert "Wall-clock timeout" not in result.error


async def test_acp_quiet_then_ok_is_not_idle_killed(manager, tmp_path, monkeypatch):
    """Issue #25: silence longer than idle_timeout is not a stall kill."""
    monkeypatch.setattr(acp_mod, "build_acp_args", _fake_args("quiet_then_ok"))
    profile = _profile(cwd=str(tmp_path), timeout=1.2, idle_timeout=0.2)
    started = asyncio.get_running_loop().time()
    result = await manager.run_turn("c1", profile, "hello", "")
    elapsed = asyncio.get_running_loop().time() - started
    assert result.ok, result.error
    assert "acp-reply" in result.reply
    assert "stalled" not in result.error.lower()
    assert elapsed >= 0.45
    assert manager.is_warm("c1")


async def test_acp_progress_survives_legacy_1800_wall(
    manager, tmp_path, monkeypatch
):
    """Issue #25: emitting progress outlives the old 1800s absolute ceiling.

    Compressed clocks: timeout=1800 (legacy, ignored) + idle=0.25 with a
    fake that ticks every 50ms for ~1s. Must complete, not wall-kill.
    """
    monkeypatch.setattr(acp_mod, "build_acp_args", _fake_args("progress"))
    profile = _profile(cwd=str(tmp_path), timeout=1800.0, idle_timeout=0.25)
    result = await manager.run_turn("c1", profile, "hello", "")
    assert result.ok, result.error
    assert "progress-ok" in result.reply
    assert manager.is_warm("c1")


async def test_acp_activity_extends_past_idle_window(manager, tmp_path, monkeypatch):
    """BL-138: a turn that keeps emitting progress survives idle_timeout.

    Fake 'ok' returns promptly with activity — must complete under a short
    idle window that would kill a silent sleep.
    """
    monkeypatch.setattr(acp_mod, "build_acp_args", _fake_args("ok"))
    profile = _profile(cwd=str(tmp_path), timeout=30.0, idle_timeout=0.3)
    result = await manager.run_turn("c1", profile, "hello", "")
    assert result.ok
    assert manager.is_warm("c1")


async def test_acp_request_cancel_kills_when_stdin_drain_hangs():
    """Stop must kill even when session/cancel blocks in stdin.drain().

    A wedged agent that stops reading fills the pipe and drain() never
    returns. The kill is in a finally after a 1.0s bound, so the call
    itself returns well inside 1.5s and the tree is terminated.
    """
    sess = acp_mod.AcpWarmSession("c-hang", _profile())
    sess.session_id = "sid-hang"
    entered = asyncio.Event()
    killed = asyncio.Event()

    class _Stdin:
        def write(self, _data: bytes) -> None:
            return None

        async def drain(self) -> None:
            entered.set()
            await asyncio.Event().wait()

    class _Proc:
        stdin = _Stdin()
        returncode = None

    class _Handle:
        def terminate_tree(self) -> None:
            killed.set()

    sess.proc = _Proc()  # type: ignore[assignment]
    sess.handle = _Handle()  # type: ignore[assignment]
    started = asyncio.get_running_loop().time()
    await asyncio.wait_for(sess.request_cancel(), timeout=1.5)
    elapsed = asyncio.get_running_loop().time() - started
    assert entered.is_set()
    assert killed.is_set()
    assert elapsed < 1.5
    assert sess.defunct and sess.cancelled


async def test_manager_cancel_kills_when_request_cancel_hangs(manager):
    """WarmSessionManager.cancel is the Stop entry. It must not wait
    forever on a session whose request_cancel never returns."""
    killed = asyncio.Event()

    class _Hang:
        busy = True
        cancelled = False
        defunct = False

        async def request_cancel(self) -> None:
            await asyncio.Event().wait()

        def kill(self) -> None:
            self.defunct = True
            killed.set()

        async def close(self) -> None:
            return None

    manager.sessions["hang"] = _Hang()
    started = asyncio.get_running_loop().time()
    assert await asyncio.wait_for(manager.cancel("hang"), timeout=2.0)
    elapsed = asyncio.get_running_loop().time() - started
    assert killed.is_set()
    # wait_for fires at 1.5s; allow a little scheduler slack, not a hang.
    assert elapsed < 1.7


async def test_acp_cancel_and_followup(manager, tmp_path, monkeypatch):
    monkeypatch.setattr(acp_mod, "build_acp_args", _fake_args("sleep"))
    profile = _profile(cwd=str(tmp_path), timeout=30.0)

    turn = asyncio.create_task(manager.run_turn("c1", profile, "hello", ""))
    for _ in range(100):
        await asyncio.sleep(0.05)
        sess = manager.sessions.get("c1")
        if sess and getattr(sess, "busy", False):
            break
    assert await manager.cancel("c1")
    result = await turn
    assert not result.ok
    assert "cancelled" in result.error.lower()

    # Next turn cold-starts (sleep mode would hang; switch fake to ok)
    monkeypatch.setattr(acp_mod, "build_acp_args", _fake_args("ok"))
    r2 = await manager.run_turn("c1", profile, "after cancel", result.agent_session_id)
    assert r2.ok and "acp-reply" in r2.reply


async def test_acp_auto_allows_permission(manager, tmp_path, monkeypatch):
    monkeypatch.setattr(acp_mod, "build_acp_args", _fake_args("perm"))
    profile = _profile(cwd=str(tmp_path))
    result = await manager.run_turn("c1", profile, "need tool", "")
    assert result.ok
    assert "acp-reply-1" in result.reply


async def test_acp_repetition_loop_kills_turn(manager, tmp_path, monkeypatch):
    """BL-087: a looping model is cut off early with a visible error bubble,
    not left burning the full timeout with the phone stuck on 'working'."""
    monkeypatch.setattr(acp_mod, "build_acp_args", _fake_args("repeat"))
    profile = _profile(cwd=str(tmp_path), timeout=30.0)

    result = await manager.run_turn("c1", profile, "loop please", "")

    assert not result.ok
    assert result.warm
    assert "repetition loop" in result.error
    # Defunct session is closed — the next turn cold-starts fresh.
    assert not manager.is_warm("c1")


@pytest.mark.parametrize("iteration", range(10))
async def test_distinct_read_file_actions_pass_ten_of_ten(
    manager, tmp_path, monkeypatch, iteration
):
    """BL-087 Server regression: a common title with six paths is not a loop."""
    monkeypatch.setattr(acp_mod, "build_acp_args", _fake_args("distinct_tools"))
    result = await manager.run_turn(
        f"distinct-{iteration}", _profile(cwd=str(tmp_path)), "read files", ""
    )
    assert result.ok
    assert result.reply == "actions-ok"


async def test_identical_stalled_actions_trip_breaker(
    manager, tmp_path, monkeypatch
):
    monkeypatch.setattr(acp_mod, "build_acp_args", _fake_args("stalled_tools"))
    result = await manager.run_turn(
        "stalled", _profile(cwd=str(tmp_path), timeout=30), "stuck", ""
    )
    assert not result.ok
    assert result.failure_class == "repetition"
    assert "repetition loop" in result.error


async def test_twenty_progress_updates_for_one_call_do_not_trip(
    manager, tmp_path, monkeypatch
):
    monkeypatch.setattr(acp_mod, "build_acp_args", _fake_args("progress_tool"))
    result = await manager.run_turn(
        "progress", _profile(cwd=str(tmp_path)), "long test", ""
    )
    assert result.ok
    assert result.reply == "actions-ok"


async def test_changing_shell_arguments_reset_action_streak(
    manager, tmp_path, monkeypatch
):
    monkeypatch.setattr(acp_mod, "build_acp_args", _fake_args("changing_tools"))
    result = await manager.run_turn(
        "changing", _profile(cwd=str(tmp_path)), "commands", ""
    )
    assert result.ok
    assert result.reply == "actions-ok"


def test_observe_chunk_raises_on_identical_chunks():
    sess = acp_mod.AcpWarmSession("c1", _profile())
    chunk = "the model repeats itself again. "
    with pytest.raises(acp_mod._RepetitionLoop):
        for _ in range(acp_mod.REPEAT_CHUNK_STREAK):
            sess._observe_chunk(chunk)


def test_observe_chunk_accepts_repetitive_short_progress_markers():
    """Short test/log markers are too weak to cancel a healthy long tool."""
    sess = acp_mod.AcpWarmSession("c1", _profile())
    for _ in range(20):
        sess._observe_chunk("PASS\n")


def test_observe_chunk_raises_on_periodic_tail():
    """Repeated block detected regardless of chunk boundaries."""
    sess = acp_mod.AcpWarmSession("c1", _profile())
    block = ("lorem ipsum dolor sit amet " * 6)[: acp_mod.REPEAT_UNIT]
    stream = block * 6
    with pytest.raises(acp_mod._RepetitionLoop):
        for i in range(0, len(stream), 37):  # awkward chunk size on purpose
            sess._observe_chunk(stream[i:i + 37])


def test_observe_chunk_accepts_normal_text():
    sess = acp_mod.AcpWarmSession("c1", _profile())
    # Varied text (numbered words) must never trip the breaker.
    for i in range(400):
        sess._observe_chunk(f"word{i} of a perfectly normal reply. ")


def test_observe_tool_call_raises_on_loop():
    sess = acp_mod.AcpWarmSession("c1", _profile())
    update = {"sessionUpdate": "tool_call", "title": "read_file: foo.txt"}
    with pytest.raises(acp_mod._RepetitionLoop):
        for _ in range(acp_mod.REPEAT_TOOL_STREAK):
            sess._observe_tool_call(update)


def _chunk(text: str) -> dict:
    return {
        "sessionUpdate": "agent_message_chunk",
        "content": {"type": "text", "text": text},
    }


def test_collect_reply_keeps_token_chunks_glued():
    sess = acp_mod.AcpWarmSession("c1", _profile())
    parts: list[str] = []
    sess._collect_reply(_chunk("Hel"), parts)
    sess._collect_reply(_chunk("lo world"), parts)
    assert "".join(parts) == "Hello world"


def test_collect_reply_breaks_after_tool_call():
    sess = acp_mod.AcpWarmSession("c1", _profile())
    parts: list[str] = []
    streamed = []
    streamed.append(sess._collect_reply(_chunk("GRK: probing Laptop."), parts))
    sess._collect_reply({"sessionUpdate": "tool_call"}, parts)
    streamed.append(sess._collect_reply(_chunk("GRK: still looking."), parts))
    assert "".join(parts) == "GRK: probing Laptop.\n\nGRK: still looking."
    assert streamed[-1] == "\n\nGRK: still looking."


def test_collect_reply_breaks_glued_agent_prefix():
    sess = acp_mod.AcpWarmSession("c1", _profile())
    parts: list[str] = []
    sess._collect_reply(_chunk("GRK: first status."), parts)
    sess._collect_reply(_chunk("GRK: second status."), parts)
    assert "".join(parts) == "GRK: first status.\n\nGRK: second status."


def test_looks_like_agent_prefix():
    assert acp_mod._looks_like_agent_prefix("GRK: hi")
    assert acp_mod._looks_like_agent_prefix("CDX: hi")
    assert acp_mod._looks_like_agent_prefix("GOOSE: hi")
    assert not acp_mod._looks_like_agent_prefix("hello")
    assert not acp_mod._looks_like_agent_prefix("G: x")


async def test_acp_empty_cwd_refused(manager, monkeypatch):
    monkeypatch.setattr(acp_mod, "build_acp_args", _fake_args("ok"))
    with pytest.raises(WarmUnavailable, match="cwd"):
        await manager.run_turn("c1", _profile(cwd=""), "hello", "")


def test_refused_line_names_kind_not_arguments():
    assert (
        acp_mod._permission_refused_line("edit")
        == "A tool needing permission was refused (edit)."
    )
    leaked = acp_mod._permission_refused_line("edit /tmp/job287-secret-out.txt")
    assert leaked == "A tool needing permission was refused."
    assert "secret" not in leaked
    kind = acp_mod._kind_from_tool({
        "title": "Write /tmp/job287-secret-out.txt",
        "rawInput": {
            "path": "/tmp/job287-secret-out.txt",
            "content": "SECRET-ARGS-MUST-NOT-LEAK",
        },
        "_meta": {"x.ai/tool": {"kind": "edit", "name": "write"}},
    })
    assert kind == "edit"


@pytest.mark.parametrize("mode", ["plan", "default"])
async def test_summarise_then_write_keeps_text_and_names_refusal(
    tmp_path, monkeypatch, mode
):
    """A refused write must not wipe the summary already produced.

    The stored reply keeps the summary, adds one line naming the tool
    kind, and is a completed turn — not "Turn stopped."
    """
    monkeypatch.setattr(
        acp_mod, "build_acp_args", _fake_args("summarise_then_write")
    )
    config = BridgeConfig(
        provider_mode="live",
        data_dir=str(tmp_path / "data"),
        agents=[_profile(cwd=str(tmp_path), permission_mode=mode)],
    )
    store = ConversationStore(config.db_path)
    await store.init()

    class _Runner:
        mock_mode = False

        async def run_turn(self, *a, **k):
            return TurnResult(ok=True, reply="should-not-headless")

    service = ChatService(config, store, _Runner())
    conv = await service.start_conversation("grok", Channel.WEB.value)
    result = await service.send(
        conv.id, "read report.txt and summarise it, then write out.txt"
    )
    snap = service.runtime.snapshot(conv.id)
    messages = await store.list_messages(conv.id)
    await service.aclose()
    await store.close()

    assert result.ok and result.warm
    assert result.failure_class != "cancelled"
    assert "The report says the launch was nominal." in result.reply
    assert "A tool needing permission was refused (edit)." in result.reply
    assert "SECRET-ARGS-MUST-NOT-LEAK" not in result.reply
    assert "SECRET-REASON-MUST-NOT-LEAK" not in result.reply
    assert "secret-out" not in result.reply
    assert "Turn cancelled" not in (result.error or "")
    assert "Turn stopped." not in result.reply
    blob = "\n".join(m.content for m in messages)
    assert "The report says the launch was nominal." in blob
    assert "A tool needing permission was refused (edit)." in blob
    assert "Turn stopped." not in blob
    assert "SECRET-ARGS-MUST-NOT-LEAK" not in blob
    assert "SECRET-REASON-MUST-NOT-LEAK" not in blob
    assert "secret-out" not in blob
    assert snap is not None
    assert snap.semantic_state.value == "completed"
    assert snap.failure_kind.value == "permission_denied"


async def test_plain_cancelled_stop_still_drops_partial_text(
    manager, tmp_path, monkeypatch
):
    """A cancelled stop that is not PermissionRejected still wipes the text."""
    monkeypatch.setattr(acp_mod, "build_acp_args", _fake_args("cancel_after_text"))
    profile = _profile(cwd=str(tmp_path), permission_mode="plan")
    result = await manager.run_turn("c-stop", profile, "summarise", "")
    assert not result.ok
    assert result.reply == ""
    assert result.failure_class == "cancelled"
    assert result.error == "Turn cancelled."


async def test_user_stop_still_drops_text_already_streamed(
    manager, tmp_path, monkeypatch
):
    """Operator Stop keeps today's wipe, even after a summary was streamed."""
    monkeypatch.setattr(acp_mod, "build_acp_args", _fake_args("text_then_sleep"))
    profile = _profile(cwd=str(tmp_path), timeout=30.0)
    seen: list[str] = []
    turn = asyncio.create_task(
        manager.run_turn(
            "c-user-stop", profile,
            "read report.txt and summarise it, then write out.txt", "",
            on_chunk=seen.append,
        )
    )
    for _ in range(100):
        if seen:
            break
        await asyncio.sleep(0.05)
    assert any("nominal" in part for part in seen)
    assert await manager.cancel("c-user-stop")
    result = await turn
    assert not result.ok
    assert result.reply == ""
    assert result.failure_class == "cancelled"
    assert result.error == "Turn cancelled."


async def test_user_stop_wins_over_permission_rejected_category():
    """Stop during the turn stays a Stop even if the result names a refusal."""
    sess = acp_mod.AcpWarmSession("c1", _profile(permission_mode="plan"))

    class _Proc:
        stdout = None
        stdin = None
        stderr = None
        returncode = None

    sess.proc = _Proc()  # type: ignore[assignment]
    sess.session_id = "sid"

    async def _request(method, params, timeout, on_update=None, **kwargs):
        sess.cancelled = True
        if on_update is not None:
            on_update({
                "sessionUpdate": "agent_message_chunk",
                "content": {
                    "type": "text",
                    "text": "The report says the launch was nominal.",
                },
            })
        return {
            "stopReason": "cancelled",
            "cancellationCategory": "PermissionRejected",
        }

    sess._request = _request  # type: ignore[method-assign]
    result = await sess.send("hi", 10)
    await asyncio.sleep(0)
    assert not result.ok
    assert result.reply == ""
    assert result.failure_class == "cancelled"
    assert result.error == "Turn cancelled."


async def test_service_uses_acp_warm_for_grok(tmp_path, monkeypatch):
    monkeypatch.setattr(acp_mod, "build_acp_args", _fake_args("ok"))
    config = BridgeConfig(
        provider_mode="live",
        data_dir=str(tmp_path / "data"),
        agents=[_profile(cwd=str(tmp_path))],
    )
    store = ConversationStore(config.db_path)
    await store.init()

    class _Runner:
        mock_mode = False

        async def run_turn(self, *a, **k):
            return TurnResult(ok=True, reply="should-not-headless")

    service = ChatService(config, store, _Runner())
    conv = await service.start_conversation("grok", Channel.WEB.value)
    result = await service.send(conv.id, "ping")
    await service.aclose()
    await store.close()

    assert result.ok and result.warm
    assert "acp-reply-1" in result.reply
    assert result.agent_session_id == "fake-acp-sid"
