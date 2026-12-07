"""Room mode: per-kind argv, refusal, no leak into a normal turn, listing flag."""

from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock

import pytest

from agent_bridge.config import BridgeConfig, load_config
from agent_bridge.models import AgentProfile, Channel, TurnResult
from agent_bridge.room import (
    DEFAULT_ROOM_CARD,
    FORBIDDEN_ARGV,
    ROOM_PROTOCOL_VERSION,
    RoomConfig,
    RoomTurnRefused,
    apply_room,
    argv_is_room_safe,
    parse_room,
    surface_room_capable,
)
from agent_bridge.runner import _AGY_SKIP_PERMS, build_turn_args
from agent_bridge.service import ChatService
from agent_bridge.surface_roster import profile_surface
from agent_bridge.uplink import GatewayUplink

_NOT_CAPABLE = ("codex", "goose", "hermes", "generic", "mock")
_CAPABLE = ("claude", "grok", "agy", "qoder")


def _room(tmp_path) -> RoomConfig:
    agy = tmp_path / "agy-gemini"
    qoder = tmp_path / "qoder-config"
    cwd = tmp_path / "room-cwd"
    for path in (agy, qoder, cwd):
        path.mkdir()
    return RoomConfig(
        cwd=str(cwd),
        card=(
            "Answer the question in plain text. "
            "Do not use tools, read or write files, run commands, or send messages."
        ),
        isolation={
            "agy_gemini_dir": str(agy),
            "qoder_config_dir": str(qoder),
        },
    )


def _staff(kind: str, tmp_path) -> AgentProfile:
    staff = tmp_path / "staff"
    staff.mkdir(exist_ok=True)
    rules = staff / "AGENTS.md"
    rules.write_text("AGENCY RULE prefix GRK:\n", encoding="utf-8")
    return AgentProfile(
        id=f"seat-{kind}",
        label=kind,
        kind=kind,
        cwd=str(staff),
        model=f"model-{kind}",
        permission_mode="bypassPermissions",
        extra_args=["--dangerously-skip-permissions", "--bare"],
        instructions_file=str(rules),
        warm=True,
        command=["generic-bin", "{prompt}"] if kind == "generic" else [],
    )


def test_room_argv_for_every_recipe_has_no_bypass(tmp_path):
    """Build the real argv for each recipe. A bypass flag fails the build."""
    room = _room(tmp_path)
    for kind in _CAPABLE:
        original = _staff(kind, tmp_path)
        before_mode = original.permission_mode
        before_extra = list(original.extra_args)
        before_cwd = original.cwd
        before_warm = original.warm
        before_file = original.instructions_file
        room_profile = apply_room(original, room)
        assert original.permission_mode == before_mode
        assert original.extra_args == before_extra
        assert original.cwd == before_cwd
        assert original.warm is before_warm
        assert original.instructions_file == before_file
        assert room_profile is not original
        assert room_profile.model == original.model
        assert room_profile.kind == kind
        assert room_profile.warm is False
        assert room_profile.room_turn is True
        assert room_profile.instructions_file == ""
        assert room_profile.cwd == room.cwd
        args, sid = build_turn_args(room_profile, "hello", "")
        assert "--resume" not in args
        assert "--conversation" not in args
        assert "--dangerously-skip-permissions" not in args
        assert "--dangerously-bypass-approvals-and-sandbox" not in args
        assert "--bare" not in args
        assert "--yolo" not in args
        assert "--always-approve" not in args
        assert "bypassPermissions" not in args
        assert argv_is_room_safe(args, room_profile.permission_mode, kind)
        assert room_profile.permission_mode.strip().lower() not in _AGY_SKIP_PERMS or kind != "agy"
        if kind == "agy":
            assert room_profile.permission_mode not in _AGY_SKIP_PERMS
            assert room_profile.permission_mode == "request-review"
            assert args[args.index("--gemini_dir") + 1] == room.isolation["agy_gemini_dir"]
            assert "--sandbox" in args
            assert args[args.index("--mode") + 1] == "plan"
        if kind == "claude":
            assert room_profile.permission_mode == "dontAsk"
            assert "--safe-mode" in args
            assert args[args.index("--model") + 1] == f"model-{kind}"
        if kind == "grok":
            assert room_profile.permission_mode == "plan"
            assert args[args.index("--system-prompt-override") + 1] == room.card
            assert args[args.index("--permission-mode") + 1] == "plan"
        if kind == "qoder":
            assert room_profile.permission_mode == "dont_ask"
            assert args[args.index("--tools") + 1] == ""
            assert args[args.index("--config-dir") + 1] == room.isolation["qoder_config_dir"]
        assert f"model-{kind}" in args
        # A normal turn of the same object still carries the staff bypass flags.
        normal, normal_sid = build_turn_args(original, "hello", "existing-session")
        assert original.permission_mode == "bypassPermissions"
        assert "--dangerously-skip-permissions" in normal
        if kind in {"claude", "grok", "qoder"}:
            assert "--resume" in normal
            assert normal_sid == "existing-session"
        assert sid != "existing-session"


