"""Restart sweep for R2b receipts. Hermetic SQLite only. No live DB."""

import builtins
import json
import os
import socket
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import AsyncMock

from agent_bridge.admissions import AdmissionLedger
from agent_bridge.config import BridgeConfig
from agent_bridge.instance_lock import (
    BridgeAlreadyRunning,
    acquire_data_dir_lock,
)
from agent_bridge.models import AgentProfile, TurnResult
from agent_bridge.runner import AgentRunner
from agent_bridge.service import ChatService
from agent_bridge.store import ConversationStore
from agent_bridge.uplink import GatewayUplink
from agent_bridge.web.app import ORPHAN_TURN_NOTE

_ROOT = Path(__file__).resolve().parents[1]


def make_uplink(service):
    up = GatewayUplink(service.config, service)
    up._ws = AsyncMock()
    return up


async def call_rpc(up, op, payload, rid="rpc"):
    await up._handle_message(json.dumps({
        "type": "rpc_request",
        "request_id": rid,
        "op": op,
        "payload": payload,
    }))
    return json.loads(up._ws.send.call_args.args[0])


async def drain(service):
    import asyncio

    tasks = list(service._active_turns.values())
    if tasks:
        await asyncio.wait_for(asyncio.gather(*tasks), 5)


async def test_restart_mid_turn_keeps_retry_note_and_accepts_next_post(
    service, config, store, monkeypatch
):
    """Dead owner's open turn becomes interrupted. Retry note stays.

    The next post is a new turn. The old turn is not run again.
    """
    conv = await service.start_conversation("grok", "web")
    dead = AdmissionLedger(config.db_path, owner_id="previous-process")
    receipt, created = await dead.reserve(
        conv.id, "mid turn", turn_id="turn-dead"
    )
    assert created
    await dead.mark_running("turn-dead")
    assert receipt["state"] == "admitted"

    async def old_runner(*_args, **_kwargs):
        raise AssertionError("dead owner turn was re-run")

    monkeypatch.setattr(service.runner, "run_turn", old_runner)
    calls = []

    async def new_runner(_profile, prompt, agent_session_id="", **_kwargs):
        calls.append(prompt)
        return TurnResult(
            ok=True, reply="new reply", agent_session_id=agent_session_id or "fresh"
        )

    replacement = ChatService(config, store, AgentRunner(config))
    monkeypatch.setattr(replacement.runner, "run_turn", new_runner)
    try:
        assert await replacement.start() == 1
        sealed = await replacement.admissions.get("turn-dead")
        assert sealed["state"] == "interrupted"
        assert sealed["ended_reason"] == "owner_restarted"
        assert await replacement.start() == 0
        assert await replacement.admissions.get("turn-dead") == sealed
        assert calls == []

        recovered = await store.recover_orphaned_turns(ORPHAN_TURN_NOTE)
        assert recovered == [conv.id]
        notes = [
            m.content
            for m in await store.list_messages(conv.id)
            if m.role == "system"
        ]
        assert notes == [ORPHAN_TURN_NOTE]
        assert ORPHAN_TURN_NOTE.startswith("error:")

        up = make_uplink(replacement)
        state = await call_rpc(up, "turn.get", {
            "conversation_id": conv.id,
            "turn_identity": "turn-dead",
        })
        assert state["status"] == 200
        assert state["payload"]["state"] == "interrupted"
        assert state["payload"]["ended_reason"] == "owner_restarted"
        replay = await call_rpc(up, "run.replay", {
            "conversation_id": conv.id,
            "turn_identity": "turn-dead",
            "after_id": 0,
        }, rid="replay-dead")
        assert replay["status"] == 200
        assert replay["payload"]["state"] == "interrupted"
        assert replay["payload"]["running"] is False
        assert replay["payload"]["ended_reason"] == "owner_restarted"

        posted = await call_rpc(up, "message.post", {
            "conversation_id": conv.id,
            "text": "next work",
        }, rid="next-post")
        assert posted["status"] == 202
        await drain(replacement)
        assert calls == ["next work"]
        assert await replacement.admissions.run_ids("turn-dead") == ["turn-dead"]
        still = await replacement.admissions.get("turn-dead")
        assert still["state"] == "interrupted"
        messages = await store.list_messages(conv.id)
        assert [m.content for m in messages if m.role == "user"] == [
            "mid turn", "next work",
        ]
        assert [m.content for m in messages if m.role == "agent"] == ["new reply"]
        users = [m for m in messages if m.role == "user"]
        new_receipt = await replacement.admissions.for_message(users[-1].id)
        assert new_receipt["turn_id"] != "turn-dead"
        assert new_receipt["state"] == "completed"
    finally:
        await replacement.aclose()


