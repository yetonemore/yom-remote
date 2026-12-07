"""Replay a durable run after the host process is gone.

Simulates the 2026-10-19 Laptop restart: a new app on the same SQLite file, no
adoption of the old worker. Temp DB only. Any sleeper started here is stopped
in finally; nothing else is killed.
"""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys

from fastapi.testclient import TestClient
from unittest.mock import AsyncMock

from agent_bridge.runtime.identity import pid_start_identity
from agent_bridge.runtime.reducer import RunSnapshot
from agent_bridge.runtime.types import FailureKind, SemanticState
from agent_bridge.store import ConversationStore
from agent_bridge.uplink import GatewayUplink
from agent_bridge.web.app import ORPHAN_TURN_NOTE, create_app


def _snap(conv_id: str, run_id: str, state: SemanticState, **kwargs) -> RunSnapshot:
    ended = kwargs.pop("ended_at", "")
    if state in {SemanticState.COMPLETED, SemanticState.INTERRUPTED} and not ended:
        ended = "2026-10-19T15:35:33Z"
    if state not in {SemanticState.COMPLETED, SemanticState.INTERRUPTED, SemanticState.FAILED,
                     SemanticState.CANCELLED, SemanticState.STALLED_VERIFIED}:
        ended = ""
    return RunSnapshot(
        run_id=run_id,
        conversation_id=conv_id,
        generation=int(kwargs.pop("generation", 1)),
        kind="grok",
        surface="grok",
        mode="headless",
        semantic_state=state,
        failure_kind=kwargs.pop("failure_kind", FailureKind.NONE),
        pid=kwargs.pop("pid", None),
        pid_start=kwargs.pop("pid_start", ""),
        started_at="2026-10-19T15:16:34Z",
        updated_at="2026-10-19T15:23:57Z",
        ended_at=ended,
        summary=kwargs.pop("summary", ""),
        orphan_possible=kwargs.pop("orphan_possible", False),
    )


async def _seed_open(config, run_id: str, *, pid=None, pid_start="", reply: str = ""):
    store = ConversationStore(config.db_path)
    await store.init()
    conv = await store.create_conversation("grok", "web", "mid-run")
    await store.add_message(conv.id, "user", "keep going", run_id=run_id)
    if reply:
        await store.add_message(conv.id, "agent", reply, run_id=run_id)
        await store.upsert_runtime_run(_snap(
            conv.id, run_id, SemanticState.COMPLETED, pid=pid, pid_start=pid_start,
        ))
    else:
        await store.upsert_runtime_run(_snap(
            conv.id, run_id, SemanticState.THINKING, pid=pid, pid_start=pid_start,
        ))
    await store.close()
    return conv.id


def _rpc(service, op: str, payload: dict) -> dict:
    async def _call():
        up = GatewayUplink(service.config, service)
        up._ws = AsyncMock()
        await up._handle_message(json.dumps({
            "type": "rpc_request",
            "request_id": "replay-1",
            "op": op,
            "payload": payload,
        }))
        return json.loads(up._ws.send.call_args.args[0])

    return asyncio.run(_call())


def _boot(config):
    return TestClient(create_app(config, skip_auth=True))


def _stop_child(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5)


def test_replay_after_restart_returns_interrupted_run_and_orphan_note(config):
    run_id = "old-interrupted"
    conv_id = asyncio.run(_seed_open(config, run_id))
    with _boot(config) as client:
        service = client.app.state.service
        assert service.runtime.current_run_identity(conv_id).get("run_id") in ("", None)
        assert service.runtime.has_open_run(conv_id) is False
        result = _rpc(service, "run.replay", {
            "conversation_id": conv_id, "after_id": 0, "run_identity": run_id,
        })
    assert result["status"] == 200
    body = result["payload"]
    assert body["state"] == "interrupted"
    assert body["running"] is False
    assert body["run_identity"] == run_id
    assert body["run"]["semantic_state"] == "interrupted"
    texts = [m["content"] for m in body["messages"]]
    assert any(ORPHAN_TURN_NOTE in text for text in texts)
    assert any("keep going" == text for text in texts)