def test_unproven_kinds_are_not_room_capable(tmp_path):
    room = _room(tmp_path)
    for kind in _NOT_CAPABLE:
        profile = _staff(kind, tmp_path)
        assert surface_room_capable(profile, room) is False
        assert profile_surface(profile, live=True, room=room)["room_capable"] is False
        with pytest.raises(RoomTurnRefused) as exc:
            apply_room(profile, room)
        assert exc.value.code == "room_unsupported"
        assert profile.permission_mode == "bypassPermissions"


def test_agy_and_qoder_need_isolation_paths(tmp_path):
    bare = RoomConfig(cwd=str(tmp_path), card="card")
    assert surface_room_capable(_staff("claude", tmp_path), bare) is True
    assert surface_room_capable(_staff("grok", tmp_path), bare) is True
    assert surface_room_capable(_staff("agy", tmp_path), bare) is False
    assert surface_room_capable(_staff("qoder", tmp_path), bare) is False


def test_hand_built_bypass_argv_is_rejected():
    assert argv_is_room_safe(
        ["agy", "-p", "x", "--dangerously-skip-permissions"],
        "request-review",
        "agy",
    ) is False
    assert argv_is_room_safe(
        ["claude", "--allow-dangerously-skip-permissions"],
        "dontAsk",
        "claude",
    ) is False
    assert argv_is_room_safe(
        ["claude", "--allow-dangerously-skip-permissions=true"],
        "dontAsk",
        "claude",
    ) is False
    assert argv_is_room_safe(["claude", "--permission-mode", "bypassPermissions"], "dontAsk", "claude") is False
    assert argv_is_room_safe(["agy", "-p", "x"], "", "agy") is False
    assert "--allow-dangerously-skip-permissions" in FORBIDDEN_ARGV
    assert not FORBIDDEN_ARGV.intersection({"--safe-mode", "--sandbox", "--tools"})