async def test_live_foreign_owner_still_blocks_after_startup_sweep(
    service, config, store
):
    conv = await service.start_conversation("grok", "web")
    _receipt, created = await service.admissions.reserve(
        conv.id, "live", turn_id="live-turn"
    )
    assert created
    assert await service.start() == 0
    own = await service.admissions.get("live-turn")
    assert own["state"] == "admitted"
    assert own["owner_id"] == service.admissions.owner_id
    assert own["ended_reason"] == ""

    replacement = ChatService(config, store, AgentRunner(config))
    try:
        assert await replacement.start() == 0
        up = make_uplink(replacement)
        state = await call_rpc(up, "turn.get", {
            "conversation_id": conv.id,
            "turn_identity": "live-turn",
        })
        assert state["payload"]["state"] == "unknown"
        assert "ended_reason" not in state["payload"]
        blocked = await call_rpc(up, "message.post", {
            "conversation_id": conv.id,
            "text": "new work",
        }, rid="blocked")
        assert blocked["status"] == 409
        assert replacement._active_turns == {}
        kept = await replacement.admissions.get("live-turn")
        assert kept["state"] == "admitted"
        assert kept["owner_id"] == service.admissions.owner_id
        assert len(await store.list_messages(conv.id)) == 1
    finally:
        await replacement.aclose()


async def test_startup_sweep_is_idempotent(service, config, store):
    conv = await service.start_conversation("grok", "web")
    dead = AdmissionLedger(config.db_path, owner_id="gone-owner")
    await dead.reserve(conv.id, "open", turn_id="turn-open")
    await dead.mark_running("turn-open")
    replacement = ChatService(config, store, AgentRunner(config))
    try:
        assert await replacement.start() == 1
        first = await replacement.admissions.get("turn-open")
        assert first["state"] == "interrupted"
        assert first["ended_reason"] == "owner_restarted"
        assert await replacement.start() == 0
        assert await replacement.admissions.get("turn-open") == first
        assert [m.role for m in await store.list_messages(conv.id)] == ["user"]
    finally:
        await replacement.aclose()


