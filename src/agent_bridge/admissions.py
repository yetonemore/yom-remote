"""Durable turn-admission receipts (R2b).

One user message, the conversation title touch, the receipt, and the initial
run membership commit on a SQLite connection that is not the store's. A
store commit cannot split that transaction. No new dependencies. No prompt
or secret is copied onto the receipt; the message row holds the chat text.

A live foreign owner (another service still registered in this process)
keeps an open receipt open. Callers report that as ``unknown`` and must not
rerun it or take it over. At startup, after this process holds the data-dir
lock, open receipts whose owners are not registered here are sealed
``interrupted`` with ``ended_reason`` ``owner_restarted``. That state is
terminal, is not rerun, and does not block a new admission.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import aiosqlite


class AsyncReentrantLock:
    """One lock the same task may take again.

    ``reserve`` calls ``get`` while it still holds the write lock. A plain
    ``asyncio.Lock`` would deadlock that pair. Other tasks wait.
    """

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._owner: asyncio.Task | None = None
        self._depth = 0

    async def __aenter__(self) -> "AsyncReentrantLock":
        task = asyncio.current_task()
        if task is not None and self._owner is task:
            self._depth += 1
            return self
        await self._lock.acquire()
        self._owner = task
        self._depth = 1
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        self._depth -= 1
        if self._depth <= 0:
            self._owner = None
            self._depth = 0
            self._lock.release()

# New tables only. CREATE IF NOT EXISTS is safe on a database that already
# has conversations and messages.
ADMISSION_SCHEMA = """
CREATE TABLE IF NOT EXISTS turn_receipts (
    turn_id TEXT PRIMARY KEY,
    conversation_id TEXT NOT NULL,
    message_id INTEGER NOT NULL UNIQUE,
    owner_id TEXT NOT NULL,
    state TEXT NOT NULL,
    latest_run_id TEXT NOT NULL DEFAULT '',
    request_key TEXT UNIQUE,
    fingerprint TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    ended_reason TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_turn_receipts_conv_state
    ON turn_receipts(conversation_id, state);
CREATE TABLE IF NOT EXISTS turn_run_membership (
    run_id TEXT PRIMARY KEY,
    turn_id TEXT NOT NULL,
    conversation_id TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_turn_membership_turn
    ON turn_run_membership(turn_id);
"""

_OPEN_STATES = ("admitted", "running")
# Worker outcomes written after the terminal bubble. ``interrupted`` is not
# one of them: only the startup sweep writes it, and it never starts a run.
_TERMINAL_STATES = ("completed", "failed", "cancelled")
INTERRUPTED_STATE = "interrupted"
OWNER_RESTARTED = "owner_restarted"

# ChatService owners alive in this process. A receipt whose owner is absent
# belongs to a process that is gone (single-host SQLite, one bridge process).
_LIVE_OWNER_IDS: set[str] = set()


def note_live_owner(owner_id: str) -> None:
    """Register a service owner that is alive in this process."""
    if owner_id:
        _LIVE_OWNER_IDS.add(owner_id)


def drop_live_owner(owner_id: str) -> None:
    """Forget an owner after its service has closed.

    Process death drops every owner without calling this. The next process
    starts with an empty set.
    """
    _LIVE_OWNER_IDS.discard(owner_id)


async def ensure_admission_columns(db) -> None:
    """Add receipt columns shipped after the first R2b schema.

    ``CREATE TABLE IF NOT EXISTS`` does not change a table that already
    exists. Existing rows stay; ``ended_reason`` defaults to empty.
    """
    cur = await db.execute("PRAGMA table_info(turn_receipts)")
    rows = await cur.fetchall()
    cols: set[str] = set()
    for row in rows:
        if hasattr(row, "keys"):
            cols.add(row["name"])
        else:
            cols.add(row[1])
    if cols and "ended_reason" not in cols:
        await db.execute(
            "ALTER TABLE turn_receipts ADD COLUMN"
            " ended_reason TEXT NOT NULL DEFAULT ''"
        )


class ReceiptConflict(ValueError):
    """Same request_key stored with a different fingerprint (RPC 409)."""


class AdmissionBusy(ValueError):
    """An open receipt owned by another service instance blocks admission."""


def rpc_fingerprint(op, payload) -> str:
    """Canonical fingerprint for a gateway RPC. Matches the in-process cache."""
    return json.dumps([op, payload], sort_keys=True)


def gateway_request_key(config, request_id: str) -> str:
    """Scope a gateway request id by configured endpoint and machine.

    The same request id on another endpoint or machine is a different key.
    """
    endpoint = (getattr(config, "gateway_url", "") or "").strip()
    machine = getattr(config, "display_name", "") or ""
    if not isinstance(machine, str):
        machine = str(machine)
    return f"gw:{endpoint}\x1f{machine}\x1f{request_id}"


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _receipt(row) -> dict:
    reason = ""
    if hasattr(row, "keys") and "ended_reason" in row.keys():
        reason = row["ended_reason"] or ""
    return {
        "turn_id": row["turn_id"],
        "conversation_id": row["conversation_id"],
        "message_id": row["message_id"],
        "owner_id": row["owner_id"],
        "state": row["state"],
        "latest_run_id": row["latest_run_id"],
        "request_key": row["request_key"],
        "fingerprint": row["fingerprint"],
        "ended_reason": reason,
    }


class AdmissionLedger:
    """Receipts for one service instance (``owner_id``)."""

    def __init__(self, db_path: str, owner_id: str, lock=None):
        if not db_path:
            raise ValueError("db_path is required")
        if not owner_id:
            raise ValueError("owner_id is required")
        self.db_path = db_path
        self.owner_id = owner_id
        # Same lock as ConversationStore when the service wires them
        # together. Admission's second connection must not BEGIN IMMEDIATE
        # while the store connection is inside a write transaction.
        self._lock = lock if lock is not None else AsyncReentrantLock()

    def reported_state(self, receipt: dict) -> str:
        """How this instance should describe a stored receipt.

        Terminal states travel with the row, including ``interrupted``.
        An open row owned by someone else is ``unknown``: not rerun, not
        completed, not taken over.
        """
        state = receipt.get("state") or ""
        if state == INTERRUPTED_STATE:
            return INTERRUPTED_STATE
        if state in _OPEN_STATES and receipt.get("owner_id") != self.owner_id:
            return "unknown"
        return state

    async def _open(self) -> aiosqlite.Connection:
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        db = await aiosqlite.connect(self.db_path, isolation_level=None)
        db.row_factory = aiosqlite.Row
        await db.execute("PRAGMA busy_timeout=5000")
        await db.execute("PRAGMA journal_mode=WAL")
        # executescript commits first. Run it before BEGIN so a later
        # rollback still covers the message and the receipt together.
        await db.executescript(ADMISSION_SCHEMA)
        await ensure_admission_columns(db)
        return db

    async def reserve(
        self,
        conversation_id: str,
        text: str,
        *,
        turn_id: str,
        request_key: str | None = None,
        fingerprint: str = "",
        allow_queue: bool = False,
    ) -> tuple[dict, bool]:
        """Atomically store the user message, title touch, receipt, membership.

        Returns ``(receipt, created)``. A matching request_key is returned
        without a new message and without consulting the owner/busy rule.
        ``allow_queue`` does not bypass a foreign open receipt; same-owner
        queueing stays in ChatService.
        """
        if not turn_id or not str(turn_id).strip():
            raise ValueError("turn_id is required")
        turn_id = str(turn_id).strip()
        key = (request_key or "").strip() or None
        fingerprint = fingerprint or ""
        db = await self._open()
        try:
            await db.execute("BEGIN IMMEDIATE")
            try:
                if key is not None:
                    existing = await self._by_key(db, key)
                    if existing is not None:
                        if existing["fingerprint"] != fingerprint:
                            raise ReceiptConflict(
                                "request_id reused with different payload"
                            )
                        await db.rollback()
                        return existing, False
                if await self._foreign_open(db, conversation_id):
                    raise AdmissionBusy(
                        "open receipt from another service instance"
                    )
                cur = await db.execute(
                    "SELECT id, title FROM conversations WHERE id = ?",
                    (conversation_id,),
                )
                conv = await cur.fetchone()
                if conv is None:
                    raise ValueError("Conversation not found")
                now = _now()
                title = (text or "").strip()[:80]
                cur = await db.execute(
                    "INSERT INTO messages"
                    " (conversation_id, role, content, created_at,"
                    "  usage_json, run_id)"
                    " VALUES (?, 'user', ?, ?, '', '')",
                    (conversation_id, text, now),
                )
                message_id = int(cur.lastrowid or 0)
                if message_id <= 0:
                    raise sqlite3.IntegrityError("user message insert failed")
                if title and conv["title"] in ("", "New chat"):
                    await db.execute(
                        "UPDATE conversations SET title = ?, updated_at = ?"
                        " WHERE id = ?",
                        (title, now, conversation_id),
                    )
                else:
                    await db.execute(
                        "UPDATE conversations SET updated_at = ? WHERE id = ?",
                        (now, conversation_id),
                    )
                await db.execute(
                    "INSERT INTO turn_receipts"
                    " (turn_id, conversation_id, message_id, owner_id, state,"
                    "  latest_run_id, request_key, fingerprint, created_at,"
                    "  updated_at)"
                    " VALUES (?, ?, ?, ?, 'admitted', ?, ?, ?, ?, ?)",
                    (
                        turn_id, conversation_id, message_id, self.owner_id,
                        turn_id, key, fingerprint, now, now,
                    ),
                )
                await db.execute(
                    "INSERT INTO turn_run_membership"
                    " (run_id, turn_id, conversation_id, created_at)"
                    " VALUES (?, ?, ?, ?)",
                    (turn_id, turn_id, conversation_id, now),
                )
                await db.commit()
            except sqlite3.IntegrityError:
                await db.rollback()
                if key is not None:
                    winner = await self._by_key(db, key)
                    if winner is not None:
                        if winner["fingerprint"] != fingerprint:
                            raise ReceiptConflict(
                                "request_id reused with different payload"
                            ) from None
                        return winner, False
                raise
            except Exception:
                await db.rollback()
                raise
        finally:
            await db.close()
        loaded = await self.get(turn_id)
        if loaded is None:
            raise sqlite3.IntegrityError("receipt missing after commit")
        return loaded, True

    async def get(self, turn_id: str) -> dict | None:
        db = await self._open()
        try:
            cur = await db.execute(
                "SELECT * FROM turn_receipts WHERE turn_id = ?",
                (turn_id,),
            )
            row = await cur.fetchone()
            return _receipt(row) if row else None
        finally:
            await db.close()

    async def get_by_request_key(self, request_key: str) -> dict | None:
        key = (request_key or "").strip()
        if not key:
            return None
        db = await self._open()
        try:
            return await self._by_key(db, key)
        finally:
            await db.close()

    async def for_message(self, message_id: int) -> dict | None:
        db = await self._open()
        try:
            cur = await db.execute(
                "SELECT * FROM turn_receipts WHERE message_id = ?",
                (int(message_id),),
            )
            row = await cur.fetchone()
            return _receipt(row) if row else None
        finally:
            await db.close()

    async def run_ids(self, turn_id: str) -> list[str]:
        db = await self._open()
        try:
            cur = await db.execute(
                "SELECT run_id FROM turn_run_membership WHERE turn_id = ?"
                " ORDER BY created_at, run_id",
                (turn_id,),
            )
            rows = await cur.fetchall()
            return [r["run_id"] for r in rows]
        finally:
            await db.close()

    async def record_run(
        self, turn_id: str, run_id: str, conversation_id: str
    ) -> None:
        """Commit retry membership before the runtime run begins."""
        run_id = (run_id or "").strip()
        turn_id = (turn_id or "").strip()
        if not run_id or not turn_id:
            raise ValueError("turn_id and run_id are required")
        now = _now()
        db = await self._open()
        try:
            await db.execute("BEGIN IMMEDIATE")
            try:
                await db.execute(
                    "INSERT OR IGNORE INTO turn_run_membership"
                    " (run_id, turn_id, conversation_id, created_at)"
                    " VALUES (?, ?, ?, ?)",
                    (run_id, turn_id, conversation_id, now),
                )
                await db.execute(
                    "UPDATE turn_receipts SET latest_run_id = ?, updated_at = ?"
                    " WHERE turn_id = ? AND owner_id = ?"
                    " AND state IN ('admitted', 'running')",
                    (run_id, now, turn_id, self.owner_id),
                )
                await db.commit()
            except Exception:
                await db.rollback()
                raise
        finally:
            await db.close()

    async def mark_running(self, turn_id: str) -> None:
        now = _now()
        db = await self._open()
        try:
            await db.execute(
                "UPDATE turn_receipts SET state = 'running', updated_at = ?"
                " WHERE turn_id = ? AND owner_id = ? AND state = 'admitted'",
                (now, turn_id, self.owner_id),
            )
        finally:
            await db.close()

    async def mark_terminal(
        self, turn_id: str, state: str, latest_run_id: str
    ) -> None:
        """Record a terminal state. Caller persists the terminal message first."""
        if state not in _TERMINAL_STATES:
            raise ValueError(f"not a terminal receipt state: {state}")
        now = _now()
        latest = (latest_run_id or "").strip()
        db = await self._open()
        try:
            await db.execute("BEGIN IMMEDIATE")
            try:
                await db.execute(
                    "UPDATE turn_receipts SET state = ?, latest_run_id = ?,"
                    " updated_at = ?"
                    " WHERE turn_id = ? AND owner_id = ?"
                    " AND state IN ('admitted', 'running')",
                    (
                        state,
                        latest or turn_id,
                        now,
                        turn_id,
                        self.owner_id,
                    ),
                )
                await db.commit()
            except Exception:
                await db.rollback()
                raise
        finally:
            await db.close()

    async def interrupt_dead_owners(self) -> int:
        """Seal open receipts whose owners are not alive in this process.

        Does not start a run, does not rewrite a live owner's row, and does
        not touch a receipt that is already terminal. A second call seals
        nothing new.
        """
        db = await self._open()
        try:
            await db.execute("BEGIN IMMEDIATE")
            try:
                # Snapshot after the write lock so a receipt committed by a
                # service that is still registered cannot be sealed.
                live = set(_LIVE_OWNER_IDS)
                cur = await db.execute(
                    "SELECT DISTINCT owner_id FROM turn_receipts"
                    " WHERE state IN ('admitted', 'running') AND owner_id != ?",
                    (self.owner_id,),
                )
                rows = await cur.fetchall()
                dead = [
                    row["owner_id"]
                    for row in rows
                    if row["owner_id"] not in live
                ]
                if not dead:
                    await db.rollback()
                    return 0
                marks = ",".join("?" * len(dead))
                await db.execute(
                    "UPDATE turn_receipts SET state = ?, ended_reason = ?,"
                    " updated_at = ?"
                    " WHERE state IN ('admitted', 'running')"
                    f" AND owner_id IN ({marks})",
                    (INTERRUPTED_STATE, OWNER_RESTARTED, _now(), *dead),
                )
                cur = await db.execute("SELECT changes()")
                changed = int((await cur.fetchone())[0])
                await db.commit()
                return changed
            except Exception:
                await db.rollback()
                raise
        finally:
            await db.close()

    async def _by_key(self, db, request_key: str) -> dict | None:
        cur = await db.execute(
            "SELECT * FROM turn_receipts WHERE request_key = ?",
            (request_key,),
        )
        row = await cur.fetchone()
        return _receipt(row) if row else None

    async def _foreign_open(self, db, conversation_id: str) -> bool:
        cur = await db.execute(
            "SELECT 1 FROM turn_receipts WHERE conversation_id = ?"
            " AND owner_id != ? AND state IN ('admitted', 'running') LIMIT 1",
            (conversation_id, self.owner_id),
        )
        return await cur.fetchone() is not None


def _with_write_lock(method):
    async def wrapped(self, *args, **kwargs):
        async with self._lock:
            return await method(self, *args, **kwargs)

    wrapped.__name__ = method.__name__
    wrapped.__doc__ = method.__doc__
    return wrapped


for _name, _fn in list(vars(AdmissionLedger).items()):
    if _name.startswith("_") or not asyncio.iscoroutinefunction(_fn):
        continue
    setattr(AdmissionLedger, _name, _with_write_lock(_fn))