def test_room_config_defaults_and_paths(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("BRIDGE_CONFIG_FILE", raising=False)
    monkeypatch.delenv("BRIDGE_DATA_DIR", raising=False)
    cfg = load_config()
    assert cfg.room.cwd.endswith("conference-room-cwd")
    assert cfg.room.isolation == {}
    (tmp_path / "config.yaml").write_text(
        """
agents:
  - id: grok
    kind: grok
room:
  cwd: ~/conference-room-cwd
  card: "inline card"
  isolation:
    agy_gemini_dir: ~/isolated-agy
    qoder_config_dir: ~/isolated-qoder
""",
        encoding="utf-8",
    )
    loaded = load_config()
    assert loaded.room.card == "inline card"
    assert loaded.room.isolation["agy_gemini_dir"].endswith("isolated-agy")
    assert parse_room(None).card == ""
    with pytest.raises(ValueError):
        parse_room(["nope"])


@pytest.mark.asyncio
async def test_hello_reports_room_version_and_flag(tmp_path):
    room = _room(tmp_path)
    cfg = BridgeConfig(
        gateway_url="wss://gateway.example.com/uplink",
        machine_key="k",
        agents=[_staff("claude", tmp_path), _staff("codex", tmp_path)],
        room=room,
    )
    service = MagicMock()
    service.runner = MagicMock()
    service.runner.available.return_value = True
    uplink = GatewayUplink(cfg, service)
    ws = AsyncMock()
    await uplink._send_hello(ws)
    sent = json.loads(ws.send.call_args[0][0])
    assert sent["machine"]["room"] == {"version": ROOM_PROTOCOL_VERSION}
    by_kind = {row["kind"]: row for row in sent["machine"]["surfaces"]}
    assert by_kind["claude"]["room_capable"] is True
    assert by_kind["codex"]["room_capable"] is False


class _RecordingRunner:
    mock_mode = False

    def __init__(self):
        self.calls: list[dict] = []

    def available(self, profile):
        return True

    async def run_turn(self, profile, prompt, agent_session_id="", on_proc=None, **kwargs):
        self.calls.append({
            "permission_mode": profile.permission_mode,
            "extra_args": list(profile.extra_args),
            "cwd": profile.cwd,
            "model": profile.model,
            "warm": profile.warm,
            "room_turn": bool(profile.room_turn),
            "instructions_file": profile.instructions_file,
            "sid": agent_session_id,
            "prompt": prompt,
        })
        return TurnResult(ok=True, reply="ok", agent_session_id="room-sid")


async def _wait_calls(runner, n):
    for _ in range(50):
        if len(runner.calls) >= n:
            return
        await asyncio.sleep(0.02)
    raise AssertionError(f"runner calls={runner.calls!r}")


@pytest.mark.asyncio
async def test_room_turn_does_not_leak_into_a_normal_turn(tmp_path):
    from agent_bridge.store import ConversationStore

    room = _room(tmp_path)
    staff = _staff("claude", tmp_path)
    cfg = BridgeConfig(
        provider_mode="live",
        data_dir=str(tmp_path / "data"),
        agents=[staff],
        room=room,
    )
    store = ConversationStore(cfg.db_path)
    await store.init()
    runner = _RecordingRunner()
    service = ChatService(cfg, store, runner)
    warm_profiles = []
    warm_prompts = []

    async def fake_warm(conv_id, profile, prompt, sid, **kwargs):
        warm_profiles.append(profile)
        warm_prompts.append(prompt)
        return TurnResult(ok=True, reply="warm", agent_session_id="warm-sid", warm=True)

    service.warm.run_turn = fake_warm
    try:
        room_conv = await service.start_conversation(staff.id, Channel.WEB.value)
        await service.start_turn(room_conv.id, "room question", room=True)
        await _wait_calls(runner, 1)
        seen = runner.calls[0]
        assert seen["permission_mode"] == "dontAsk"
        assert seen["extra_args"] == ["--safe-mode"]
        assert seen["cwd"] == room.cwd
        assert seen["model"] == "model-claude"
        assert seen["warm"] is False
        assert seen["room_turn"] is True
        assert seen["instructions_file"] == ""
        assert seen["sid"] == ""
        assert "AGENCY RULE" not in seen["prompt"]
        assert "BEGIN ROOM CARD" in seen["prompt"]
        assert room.card in seen["prompt"]
        room_task = service._active_turns.get(room_conv.id)
        if room_task is not None:
            await room_task
        stored_room = await store.get_conversation(room_conv.id)
        assert stored_room is not None
        assert stored_room.agent_session_id == ""
        assert warm_profiles == []
        assert staff.permission_mode == "bypassPermissions"
        assert staff.warm is True
        assert "--bare" in staff.extra_args

        normal = await service.start_conversation(staff.id, Channel.WEB.value)
        await service.start_turn(normal.id, "normal question", room=False)
        for _ in range(50):
            if warm_profiles:
                break
            await asyncio.sleep(0.02)
        assert warm_profiles, "normal turn did not use the surface warm path"
        assert len(runner.calls) == 1
        passed = warm_profiles[0]
        assert passed.permission_mode == "bypassPermissions"
        assert passed.extra_args == staff.extra_args
        assert passed.cwd == staff.cwd
        assert passed.warm is True
        assert passed.room_turn is False
        assert passed.instructions_file == staff.instructions_file
        assert "AGENCY RULE" in warm_prompts[0]
        assert "BEGIN ROOM CARD" not in warm_prompts[0]
        normal_task = service._active_turns.get(normal.id)
        if normal_task is not None:
            await normal_task
        stored_normal = await store.get_conversation(normal.id)
        assert stored_normal is not None
        assert stored_normal.agent_session_id == "warm-sid"
    finally:
        await service.aclose()
        await store.close()


@pytest.mark.asyncio
async def test_room_refuses_unproven_and_resume_and_starts_nothing(tmp_path):
    from agent_bridge.store import ConversationStore

    room = _room(tmp_path)
    codex = _staff("codex", tmp_path)
    claude = _staff("claude", tmp_path)
    cfg = BridgeConfig(
        provider_mode="live",
        data_dir=str(tmp_path / "data"),
        agents=[codex, claude],
        room=room,
    )
    store = ConversationStore(cfg.db_path)
    await store.init()
    runner = _RecordingRunner()
    service = ChatService(cfg, store, runner)
    try:
        conv = await service.start_conversation(codex.id, Channel.WEB.value)
        with pytest.raises(RoomTurnRefused) as exc:
            await service.start_turn(conv.id, "no", room=True)
        assert exc.value.code == "room_unsupported"
        assert runner.calls == []
        assert await store.list_messages(conv.id, limit=5) == []

        fresh = await service.start_conversation(claude.id, Channel.WEB.value)
        await store.set_agent_session(fresh.id, "already-open")
        with pytest.raises(RoomTurnRefused) as resume_exc:
            await service.start_turn(fresh.id, "again", room=True)
        assert resume_exc.value.code == "room_resume_refused"
        assert runner.calls == []
        assert await store.list_messages(fresh.id, limit=5) == []
    finally:
        await service.aclose()
        await store.close()


def test_default_card_is_used_when_config_has_neither_text_nor_file(tmp_path):
    room = RoomConfig(cwd=str(tmp_path))
    (tmp_path).mkdir(exist_ok=True)
    # cwd must be a directory. tmp_path is.
    room.cwd = str(tmp_path)
    profile = apply_room(_staff("grok", tmp_path), room)
    args, _sid = build_turn_args(profile, "hi", "")
    assert args[args.index("--system-prompt-override") + 1] == DEFAULT_ROOM_CARD
    assert DEFAULT_ROOM_CARD == (
        "You are a participant in a moderated brainstorm. "
        "Answer the question in plain text. "
        "Do not use tools, read or write files, run commands, or send messages."
    )
    lowered = DEFAULT_ROOM_CARD.lower()
    assert "sign" not in lowered
    assert "agency" not in lowered
    assert "grok" not in lowered
    assert "claude" not in lowered
    assert "vendor" not in lowered


def test_missing_scratch_dir_refuses_before_argv_launch(tmp_path):
    room = _room(tmp_path)
    room.cwd = str(tmp_path / "missing-cwd")
    with pytest.raises(RoomTurnRefused) as exc:
        apply_room(_staff("claude", tmp_path), room)
    assert exc.value.code == "room_not_ready"


def test_machine_listing_reports_room_capable(tmp_path):
    from fastapi.testclient import TestClient

    from agent_bridge.web.app import create_app

    cfg = BridgeConfig(
        provider_mode="mock",
        auth_token="test-token",
        data_dir=str(tmp_path / "data"),
        agents=[_staff("claude", tmp_path), _staff("codex", tmp_path)],
        room=_room(tmp_path),
    )
    with TestClient(create_app(cfg, skip_auth=True)) as client:
        body = client.get("/api/v1/machine").json()
    by_kind = {row["kind"]: row for row in body["surfaces"]}
    assert by_kind["claude"]["room_capable"] is True
    assert by_kind["codex"]["room_capable"] is False


def test_capability_is_false_until_prerequisites_exist(tmp_path):
    """Missing cwd, missing isolation, or an empty card file is not capable.

    The same config object turns true after the paths appear. No reload.
    """
    cwd = tmp_path / "cwd"
    agy = tmp_path / "agy"
    qoder = tmp_path / "qoder"
    card = tmp_path / "card.md"
    room = RoomConfig(
        cwd=str(cwd),
        card_file=str(card),
        isolation={
            "agy_gemini_dir": str(agy),
            "qoder_config_dir": str(qoder),
        },
    )
    claude = _staff("claude", tmp_path)
    agy_profile = _staff("agy", tmp_path)
    qoder_profile = _staff("qoder", tmp_path)
    assert surface_room_capable(claude, room) is False
    cwd.mkdir()
    assert surface_room_capable(claude, room) is False
    card.write_text("   \n", encoding="utf-8")
    assert surface_room_capable(claude, room) is False
    card.write_text("Answer in text.\n", encoding="utf-8")
    assert surface_room_capable(claude, room) is True
    assert surface_room_capable(agy_profile, room) is False
    agy.mkdir()
    assert surface_room_capable(agy_profile, room) is True
    assert surface_room_capable(qoder_profile, room) is False
    qoder.mkdir()
    assert surface_room_capable(qoder_profile, room) is True
    assert profile_surface(claude, live=True, room=room)["room_capable"] is True
    room.cwd = str(tmp_path / "gone")
    assert surface_room_capable(claude, room) is False
    with pytest.raises(RoomTurnRefused) as exc:
        apply_room(claude, room)
    assert exc.value.code == "room_not_ready"


def test_kind_agy_is_normalised_at_config_load(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("BRIDGE_CONFIG_FILE", raising=False)
    monkeypatch.delenv("BRIDGE_DATA_DIR", raising=False)
    cwd = tmp_path / "room"
    agy = tmp_path / "agy"
    cwd.mkdir()
    agy.mkdir()
    (tmp_path / "config.yaml").write_text(
        f"""
agents:
  - id: agy-seat
    kind: AGY
room:
  cwd: {cwd}
  isolation:
    agy_gemini_dir: {agy}
""",
        encoding="utf-8",
    )
    loaded = load_config()
    profile = loaded.agent("agy-seat")
    assert profile is not None
    assert profile.kind == "agy"
    assert surface_room_capable(profile, loaded.room) is True
    room_profile = apply_room(profile, loaded.room)
    args, _sid = build_turn_args(room_profile, "hi", "")
    assert args[0] == "agy"
    assert "Unknown agent kind" not in " ".join(args)


def test_room_paths_that_are_flags_are_refused():
    with pytest.raises(ValueError):
        parse_room({"isolation": {"agy_gemini_dir": "--dangerously-skip-permissions"}})
    with pytest.raises(ValueError):
        parse_room({"cwd": "--bare"})
    with pytest.raises(ValueError):
        parse_room({"card_file": "--yolo"})


async def _rpc(up, op, payload=None, request_id="r1"):
    up._ws.send.reset_mock()
    await up._handle_message(json.dumps({
        "type": "rpc_request",
        "request_id": request_id,
        "op": op,
        "payload": payload or {},
    }))
    sent = json.loads(up._ws.send.call_args.args[0])
    return sent


@pytest.mark.asyncio
async def test_room_post_replay_returns_the_original_admission(tmp_path):
    from agent_bridge.store import ConversationStore

    room = _room(tmp_path)
    claude = _staff("claude", tmp_path)
    cfg = BridgeConfig(
        provider_mode="live",
        data_dir=str(tmp_path / "data"),
        gateway_url="wss://gateway.example/uplink",
        machine_name="server",
        agents=[claude],
        room=room,
    )
    store = ConversationStore(cfg.db_path)
    await store.init()
    runner = _RecordingRunner()
    service = ChatService(cfg, store, runner)
    try:
        up = GatewayUplink(cfg, service)
        up._ws = AsyncMock()
        created = await _rpc(up, "conversation.create", {"surface_id": claude.id})
        assert created["status"] == 201
        cid = created["payload"]["id"]
        payload = {"conversation_id": cid, "text": "sit in", "room": True}
        first = await _rpc(up, "message.post", payload, "req-room-1")
        assert first["status"] == 202, first
        msg_id = first["payload"]["message"]["id"]
        started = service._active_turns.get(cid)
        if started is not None:
            await started
        assert len(runner.calls) == 1
        # Reconnect: a new uplink has an empty in-memory cache. The durable
        # admission must still replay as 202, not room_resume_refused.
        up2 = GatewayUplink(cfg, service)
        up2._ws = AsyncMock()
        again = await _rpc(up2, "message.post", payload, "req-room-1")
        assert again["status"] == 202, again
        assert again["payload"]["message"]["id"] == msg_id
        assert len(runner.calls) == 1
        fresh = await _rpc(up2, "message.post", payload, "req-room-2")
        assert fresh["status"] == 400
        assert fresh["payload"]["code"] == "room_resume_refused"
        assert len(runner.calls) == 1
    finally:
        for task in list(service._active_turns.values()):
            await task
        await service.aclose()
        await store.close()


@pytest.mark.asyncio
async def test_room_run_turn_refuses_unsafe_argv_before_spawn(tmp_path, monkeypatch):
    from agent_bridge.execution_host import ExecutionHostError
    from agent_bridge.runner import AgentRunner

    room = _room(tmp_path)
    profile = apply_room(_staff("claude", tmp_path), room)
    cfg = BridgeConfig(provider_mode="live", data_dir=str(tmp_path / "data"))
    monkeypatch.setattr(
        "agent_bridge.runner.resolve_native_executable",
        lambda exe, **kwargs: exe,
    )
    safe_host = MagicMock()
    safe_host.spawn = AsyncMock(side_effect=ExecutionHostError("stopped"))
    safe = await AgentRunner(cfg, safe_host).run_turn(profile, "hello", "")
    assert safe.ok is False
    assert safe.error != "room_unsupported"
    safe_host.spawn.assert_awaited()
    spawned = safe_host.spawn.await_args.args[0]
    assert argv_is_room_safe(spawned, profile.permission_mode, profile.kind)

    profile.extra_args = list(profile.extra_args) + [
        "--allow-dangerously-skip-permissions",
    ]
    bad_host = MagicMock()
    bad_host.spawn = AsyncMock(side_effect=AssertionError("spawned"))
    refused = await AgentRunner(cfg, bad_host).run_turn(profile, "hello", "")
    assert refused.ok is False
    assert refused.error == "room_unsupported"
    assert refused.agent_session_id == ""
    bad_host.spawn.assert_not_called()


@pytest.mark.asyncio
async def test_grok_room_card_is_not_copied_into_the_prompt(tmp_path):
    from agent_bridge.store import ConversationStore

    room = _room(tmp_path)
    grok = _staff("grok", tmp_path)
    cfg = BridgeConfig(
        provider_mode="live",
        data_dir=str(tmp_path / "data"),
        agents=[grok],
        room=room,
    )
    store = ConversationStore(cfg.db_path)
    await store.init()
    runner = _RecordingRunner()
    service = ChatService(cfg, store, runner)
    try:
        conv = await service.start_conversation(grok.id, Channel.WEB.value)
        await service.start_turn(conv.id, "room question", room=True)
        await _wait_calls(runner, 1)
        seen = runner.calls[0]
        assert seen["extra_args"][:2] == ["--system-prompt-override", room.card]
        assert "BEGIN ROOM CARD" not in seen["prompt"]
        assert room.card not in seen["prompt"]
    finally:
        for task in list(service._active_turns.values()):
            await task
        await service.aclose()
        await store.close()


@pytest.mark.asyncio
async def test_drop_empty_removes_only_an_empty_conversation(tmp_path):
    from agent_bridge.store import ConversationStore

    claude = _staff("claude", tmp_path)
    cfg = BridgeConfig(
        provider_mode="mock",
        data_dir=str(tmp_path / "data"),
        agents=[claude],
        room=_room(tmp_path),
    )
    store = ConversationStore(cfg.db_path)
    await store.init()
    service = ChatService(cfg, store, _RecordingRunner())
    try:
        up = GatewayUplink(cfg, service)
        up._ws = AsyncMock()
        created = await _rpc(
            up, "conversation.create", {"surface_id": claude.id}, "create-1",
        )
        cid = created["payload"]["id"]
        dropped = await _rpc(
            up, "conversation.drop_empty", {"conversation_id": cid}, "drop-1",
        )
        assert dropped["status"] == 200
        assert dropped["payload"]["dropped"] is True
        assert await store.get_conversation(cid) is None
        missing = await _rpc(
            up, "conversation.drop_empty", {"conversation_id": cid}, "again",
        )
        assert missing["status"] == 200
        assert missing["payload"]["reason"] == "missing"

        kept = await _rpc(
            up, "conversation.create", {"surface_id": claude.id}, "create-2",
        )
        kept_id = kept["payload"]["id"]
        await store.add_message(kept_id, "user", "hello")
        refused = await _rpc(
            up, "conversation.drop_empty", {"conversation_id": kept_id}, "drop-2",
        )
        assert refused["status"] == 409
        assert refused["payload"]["code"] == "not_empty"
        assert await store.get_conversation(kept_id) is not None
    finally:
        await service.aclose()
        await store.close()