def test_second_process_cannot_take_data_dir_lock(tmp_path):
    data = tmp_path / "data"
    acquire_data_dir_lock(str(data))
    # Same process already holds the lock. A second call must not fail.
    acquire_data_dir_lock(str(data))
    assert (data / ".bridge.lock").is_file()

    script = (
        "import sys\n"
        "from agent_bridge.instance_lock import ("
        "BridgeAlreadyRunning, acquire_data_dir_lock)\n"
        "try:\n"
        "    acquire_data_dir_lock(sys.argv[1])\n"
        "except BridgeAlreadyRunning as exc:\n"
        "    sys.stderr.write(str(exc))\n"
        "    raise SystemExit(86)\n"
        "raise SystemExit(0)\n"
    )
    env = os.environ.copy()
    env["PYTHONPATH"] = str(_ROOT / "src")
    proc = subprocess.run(
        [sys.executable, "-c", script, str(data)],
        cwd=str(_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 86, proc.stderr
    assert "already owns" in proc.stderr
    assert "Refusing to start" in proc.stderr
    assert isinstance(BridgeAlreadyRunning("x"), RuntimeError)


# Live bridge ports. A test server must not bind these.
_LIVE_PORTS = {8765, 8790, 8791}


def _free_port() -> int:
    for _ in range(20):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        if port not in _LIVE_PORTS:
            return port
    raise AssertionError("no free port outside the live bridge ports")


def _isolated_bridge_env(data: Path, port: int) -> dict:
    """Child env with no live bridge config, token, or data dir."""
    env = os.environ.copy()
    for key in list(env):
        if key.startswith(("BRIDGE_", "HERMES_", "AGENT_BRIDGE")):
            env.pop(key, None)
    env["PYTHONPATH"] = str(_ROOT / "src")
    env["PYTHONIOENCODING"] = "utf-8"
    env["BRIDGE_PROVIDER_MODE"] = "mock"
    env["BRIDGE_DATA_DIR"] = str(data)
    env["BRIDGE_AUTH_TOKEN"] = "test-token"
    env["BRIDGE_HOST"] = "127.0.0.1"
    env["BRIDGE_PORT"] = str(port)
    env["BRIDGE_REAP_ORPHANS"] = "0"
    return env


def _stop_process(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5)


def _wait_health(port: int, proc: subprocess.Popen, log_path: Path,
                 timeout: float = 30.0) -> None:
    url = f"http://127.0.0.1:{port}/health"
    deadline = time.monotonic() + timeout
    last = ""
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            text = log_path.read_text(encoding="utf-8", errors="replace")
            raise AssertionError(
                f"server exited {proc.returncode} before healthy on {port}:\n{text}"
            )
        try:
            with urllib.request.urlopen(url, timeout=1) as resp:
                if resp.status == 200:
                    return
        except Exception as exc:
            last = str(exc)
            time.sleep(0.2)
    text = log_path.read_text(encoding="utf-8", errors="replace")
    raise AssertionError(
        f"server never became healthy on {port}: {last}\n{text}"
    )


def _health_up(port: int) -> bool:
    try:
        with urllib.request.urlopen(
            f"http://127.0.0.1:{port}/health", timeout=1
        ) as resp:
            return resp.status == 200
    except (OSError, urllib.error.URLError):
        return False


async def test_missing_msvcrt_refuses_before_startup_sweep(tmp_path, monkeypatch):
    """No msvcrt on Windows: refuse, and do not seal a peer's open receipt."""
    data = tmp_path / "data"
    data.mkdir()
    db_path = data / "bridge.db"
    config = BridgeConfig(
        provider_mode="mock",
        auth_token="test-token",
        data_dir=str(data),
        agents=[
            AgentProfile(
                id="grok", label="Grok Build", kind="grok",
                permission_mode="dontAsk",
            )
        ],
    )
    store = ConversationStore(str(db_path))
    await store.init()
    await store.db.execute(
        """
        INSERT INTO turn_receipts (
            turn_id, conversation_id, message_id, owner_id, state,
            latest_run_id, request_key, fingerprint, created_at, updated_at,
            ended_reason
        ) VALUES (
            'peer-open', 'c-peer', 900001, 'live-peer-owner', 'admitted',
            '', NULL, '', 't', 't', ''
        )
        """
    )
    await store.db.commit()

    # Simulate the Windows branch only. Do not set os.name: on Linux that
    # makes pathlib instantiate WindowsPath and crashes pytest.
    monkeypatch.setattr(
        "agent_bridge.instance_lock._windows_lock_required",
        lambda: True,
    )
    real_import = builtins.__import__

    def blocked(name, globals=None, locals=None, fromlist=(), level=0):
        if name == "msvcrt":
            raise ImportError("msvcrt blocked for test")
        return real_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", blocked)
    service = ChatService(config, store, AgentRunner(config))
    try:
        try:
            await service.start()
            raised = None
        except BridgeAlreadyRunning as exc:
            raised = exc
        assert raised is not None
        message = str(raised)
        assert "msvcrt" in message
        assert "Refusing to start" in message
        assert "standard CPython" in message
        cur = await store.db.execute(
            "SELECT state, ended_reason FROM turn_receipts WHERE turn_id = ?",
            ("peer-open",),
        )
        row = await cur.fetchone()
        assert row["state"] == "admitted"
        assert row["ended_reason"] == ""
    finally:
        monkeypatch.setattr(builtins, "__import__", real_import)
        await service.aclose()
        await store.close()


def test_second_windows_process_is_refused_before_sweep(tmp_path):
    """A real second serve on the same data dir must not seal a peer receipt.

    Uses a temp data dir and two random loopback ports. Never 8765, 8790,
    or 8791.
    """
    data = tmp_path / "data"
    data.mkdir()
    port_a = _free_port()
    port_b = _free_port()
    while port_b == port_a:
        port_b = _free_port()
    assert port_a not in _LIVE_PORTS
    assert port_b not in _LIVE_PORTS
    cwd = str(tmp_path)
    log_path = tmp_path / "first-serve.log"
    log_file = open(log_path, "w", encoding="utf-8")
    first = subprocess.Popen(
        [
            sys.executable, "-m", "agent_bridge.cli", "serve",
            "--host", "127.0.0.1", "--port", str(port_a),
        ],
        cwd=cwd,
        env=_isolated_bridge_env(data, port_a),
        stdout=log_file,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        _wait_health(port_a, first, log_path)
        db_path = data / "bridge.db"
        assert db_path.is_file()
        con = sqlite3.connect(db_path, timeout=5)
        try:
            con.execute("PRAGMA busy_timeout=5000")
            con.execute(
                """
                INSERT INTO turn_receipts (
                    turn_id, conversation_id, message_id, owner_id, state,
                    latest_run_id, request_key, fingerprint, created_at,
                    updated_at, ended_reason
                ) VALUES (
                    'peer-open', 'c-peer', 900001, 'live-peer-owner',
                    'admitted', '', NULL, '', 't', 't', ''
                )
                """
            )
            con.commit()
        finally:
            con.close()

        second = subprocess.run(
            [
                sys.executable, "-m", "agent_bridge.cli", "serve",
                "--host", "127.0.0.1", "--port", str(port_b),
            ],
            cwd=cwd,
            env=_isolated_bridge_env(data, port_b),
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        combined = (second.stdout or "") + (second.stderr or "")
        assert second.returncode != 0, combined
        assert "Refusing to start" in combined, combined
        assert "already owns" in combined, combined
        assert not _health_up(port_b)
        assert _health_up(port_a)

        con = sqlite3.connect(db_path, timeout=5)
        try:
            con.row_factory = sqlite3.Row
            row = con.execute(
                "SELECT state, ended_reason FROM turn_receipts"
                " WHERE turn_id = ?",
                ("peer-open",),
            ).fetchone()
        finally:
            con.close()
        assert row["state"] == "admitted"
        assert row["ended_reason"] == ""
    finally:
        _stop_process(first)
        log_file.close()


async def test_prechange_receipt_table_gains_ended_reason_and_keeps_row(tmp_path):
    """A DB from the first receipt schema gains ended_reason and keeps its row."""
    data = tmp_path / "data"
    data.mkdir()
    path = data / "bridge.db"
    con = sqlite3.connect(path)
    con.executescript(
        """
        CREATE TABLE conversations (
            id TEXT PRIMARY KEY,
            agent_id TEXT NOT NULL,
            channel TEXT NOT NULL,
            title TEXT NOT NULL DEFAULT '',
            agent_session_id TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            conversation_id TEXT NOT NULL,
            role TEXT NOT NULL,
            content TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        CREATE TABLE turn_receipts (
            turn_id TEXT PRIMARY KEY,
            conversation_id TEXT NOT NULL,
            message_id INTEGER NOT NULL UNIQUE,
            owner_id TEXT NOT NULL,
            state TEXT NOT NULL,
            latest_run_id TEXT NOT NULL DEFAULT '',
            request_key TEXT UNIQUE,
            fingerprint TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE turn_run_membership (
            run_id TEXT PRIMARY KEY,
            turn_id TEXT NOT NULL,
            conversation_id TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        INSERT INTO conversations
            (id, agent_id, channel, title, agent_session_id, created_at, updated_at)
        VALUES ('c-old', 'grok', 'web', 'kept', '', 't', 't');
        INSERT INTO messages (conversation_id, role, content, created_at)
        VALUES ('c-old', 'user', 'pre-existing', 't');
        INSERT INTO turn_receipts (
            turn_id, conversation_id, message_id, owner_id, state,
            latest_run_id, request_key, fingerprint, created_at, updated_at
        ) VALUES (
            'old-turn', 'c-old', 1, 'previous-process', 'running',
            'old-turn', NULL, '', 't', 't'
        );
        INSERT INTO turn_run_membership (run_id, turn_id, conversation_id, created_at)
        VALUES ('old-turn', 'old-turn', 'c-old', 't');
        """
    )
    con.commit()
    cols = {
        row[1] for row in con.execute("PRAGMA table_info(turn_receipts)")
    }
    con.close()
    assert "ended_reason" not in cols

    store = ConversationStore(str(path))
    await store.init()
    try:
        cur = await store.db.execute("PRAGMA table_info(turn_receipts)")
        found = {row["name"] for row in await cur.fetchall()}
        assert "ended_reason" in found
        cur = await store.db.execute(
            "SELECT state, ended_reason FROM turn_receipts WHERE turn_id = ?",
            ("old-turn",),
        )
        row = await cur.fetchone()
        assert row["state"] == "running"
        assert row["ended_reason"] == ""
        assert [m.content for m in await store.list_messages("c-old")] == [
            "pre-existing"
        ]
        await store.db.commit()

        config = BridgeConfig(
            provider_mode="mock",
            auth_token="test-token",
            data_dir=str(data),
            agents=[
                AgentProfile(
                    id="grok", label="Grok Build", kind="grok",
                    permission_mode="dontAsk",
                )
            ],
        )
        service = ChatService(config, store, AgentRunner(config))
        try:
            assert await service.start() == 1
            receipt = await service.admissions.get("old-turn")
            assert receipt["state"] == "interrupted"
            assert receipt["ended_reason"] == "owner_restarted"
            assert await service.admissions.run_ids("old-turn") == ["old-turn"]
            assert await service.start() == 0
            assert await service.admissions.get("old-turn") == receipt
            assert [m.content for m in await store.list_messages("c-old")] == [
                "pre-existing"
            ]
        finally:
            await service.aclose()
    finally:
        await store.close()