def test_replay_after_restart_returns_flushed_reply_as_completed(config):
    run_id = "old-completed"
    reply = "FLUSHED_REPLY_BEFORE_RESTART"
    conv_id = asyncio.run(_seed_open(config, run_id, reply=reply))
    with _boot(config) as client:
        service = client.app.state.service
        result = _rpc(service, "run.replay", {
            "conversation_id": conv_id, "after_id": 0, "run_identity": run_id,
        })
    assert result["status"] == 200
    body = result["payload"]
    assert body["state"] == "completed"
    assert body["running"] is False
    assert body["run"]["semantic_state"] == "completed"
    texts = [m["content"] for m in body["messages"]]
    assert reply in texts
    assert all(ORPHAN_TURN_NOTE not in text for text in texts)


async def test_unknown_run_while_another_is_live_is_409(service):
    conv = await service.start_conversation("grok", "web")
    service.runtime.begin(conv.id, run_id="newer-run", kind="grok")
    await service.store.add_message(conv.id, "agent", "newer result", run_id="newer-run")
    up = GatewayUplink(service.config, service)
    up._ws = AsyncMock()
    await up._handle_message(json.dumps({
        "type": "rpc_request", "request_id": "stale",
        "op": "run.replay",
        "payload": {"conversation_id": conv.id, "after_id": 0, "run_identity": "missing-run"},
    }))
    result = json.loads(up._ws.send.call_args.args[0])
    assert result["status"] == 409
    assert "newer result" not in json.dumps(result)


async def test_unknown_run_with_no_live_run_is_not_a_conflict(service):
    conv = await service.start_conversation("grok", "web")
    up = GatewayUplink(service.config, service)
    up._ws = AsyncMock()
    await up._handle_message(json.dumps({
        "type": "rpc_request", "request_id": "gone",
        "op": "run.replay",
        "payload": {"conversation_id": conv.id, "after_id": 0, "run_identity": "missing-run"},
    }))
    result = json.loads(up._ws.send.call_args.args[0])
    assert result["status"] == 404
    assert "missing-run" not in json.dumps(result.get("payload", {}).get("messages", []))


async def test_known_durable_run_replays_while_a_different_run_is_live(service):
    conv = await service.start_conversation("grok", "web")
    await service.store.add_message(conv.id, "agent", "old reply", run_id="old-run")
    await service.store.upsert_runtime_run(_snap(conv.id, "old-run", SemanticState.COMPLETED))
    service.runtime.begin(conv.id, run_id="newer-run", kind="grok")
    await service.store.add_message(conv.id, "agent", "newer result", run_id="newer-run")
    up = GatewayUplink(service.config, service)
    up._ws = AsyncMock()
    await up._handle_message(json.dumps({
        "type": "rpc_request", "request_id": "old",
        "op": "run.replay",
        "payload": {"conversation_id": conv.id, "after_id": 0, "run_identity": "old-run"},
    }))
    result = json.loads(up._ws.send.call_args.args[0])
    assert result["status"] == 200
    assert result["payload"]["state"] == "completed"
    assert [m["content"] for m in result["payload"]["messages"]] == ["old reply"]


def test_live_child_is_reported_orphan_possible_and_not_adopted_or_reaped(config):
    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(180)"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        token = pid_start_identity(proc.pid)
        assert token
        run_id = "live-orphan"
        conv_id = asyncio.run(_seed_open(
            config, run_id, pid=proc.pid, pid_start=token,
        ))
        config.orphan_child_stop = False
        with _boot(config) as client:
            service = client.app.state.service
            assert service.runtime.has_open_run(conv_id) is False
            assert proc.poll() is None
            result = _rpc(service, "run.replay", {
                "conversation_id": conv_id, "after_id": 0, "run_identity": run_id,
            })
            status = _rpc(service, "turn.get", {
                "conversation_id": conv_id, "run_identity": run_id,
            })
            http = client.get(f"/api/v1/conversations/{conv_id}/turn")
        assert result["status"] == 200
        assert result["payload"]["state"] == "interrupted"
        assert result["payload"]["orphan_possible"] is True
        assert result["payload"]["pid"] == proc.pid
        assert result["payload"]["run"]["pid"] == proc.pid
        assert status["status"] == 200
        assert status["payload"]["orphan_possible"] is True
        assert status["payload"]["pid"] == proc.pid
        body = http.json()
        last = body.get("last_run") or {}
        assert last.get("orphan_possible") is True
        assert last.get("pid") == proc.pid
        assert proc.poll() is None
    finally:
        _stop_child(proc)


def test_reused_pid_is_not_reported_as_our_orphan(config):
    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(180)"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        run_id = "reused-pid"
        conv_id = asyncio.run(_seed_open(
            config, run_id, pid=proc.pid, pid_start="not-this-process",
        ))
        config.orphan_child_stop = False
        with _boot(config) as client:
            service = client.app.state.service
            result = _rpc(service, "run.replay", {
                "conversation_id": conv_id, "after_id": 0, "run_identity": run_id,
            })
        assert result["status"] == 200
        assert result["payload"]["orphan_possible"] is False
        assert proc.poll() is None
    finally:
        _stop_child(proc)


def test_live_peer_open_run_is_not_reported_finished(config):
    """A thinking/tool_running row owned by another live pid stays open.

    Startup must not interrupt it, and replay must not say running: false.
    The sleeper is this test's child and is stopped in finally.
    """
    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(180)"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        conv_id = asyncio.run(_seed_peer_open(config, proc.pid))
        config.orphan_child_stop = False
        with _boot(config) as client:
            service = client.app.state.service
            for run_id, state in (
                ("peer-thinking", "thinking"),
                ("peer-tool", "tool_running"),
            ):
                snap = asyncio.run(service.store.get_runtime_run(run_id))
                assert snap.semantic_state.value == state
                result = _rpc(service, "run.replay", {
                    "conversation_id": conv_id, "after_id": 0, "run_identity": run_id,
                })
                assert result["status"] == 409
                assert result["payload"].get("running") is not False
                assert "messages" not in result["payload"]
        assert proc.poll() is None
    finally:
        _stop_child(proc)


async def _seed_peer_open(config, peer_pid: int) -> str:
    store = ConversationStore(config.db_path)
    await store.init()
    store.bridge_pid = peer_pid
    conv = await store.create_conversation("grok", "web", "peer-live")
    await store.add_message(conv.id, "user", "still thinking", run_id="peer-thinking")
    await store.upsert_runtime_run(_snap(
        conv.id, "peer-thinking", SemanticState.THINKING,
    ))
    await store.add_message(conv.id, "user", "still in a tool", run_id="peer-tool")
    await store.upsert_runtime_run(_snap(
        conv.id, "peer-tool", SemanticState.TOOL_RUNNING,
    ))
    await store.close()
    return conv.id


async def test_replay_terminal_fields_agree(service):
    """state and run.semantic_state stay the same, including after a bubble."""
    conv = await service.start_conversation("grok", "web")
    cases = (
        ("agree-interrupted", SemanticState.INTERRUPTED, "partial answer"),
        ("agree-completed", SemanticState.COMPLETED, "full answer"),
        ("agree-failed", SemanticState.FAILED, ""),
    )
    for run_id, state, reply in cases:
        await service.store.add_message(conv.id, "user", "question", run_id=run_id)
        if reply:
            await service.store.add_message(conv.id, "agent", reply, run_id=run_id)
        await service.store.upsert_runtime_run(_snap(conv.id, run_id, state))
        up = GatewayUplink(service.config, service)
        up._ws = AsyncMock()
        await up._handle_message(json.dumps({
            "type": "rpc_request", "request_id": run_id,
            "op": "run.replay",
            "payload": {
                "conversation_id": conv.id, "after_id": 0, "run_identity": run_id,
            },
        }))
        result = json.loads(up._ws.send.call_args.args[0])
        assert result["status"] == 200
        body = result["payload"]
        assert body["running"] is False
        assert body["state"] == state.value
        assert body["run"]["semantic_state"] == state.value
        assert body["state"] == body["run"]["semantic_state"]


def test_orphan_stop_flag_on_does_not_reap_inside_min_age(config):
    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(180)"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        token = pid_start_identity(proc.pid)
        assert token
        run_id = "young-orphan"
        conv_id = asyncio.run(_seed_open(
            config, run_id, pid=proc.pid, pid_start=token,
        ))
        config.orphan_child_stop = True
        with _boot(config) as client:
            service = client.app.state.service
            result = _rpc(service, "run.replay", {
                "conversation_id": conv_id, "after_id": 0, "run_identity": run_id,
            })
        assert proc.poll() is None
        assert result["status"] == 200
        assert result["payload"]["orphan_possible"] is True
        assert result["payload"]["pid"] == proc.pid
    finally:
        _stop_child(proc)
