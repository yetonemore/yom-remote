"""SQLite conversation store — chat history + Telegram routing state.

Async via aiosqlite, one file DB under data_dir (gitignored). Kept deliberately
small so Control Room can absorb it later.
"""

from __future__ import annotations

import asyncio
import json
import os
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import aiosqlite

from agent_bridge.admissions import (
    ADMISSION_SCHEMA,
    AsyncReentrantLock,
    ensure_admission_columns,
)
from agent_bridge.models import Conversation, Job, Message

# Semantic states that count as "still open" for restart recovery.
_ACTIVE_STATES = (
    "'starting','alive_quiet','thinking','tool_running',"
    "'waiting_permission','waiting_trust','waiting_input',"
    "'reconnecting'"
)


def _pid_alive(pid: int | None) -> bool:
    """Best-effort liveness probe for an owner bridge pid."""
    if not isinstance(pid, int) or pid <= 0:
        return False
    if os.name == "nt":
        # ``os.kill(pid, 0)`` is not a harmless existence probe on Windows:
        # signal 0 is CTRL_C_EVENT there and can interrupt every process
        # attached to the console, including the Bridge doing recovery.
        # Reuse the side-effect-free Win32 process-handle probe instead.
        from agent_bridge.execution_host import win_pid_alive

        return win_pid_alive(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # exists but owned by another user
    except OSError:
        return False
    return True

_SCHEMA = """
CREATE TABLE IF NOT EXISTS conversations (
    id TEXT PRIMARY KEY,
    agent_id TEXT NOT NULL,
    channel TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    agent_session_id TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    archived INTEGER NOT NULL DEFAULT 0,
    pinned INTEGER NOT NULL DEFAULT 0,
    cwd TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id TEXT NOT NULL REFERENCES conversations(id),
    role TEXT NOT NULL,
    content TEXT NOT NULL,
    created_at TEXT NOT NULL,
    usage_json TEXT NOT NULL DEFAULT '',
    run_id TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_messages_conv ON messages(conversation_id, id);
CREATE TABLE IF NOT EXISTS tg_state (
    chat_id INTEGER PRIMARY KEY,
    agent_id TEXT NOT NULL,
    conversation_id TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS bridge_state (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    action_id TEXT NOT NULL,
    invoked_at TEXT NOT NULL,
    ok INTEGER NOT NULL DEFAULT 0,
    exit_code INTEGER,
    output TEXT NOT NULL DEFAULT '',
    duration_s REAL NOT NULL DEFAULT 0.0
);
CREATE INDEX IF NOT EXISTS idx_audit_action ON audit_log(action_id, id);
CREATE TABLE IF NOT EXISTS turn_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id TEXT NOT NULL,
    agent_id TEXT NOT NULL,
    channel TEXT NOT NULL,
    started_at TEXT NOT NULL,
    duration_s REAL NOT NULL DEFAULT 0.0,
    ok INTEGER NOT NULL DEFAULT 0,
    error TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_turn_conv ON turn_log(conversation_id, id);
CREATE INDEX IF NOT EXISTS idx_turn_started ON turn_log(started_at DESC);
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY,
    agent_id TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'queued',
    progress TEXT NOT NULL DEFAULT '',
    heartbeat_at TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    conversation_id TEXT NOT NULL DEFAULT '',
    error TEXT NOT NULL DEFAULT '',
    template_id TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_jobs_status_updated
    ON jobs(status, updated_at DESC);
CREATE TABLE IF NOT EXISTS runtime_runs (
    run_id TEXT PRIMARY KEY,
    conversation_id TEXT NOT NULL,
    generation INTEGER NOT NULL,
    kind TEXT NOT NULL DEFAULT '',
    surface TEXT NOT NULL DEFAULT '',
    mode TEXT NOT NULL DEFAULT '',
    session_id TEXT NOT NULL DEFAULT '',
    pid INTEGER,
    pid_start TEXT NOT NULL DEFAULT '',
    semantic_state TEXT NOT NULL,
    failure_kind TEXT NOT NULL DEFAULT '',
    summary TEXT NOT NULL DEFAULT '',
    tool_name TEXT NOT NULL DEFAULT '',
    tool_target TEXT NOT NULL DEFAULT '',
    wait_kind TEXT NOT NULL DEFAULT '',
    orphan_possible INTEGER NOT NULL DEFAULT 0,
    started_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    ended_at TEXT NOT NULL DEFAULT '',
    last_evidence_at TEXT NOT NULL DEFAULT '',
    last_seq INTEGER NOT NULL DEFAULT 0,
    extra_json TEXT NOT NULL DEFAULT '',
    bridge_boot_id TEXT NOT NULL DEFAULT '',
    bridge_pid INTEGER,
    telemetry_json TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_runtime_runs_conv
    ON runtime_runs(conversation_id, generation DESC);
CREATE INDEX IF NOT EXISTS idx_runtime_runs_open
    ON runtime_runs(semantic_state, updated_at);
CREATE TABLE IF NOT EXISTS runtime_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    generation INTEGER NOT NULL,
    seq INTEGER NOT NULL,
    ts TEXT NOT NULL,
    kind TEXT NOT NULL,
    summary TEXT NOT NULL DEFAULT '',
    payload_json TEXT NOT NULL DEFAULT '',
    UNIQUE(run_id, seq)
);
CREATE INDEX IF NOT EXISTS idx_runtime_events_run
    ON runtime_events(run_id, seq);
CREATE TABLE IF NOT EXISTS surface_plan_limits (
    surface TEXT PRIMARY KEY,
    plan_json TEXT NOT NULL DEFAULT '',
    context_json TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT ''
);
"""


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _json_object(raw: str | None):
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return data


def _telemetry_from_row(row) -> dict:
    keys = set(row.keys())
    if "telemetry_json" not in keys:
        return {}
    data = _json_object(row["telemetry_json"])
    return data if isinstance(data, dict) else {}


def _new_id() -> str:
    return uuid.uuid4().hex[:12]


class ConversationStore:
    def __init__(self, db_path: str):
        self.db_path = db_path
        self._db: Optional[aiosqlite.Connection] = None
        # Shared with AdmissionLedger. Writers take this before any SQLite
        # lock so the two connections cannot deadlock or stale each other's
        # snapshot. Reentrant: a store method may call another.
        self._op_lock = AsyncReentrantLock()
        # >0 only while this task holds _op_lock inside _write_txn.
        self._txn_depth = 0
        # Track B C8/M8: per-process identity stamped on every run row so a
        # restart only reclaims rows this bridge instance actually owned.
        self.bridge_boot_id: str = ""
        self.bridge_pid: int | None = None

    async def init(self) -> None:
        if self._db is not None:  # idempotent — shared store may be re-inited
            return
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        # Autocommit. The default deferred transaction stays open across
        # awaits. A commit from the admission connection then makes the next
        # write on this connection fail immediately (SQLITE_BUSY_SNAPSHOT,
        # "database is locked"). busy_timeout does not retry that, and the
        # transaction stays open so later creates keep failing.
        self._db = await aiosqlite.connect(self.db_path, isolation_level=None)
        self._db.row_factory = aiosqlite.Row
        # WAL + busy_timeout: the admission ledger uses a second connection
        # on this file (AB-3). A second bridge process is refused by the
        # data-dir lock before it can sweep. busy_timeout covers a short
        # external reader (health probe). It does not heal a stale snapshot.
        await self._db.execute("PRAGMA journal_mode=WAL")
        await self._db.execute("PRAGMA busy_timeout=5000")
        # Admission tables are additive (R2b). Existing rows stay; a database
        # from before this schema gains the tables here. Later receipt
        # columns (ended_reason) are added the same way, without rewriting
        # existing rows.
        await self._db.executescript(_SCHEMA + "\n" + ADMISSION_SCHEMA)
        await ensure_admission_columns(self._db)
        # Lightweight migration (BL-047): pre-v0.4.5 DBs lack `archived`.
        cur = await self._db.execute("PRAGMA table_info(conversations)")
        cols = {r["name"] for r in await cur.fetchall()}
        if "archived" not in cols:
            await self._db.execute(
                "ALTER TABLE conversations ADD COLUMN"
                " archived INTEGER NOT NULL DEFAULT 0"
            )
        # Lightweight migration (BL-083): pre-pinning DBs lack `pinned`.
        if "pinned" not in cols:
            await self._db.execute(
                "ALTER TABLE conversations ADD COLUMN"
                " pinned INTEGER NOT NULL DEFAULT 0"
            )
        # Lightweight migration (BL-103): optional per-conversation cwd override.
        if "cwd" not in cols:
            await self._db.execute(
                "ALTER TABLE conversations ADD COLUMN"
                " cwd TEXT NOT NULL DEFAULT ''"
            )
        # Lightweight migration (BL-068): pre-usage DBs lack `usage_json`.
        cur = await self._db.execute("PRAGMA table_info(messages)")
        msg_cols = {r["name"] for r in await cur.fetchall()}
        if "usage_json" not in msg_cols:
            await self._db.execute(
                "ALTER TABLE messages ADD COLUMN"
                " usage_json TEXT NOT NULL DEFAULT ''"
            )
        if "run_id" not in msg_cols:
            await self._db.execute(
                "ALTER TABLE messages ADD COLUMN"
                " run_id TEXT NOT NULL DEFAULT ''"
            )
        # AB-33: composite index for the home-screen query (archived filter +
        # updated_at sort). Created after migration so old DBs get the column
        # first.
        await self._db.execute(
            "CREATE INDEX IF NOT EXISTS idx_conv_archived_updated"
            " ON conversations(archived, updated_at DESC)"
        )
        # Track B C8/M8: bridge-instance fence columns on runtime_runs.
        cur = await self._db.execute("PRAGMA table_info(runtime_runs)")
        rt_cols = {r["name"] for r in await cur.fetchall()}
        if rt_cols and "bridge_boot_id" not in rt_cols:
            await self._db.execute(
                "ALTER TABLE runtime_runs ADD COLUMN"
                " bridge_boot_id TEXT NOT NULL DEFAULT ''"
            )
        if rt_cols and "bridge_pid" not in rt_cols:
            await self._db.execute(
                "ALTER TABLE runtime_runs ADD COLUMN bridge_pid INTEGER"
            )
        if rt_cols and "telemetry_json" not in rt_cols:
            await self._db.execute(
                "ALTER TABLE runtime_runs ADD COLUMN"
                " telemetry_json TEXT NOT NULL DEFAULT ''"
            )
        await self._db.execute(
            "CREATE TABLE IF NOT EXISTS surface_plan_limits ("
            " surface TEXT PRIMARY KEY,"
            " plan_json TEXT NOT NULL DEFAULT '',"
            " context_json TEXT NOT NULL DEFAULT '',"
            " source TEXT NOT NULL DEFAULT '',"
            " updated_at TEXT NOT NULL DEFAULT '')"
        )
        await self._db.commit()

    async def close(self) -> None:
        if self._db is not None:
            await self._db.close()
            self._db = None

    @property
    def db(self) -> aiosqlite.Connection:
        if self._db is None:
            raise RuntimeError("ConversationStore.init() not called")
        return self._db

    async def _rollback_if_open(self) -> None:
        """Drop a leftover transaction. A failed write used to leave one."""
        db = self._db
        if db is None:
            return
        open_txn = await db._execute(lambda: db._conn.in_transaction)
        if open_txn:
            await db.rollback()

    @asynccontextmanager
    async def _write_txn(self):
        """One short write transaction. Caller may already hold ``_op_lock``."""
        async with self._op_lock:
            outer = self._txn_depth == 0
            if outer:
                await self._rollback_if_open()
                await self.db.execute("BEGIN IMMEDIATE")
            self._txn_depth += 1
            try:
                yield
            except BaseException:
                if outer:
                    try:
                        await self.db.rollback()
                    except Exception:
                        pass
                raise
            else:
                if outer:
                    await self.db.commit()
            finally:
                self._txn_depth -= 1

    # -- conversations -------------------------------------------------

    async def create_conversation(
        self, agent_id: str, channel: str, title: str = "",
        agent_session_id: str = "", cwd: str = "",
    ) -> Conversation:
        conv = Conversation(
            id=_new_id(),
            agent_id=agent_id,
            channel=channel,
            title=title or "New chat",
            agent_session_id=agent_session_id,
            created_at=_now(),
            updated_at=_now(),
            cwd=(cwd or "").strip(),
        )
        await self.db.execute(
            "INSERT INTO conversations (id, agent_id, channel, title, agent_session_id,"
            " created_at, updated_at, cwd) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (conv.id, conv.agent_id, conv.channel, conv.title,
             conv.agent_session_id, conv.created_at, conv.updated_at, conv.cwd),
        )
        await self.db.commit()
        return conv

    async def get_conversation(self, conv_id: str) -> Optional[Conversation]:
        cur = await self.db.execute(
            "SELECT * FROM conversations WHERE id = ?", (conv_id,)
        )
        row = await cur.fetchone()
        return self._conv_from_row(row) if row else None

    async def list_conversations(
        self, channel: Optional[str] = None, limit: int = 30,
        archived: bool = False, agent_id: Optional[str] = None,
    ) -> list[Conversation]:
        """Most recent conversations; archived ones live in their own list
        (BL-047) so the home screen stays focused on active chats.

        AB-33: rowid tiebreaker gives stable ordering when updated_at values
        collide (sub-second resolution means ties are common).
        BL-043: agent_id filters to a single surface."""
        clauses = ["archived = ?"]
        params: list = [int(archived)]
        if channel:
            clauses.append("channel = ?")
            params.append(channel)
        if agent_id:
            clauses.append("agent_id = ?")
            params.append(agent_id)
        where = " AND ".join(clauses)
        params.append(limit)
        # BL-083: pinned chats sort to the top; within a group, recency.
        cur = await self.db.execute(
            f"SELECT * FROM conversations WHERE {where}"
            " ORDER BY pinned DESC, updated_at DESC, rowid DESC LIMIT ?",
            params,
        )
        rows = await cur.fetchall()
        return [self._conv_from_row(r) for r in rows]

    async def search_conversations(
        self, q: str, limit: int = 30,
    ) -> list[Conversation]:
        """Home-screen search (BL-078): case-insensitive match on title OR
        any message content. Active (non-archived) only, newest first.

        `q` is bound only via ? placeholders — never interpolated into SQL.
        SQLite LIKE is ASCII case-insensitive by default; empty/whitespace
        `q` returns an empty list (caller should fall back to list_conversations).
        """
        q = (q or "").strip()
        if not q:
            return []
        # Pattern is a bound parameter value (safe); wildcards in user text
        # are literal LIKE metacharacters, which is fine for phone search.
        pattern = f"%{q}%"
        cur = await self.db.execute(
            "SELECT * FROM conversations"
            " WHERE archived = 0"
            " AND ("
            "  title LIKE ?"
            "  OR id IN ("
            "    SELECT conversation_id FROM messages WHERE content LIKE ?"
            "  )"
            " )"
            " ORDER BY updated_at DESC, rowid DESC LIMIT ?",
            (pattern, pattern, limit),
        )
        rows = await cur.fetchall()
        return [self._conv_from_row(r) for r in rows]

    async def latest_message_matching(self, conv_id: str, q: str) -> str:
        """Newest message in this chat whose content matches ``q``.

        The pattern is the same bound ``LIKE`` as ``search_conversations``.
        Empty ``q`` matches nothing.
        """
        q = (q or "").strip()
        if not q:
            return ""
        pattern = f"%{q}%"
        cur = await self.db.execute(
            "SELECT content FROM messages WHERE conversation_id = ?"
            " AND content LIKE ? ORDER BY id DESC LIMIT 1",
            (conv_id, pattern),
        )
        row = await cur.fetchone()
        if row is None:
            return ""
        return str(row["content"] or "")

    async def count_conversations(self, archived: bool = False) -> int:
        cur = await self.db.execute(
            "SELECT COUNT(*) AS n FROM conversations WHERE archived = ?",
            (int(archived),),
        )
        row = await cur.fetchone()
        return int(row["n"]) if row else 0

    async def find_by_agent_session(
        self, agent_id: str, agent_session_id: str
    ) -> Optional[Conversation]:
        """Conversation already bound to a CLI session id, if any.

        Attach must be idempotent (BL-027): two bridge conversations on one
        CLI sid would run concurrent `--resume` turns on separate locks.
        """
        if not agent_session_id:
            return None
        cur = await self.db.execute(
            "SELECT * FROM conversations WHERE agent_id = ?"
            " AND agent_session_id = ? ORDER BY updated_at DESC LIMIT 1",
            (agent_id, agent_session_id),
        )
        row = await cur.fetchone()
        return self._conv_from_row(row) if row else None

    async def set_agent_session(self, conv_id: str, agent_session_id: str) -> None:
        await self.db.execute(
            "UPDATE conversations SET agent_session_id = ?, updated_at = ? WHERE id = ?",
            (agent_session_id, _now(), conv_id),
        )
        await self.db.commit()

    async def set_title(self, conv_id: str, title: str) -> None:
        await self.db.execute(
            "UPDATE conversations SET title = ?, updated_at = ? WHERE id = ?",
            (title[:80], _now(), conv_id),
        )
        await self.db.commit()

    async def set_archived(self, conv_id: str, archived: bool) -> None:
        """Archive keeps history but hides the chat from the home list.
        No `updated_at` touch — unarchiving restores the original order."""
        await self.db.execute(
            "UPDATE conversations SET archived = ? WHERE id = ?",
            (int(archived), conv_id),
        )
        await self.db.commit()

    async def set_pinned(self, conv_id: str, pinned: bool) -> None:
        """BL-083: pin/unpin a chat — pinned rows sort to the top of home.
        No `updated_at` touch, so pinning never reshuffles recency order."""
        await self.db.execute(
            "UPDATE conversations SET pinned = ? WHERE id = ?",
            (int(pinned), conv_id),
        )
        await self.db.commit()

    async def delete_conversation(self, conv_id: str) -> None:
        """Delete a conversation, its messages, and any Telegram routing to it."""
        async with self._write_txn():
            await self.db.execute(
                "DELETE FROM messages WHERE conversation_id = ?", (conv_id,)
            )
            await self.db.execute(
                "DELETE FROM tg_state WHERE conversation_id = ?", (conv_id,)
            )
            await self.db.execute(
                "DELETE FROM conversations WHERE id = ?", (conv_id,)
            )
            await self.db.commit()

    # -- messages ------------------------------------------------------

    async def add_message(
        self, conv_id: str, role: str, content: str, usage_json: str = "",
        run_id: str = "",
    ) -> Message:
        now = _now()
        run_id = (run_id or "").strip()
        async with self._write_txn():
            cur = await self.db.execute(
                "INSERT INTO messages"
                " (conversation_id, role, content, created_at, usage_json, run_id)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (conv_id, role, content, now, usage_json, run_id),
            )
            await self.db.execute(
                "UPDATE conversations SET updated_at = ? WHERE id = ?",
                (now, conv_id),
            )
            await self._record_message_telemetry(
                conv_id, run_id, usage_json, now,
            )
            await self.db.commit()
        return Message(
            id=cur.lastrowid or 0,
            conversation_id=conv_id,
            role=role,
            content=content,
            created_at=now,
            usage_json=usage_json,
            run_id=run_id,
        )

    @staticmethod
    def _telemetry_blob(telem) -> str:
        if not isinstance(telem, dict) or not telem:
            return ""
        return json.dumps(telem, ensure_ascii=False)[:8000]

    async def _record_message_telemetry(
        self, conv_id: str, run_id: str, usage_json: str, now: str,
    ) -> None:
        """Copy normalized telemetry onto the run and the surface limit row."""
        from agent_bridge.telemetry import from_stored_usage

        telem = from_stored_usage(usage_json)
        if not telem:
            return
        blob = self._telemetry_blob(telem)
        if run_id and blob:
            await self.db.execute(
                "UPDATE runtime_runs SET telemetry_json = ? WHERE run_id = ?",
                (blob, run_id),
            )
        cur = await self.db.execute(
            "SELECT agent_id FROM conversations WHERE id = ?", (conv_id,)
        )
        row = await cur.fetchone()
        surface = (row["agent_id"] if row else "") or ""
        if surface:
            await self._merge_surface_limit(surface, telem, now)

    async def _merge_surface_limit(self, surface: str, telem: dict, now: str) -> None:
        """Latest plan limits and last context for one surface.

        A turn that did not report a plan limit keeps the previous limit.
        A turn with no context reading keeps the previous context. Unknown
        stays null rather than becoming 0.
        """
        cur = await self.db.execute(
            "SELECT plan_json, context_json FROM surface_plan_limits"
            " WHERE surface = ?",
            (surface,),
        )
        row = await cur.fetchone()
        old_plan = None
        old_context: dict = {}
        if row is not None:
            old_plan = _json_object(row["plan_json"])
            loaded = _json_object(row["context_json"])
            if isinstance(loaded, dict):
                old_context = loaded
        rate = telem.get("rate_limit")
        plan = rate if isinstance(rate, dict) else old_plan
        context = {
            "context_window": telem.get("context_window"),
            "context_used_tokens": telem.get("context_used_tokens"),
            "context_usage_ratio": telem.get("context_usage_ratio"),
            "fill_pct": telem.get("fill_pct"),
        }
        if not any(value is not None for value in context.values()) and old_context:
            context = old_context
        source = telem.get("usage_source") or "cli"
        if source != "cli":
            source = "cli"
        await self.db.execute(
            "INSERT INTO surface_plan_limits"
            " (surface, plan_json, context_json, source, updated_at)"
            " VALUES (?, ?, ?, ?, ?)"
            " ON CONFLICT(surface) DO UPDATE SET"
            " plan_json = excluded.plan_json,"
            " context_json = excluded.context_json,"
            " source = excluded.source,"
            " updated_at = excluded.updated_at",
            (
                surface,
                json.dumps(plan, ensure_ascii=False) if isinstance(plan, dict) else "",
                json.dumps(context, ensure_ascii=False),
                source,
                now,
            ),
        )

    async def list_surface_telemetry(self) -> list[dict]:
        """GET /api/v1/telemetry rows, one per surface that has reported."""
        from agent_bridge.telemetry import surface_record

        cur = await self.db.execute(
            "SELECT surface, plan_json, context_json, source, updated_at"
            " FROM surface_plan_limits ORDER BY surface"
        )
        rows = await cur.fetchall()
        out: list[dict] = []
        for row in rows:
            plan = _json_object(row["plan_json"])
            context = _json_object(row["context_json"])
            if not isinstance(context, dict):
                context = {}
            telem = {
                "usage_source": row["source"] or "cli",
                "rate_limit": plan if isinstance(plan, dict) else None,
                "context_window": context.get("context_window"),
                "context_used_tokens": context.get("context_used_tokens"),
                "context_usage_ratio": context.get("context_usage_ratio"),
                "fill_pct": context.get("fill_pct"),
            }
            out.append(surface_record(
                row["surface"] or "", telem, row["updated_at"] or "",
            ))
        return out

    async def get_message(self, msg_id: int) -> Optional[Message]:
        cur = await self.db.execute(
            "SELECT * FROM messages WHERE id = ?", (int(msg_id),)
        )
        row = await cur.fetchone()
        return self._msg_from_row(row) if row else None

    async def list_messages(
        self, conv_id: str, limit: int = 200, before_id: Optional[int] = None
    ) -> list[Message]:
        """Return the most recent `limit` messages (ascending order).

        With `before_id`, returns the `limit` messages immediately older than
        that message id — used by the web UI "load earlier" pagination.
        """
        if before_id is not None:
            cur = await self.db.execute(
                "SELECT * FROM messages WHERE conversation_id = ? AND id < ?"
                " ORDER BY id DESC LIMIT ?",
                (conv_id, before_id, limit),
            )
        else:
            cur = await self.db.execute(
                "SELECT * FROM messages WHERE conversation_id = ?"
                " ORDER BY id DESC LIMIT ?",
                (conv_id, limit),
            )
        rows = await cur.fetchall()
        return [self._msg_from_row(r) for r in reversed(rows)]

    async def list_messages_after(
        self, conv_id: str, after_id: int, limit: int = 200
    ) -> list[Message]:
        """The `limit` messages right after `after_id`, oldest first.

        A complete delta for pollers: unlike the newest-`limit` window it
        never skips rows when more than `limit` arrived since the last poll.
        """
        cur = await self.db.execute(
            "SELECT * FROM messages WHERE conversation_id = ? AND id > ?"
            " ORDER BY id ASC LIMIT ?",
            (conv_id, after_id, limit),
        )
        rows = await cur.fetchall()
        return [self._msg_from_row(r) for r in rows]

    async def unanswered_conversations(self) -> list[str]:
        """Conversations whose newest message is a user message.

        `start_turn` commits the user message to SQLite and then runs the
        agent in an in-memory asyncio task. If the process dies before that
        task persists its bubble (crash, watchdog kill, or an agent that
        restarts the bridge it is running inside), the reply is gone and the
        row order is the only evidence: a trailing `user` message with
        nothing after it. The phone's poller then waits forever.
        """
        cur = await self.db.execute(
            "SELECT m.conversation_id AS cid FROM messages m"
            " JOIN (SELECT conversation_id, MAX(id) AS last_id FROM messages"
            "       GROUP BY conversation_id) t"
            "   ON m.conversation_id = t.conversation_id AND m.id = t.last_id"
            " WHERE m.role = 'user'"
        )
        rows = await cur.fetchall()
        return [r["cid"] for r in rows]

    async def has_terminal_for_run(
        self, conv_id: str, run_id: str, role: str = ""
    ) -> bool:
        """True when this run already has a durable terminal bubble.

        Dedupes persist-then-reap vs finish by run identity, not by the
        last row's text (queued BTW / reload can insert a user row after
        the first persist).
        """
        run_id = (run_id or "").strip()
        if not run_id:
            return False
        if role:
            cur = await self.db.execute(
                "SELECT 1 FROM messages WHERE conversation_id = ?"
                " AND run_id = ? AND role = ? LIMIT 1",
                (conv_id, run_id, role),
            )
        else:
            cur = await self.db.execute(
                "SELECT 1 FROM messages WHERE conversation_id = ?"
                " AND run_id = ? AND role IN ('agent', 'system') LIMIT 1",
                (conv_id, run_id),
            )
        return await cur.fetchone() is not None

    async def persist_assistant_if_unanswered(
        self, conv_id: str, reply: str, usage_json: str = "",
        run_id: str = "",
    ) -> bool:
        """Write an agent bubble only while the trailing message is still user.

        Used to flush a SUCCESS reply before ExecutionHost reap (incident #3)
        and as a restart-recovery promotion. Returns True when a row was added.

        A queued BTW user row must not defeat the run fence: if this run_id
        already has an agent terminal, skip even when the newest row is user.
        """
        text = (reply or "").strip()
        if not text:
            return False
        run_id = (run_id or "").strip()
        if run_id and await self.has_terminal_for_run(
            conv_id, run_id, role="agent"
        ):
            return False
        unanswered = await self.unanswered_conversations()
        if conv_id not in unanswered:
            return False
        await self.add_message(
            conv_id, "agent", text, usage_json=usage_json, run_id=run_id,
        )
        return True

    async def _completed_run_reply(self, conv_id: str) -> tuple[bool, str]:
        """Return (is_completed, reply_text) for the latest runtime run."""
        from agent_bridge.runtime.types import EventKind, SemanticState

        snap = await self.get_latest_runtime_run(conv_id)
        if snap is None:
            return False, ""
        state = snap.semantic_state
        if hasattr(state, "value"):
            state = state.value
        if str(state) != SemanticState.COMPLETED.value:
            return False, ""
        events = await self.load_runtime_events(snap.run_id, after_seq=0, limit=200)
        for event in reversed(events):
            kind = event.kind
            if hasattr(kind, "value"):
                kind = kind.value
            if str(kind) != EventKind.COMPLETED.value:
                continue
            payload = event.payload if isinstance(event.payload, dict) else {}
            for key in ("reply", "response"):
                val = payload.get(key)
                if isinstance(val, str) and val.strip():
                    return True, val.strip()
            return True, ""
        return True, ""

    async def recover_orphaned_turns(self, note: str) -> list[str]:
        """Close out turns orphaned by a process death; return the conv ids.

        Called once at startup, before the app serves traffic. Appending a
        system bubble is what unblocks the phone: the poller renders it and
        stops, and `_poll.html` offers Retry because the text starts with
        `error:` (BL-029).

        Incident #3: a completed SUCCESS run is not an OS orphan. Promote the
        persisted reply to an agent bubble when we have it. If the worker
        finished but the reply was never flushed, use an honest error that
        does **not** claim the worker is still running.
        """
        completed_unflushed = (
            "error: the worker finished this turn but the reply was not "
            "flushed before a bridge restart. The native worker is not an "
            "orphan. Retry to continue."
        )
        orphans = await self.unanswered_conversations()
        recovered: list[str] = []
        for conv_id in orphans:
            snap = await self.get_latest_runtime_run(conv_id)
            run_id = snap.run_id if snap is not None else ""
            completed, reply = await self._completed_run_reply(conv_id)
            if completed and reply:
                await self.add_message(conv_id, "agent", reply, run_id=run_id)
            elif completed:
                await self.add_message(
                    conv_id, "system", completed_unflushed, run_id=run_id,
                )
            else:
                await self.add_message(conv_id, "system", note, run_id=run_id)
            recovered.append(conv_id)
        return recovered

    async def count_messages(self, conv_id: str) -> int:
        cur = await self.db.execute(
            "SELECT COUNT(*) AS n FROM messages WHERE conversation_id = ?",
            (conv_id,),
        )
        row = await cur.fetchone()
        return int(row["n"]) if row else 0

    # -- telegram routing state ---------------------------------------

    async def get_tg_state(self, chat_id: int) -> Optional[tuple[str, str]]:
        """Return (agent_id, conversation_id) for a Telegram chat, if any."""
        cur = await self.db.execute(
            "SELECT agent_id, conversation_id FROM tg_state WHERE chat_id = ?",
            (chat_id,),
        )
        row = await cur.fetchone()
        return (row["agent_id"], row["conversation_id"]) if row else None

    async def set_tg_state(
        self, chat_id: int, agent_id: str, conversation_id: str
    ) -> None:
        await self.db.execute(
            "INSERT INTO tg_state (chat_id, agent_id, conversation_id)"
            " VALUES (?, ?, ?)"
            " ON CONFLICT(chat_id) DO UPDATE SET agent_id = excluded.agent_id,"
            " conversation_id = excluded.conversation_id",
            (chat_id, agent_id, conversation_id),
        )
        await self.db.commit()

    # -- generic key/value state (e.g. Telegram update offset) ---------

    async def get_state(self, key: str) -> Optional[str]:
        cur = await self.db.execute(
            "SELECT value FROM bridge_state WHERE key = ?", (key,)
        )
        row = await cur.fetchone()
        return row["value"] if row else None

    async def set_state(self, key: str, value: str) -> None:
        await self.db.execute(
            "INSERT INTO bridge_state (key, value) VALUES (?, ?)"
            " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )
        await self.db.commit()

    def probe_db_sync(self, timeout_s: float = 1.0) -> bool:
        """Thread-safe SQLite ping that does not use the asyncio connection.

        Issue #26: /health must not share the event-loop aiosqlite handle
        with in-flight turns. A second short-timeout connection answers
        even when the asyncio connection is busy. Returns False on lock
        timeout or missing file — never raises.
        """
        import sqlite3

        path = self.db_path
        if not path:
            return False
        try:
            con = sqlite3.connect(str(path), timeout=float(timeout_s))
            try:
                con.execute("SELECT 1").fetchone()
            finally:
                con.close()
            return True
        except Exception:  # noqa: BLE001 — health must never raise
            return False

    # -- audit log (BL-050) -------------------------------------------

    async def log_action(
        self, action_id: str, ok: bool, exit_code: int | None,
        output: str, duration_s: float,
    ) -> int:
        """Record one predefined-action invocation (AB-D28a audit log)."""
        cur = await self.db.execute(
            "INSERT INTO audit_log"
            " (action_id, invoked_at, ok, exit_code, output, duration_s)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (action_id, _now(), int(ok), exit_code, output[:4000], duration_s),
        )
        await self.db.commit()
        return cur.lastrowid or 0

    async def list_audit_log(
        self, action_id: str | None = None, limit: int = 50
    ) -> list[dict]:
        """Recent action invocations, newest first."""
        if action_id:
            cur = await self.db.execute(
                "SELECT * FROM audit_log WHERE action_id = ?"
                " ORDER BY id DESC LIMIT ?",
                (action_id, limit),
            )
        else:
            cur = await self.db.execute(
                "SELECT * FROM audit_log ORDER BY id DESC LIMIT ?",
                (limit,),
            )
        rows = await cur.fetchall()
        return [
            {
                "id": r["id"],
                "action_id": r["action_id"],
                "invoked_at": r["invoked_at"],
                "ok": bool(r["ok"]),
                "exit_code": r["exit_code"],
                "output": r["output"],
                "duration_s": r["duration_s"],
            }
            for r in rows
        ]

    # -- turn log (BL-011) ----------------------------------------------

    async def log_turn(
        self, conversation_id: str, agent_id: str, channel: str,
        started_at: str, duration_s: float, ok: bool, error: str = "",
    ) -> None:
        """Record one agent turn for audit/rate-limit purposes."""
        await self.db.execute(
            "INSERT INTO turn_log"
            " (conversation_id, agent_id, channel, started_at, duration_s, ok, error)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (conversation_id, agent_id, channel, started_at, duration_s,
             int(ok), error[:500]),
        )
        await self.db.commit()

    async def count_recent_turns(
        self, conversation_id: str, since: str
    ) -> int:
        """Count turns for a conversation since a given timestamp (rate limit)."""
        cur = await self.db.execute(
            "SELECT COUNT(*) AS n FROM turn_log"
            " WHERE conversation_id = ? AND started_at >= ?",
            (conversation_id, since),
        )
        row = await cur.fetchone()
        return int(row["n"]) if row else 0

    async def list_turn_log(
        self, conversation_id: str | None = None, limit: int = 50
    ) -> list[dict]:
        """Recent turns, newest first. Optionally filter by conversation."""
        if conversation_id:
            cur = await self.db.execute(
                "SELECT * FROM turn_log WHERE conversation_id = ?"
                " ORDER BY id DESC LIMIT ?",
                (conversation_id, limit),
            )
        else:
            cur = await self.db.execute(
                "SELECT * FROM turn_log ORDER BY id DESC LIMIT ?", (limit,)
            )
        rows = await cur.fetchall()
        return [
            {
                "id": r["id"],
                "conversation_id": r["conversation_id"],
                "agent_id": r["agent_id"],
                "channel": r["channel"],
                "started_at": r["started_at"],
                "duration_s": r["duration_s"],
                "ok": bool(r["ok"]),
                "error": r["error"],
            }
            for r in rows
        ]

    # -- detached jobs (long-run; not a chat turn) ----------------------

    async def create_job(
        self,
        agent_id: str,
        title: str = "",
        conversation_id: str = "",
        template_id: str = "",
    ) -> Job:
        """Record a new job handle. Process launch is a later slice."""
        now = _now()
        job = Job(
            id=_new_id(),
            agent_id=agent_id,
            title=(title or "Job").strip()[:120] or "Job",
            status="queued",
            progress="queued",
            heartbeat_at=now,
            created_at=now,
            updated_at=now,
            conversation_id=conversation_id or "",
            template_id=template_id or "",
        )
        await self.db.execute(
            "INSERT INTO jobs"
            " (id, agent_id, title, status, progress, heartbeat_at,"
            "  created_at, updated_at, conversation_id, error, template_id)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                job.id, job.agent_id, job.title, job.status, job.progress,
                job.heartbeat_at, job.created_at, job.updated_at,
                job.conversation_id, job.error, job.template_id,
            ),
        )
        await self.db.commit()
        return job

    async def get_job(self, job_id: str) -> Optional[Job]:
        cur = await self.db.execute(
            "SELECT * FROM jobs WHERE id = ?", (job_id,)
        )
        row = await cur.fetchone()
        return self._job_from_row(row) if row else None

    async def list_jobs(
        self, status: str | None = None, limit: int = 50
    ) -> list[Job]:
        """Newest first. Optional status filter (running, failed, …)."""
        if status:
            cur = await self.db.execute(
                "SELECT * FROM jobs WHERE status = ?"
                " ORDER BY updated_at DESC, rowid DESC LIMIT ?",
                (status, limit),
            )
        else:
            cur = await self.db.execute(
                "SELECT * FROM jobs"
                " ORDER BY updated_at DESC, rowid DESC LIMIT ?",
                (limit,),
            )
        rows = await cur.fetchall()
        return [self._job_from_row(r) for r in rows]

    async def heartbeat_job(
        self, job_id: str, progress: str = "", status: str | None = None
    ) -> bool:
        """Touch progress clock. Returns False if the job is unknown."""
        job = await self.get_job(job_id)
        if job is None:
            return False
        now = _now()
        new_status = status if status else job.status
        new_progress = (progress if progress != "" else job.progress)[:500]
        await self.db.execute(
            "UPDATE jobs SET heartbeat_at = ?, updated_at = ?,"
            " progress = ?, status = ? WHERE id = ?",
            (now, now, new_progress, new_status, job_id),
        )
        await self.db.commit()
        return True

    async def finish_job(
        self, job_id: str, ok: bool, error: str = "", progress: str = ""
    ) -> bool:
        """Mark job terminal. ok → succeeded, else failed."""
        job = await self.get_job(job_id)
        if job is None:
            return False
        now = _now()
        status = "succeeded" if ok else "failed"
        prog = (progress or job.progress or status)[:500]
        await self.db.execute(
            "UPDATE jobs SET status = ?, progress = ?, error = ?,"
            " heartbeat_at = ?, updated_at = ? WHERE id = ?",
            (status, prog, (error or "")[:1000], now, now, job_id),
        )
        await self.db.commit()
        return True

    async def cancel_job(self, job_id: str) -> bool:
        job = await self.get_job(job_id)
        if job is None:
            return False
        if job.status in ("succeeded", "failed", "cancelled"):
            return True
        now = _now()
        await self.db.execute(
            "UPDATE jobs SET status = 'cancelled', progress = 'cancelled',"
            " heartbeat_at = ?, updated_at = ? WHERE id = ?",
            (now, now, job_id),
        )
        await self.db.commit()
        return True

    # -- runtime runs / milestone journal (P0) --------------------------

    async def upsert_runtime_run(self, snap) -> None:
        extra = dict(getattr(snap, "extra", {}) or {})
        caps = getattr(snap, "capabilities", None)
        if isinstance(caps, dict) and caps:
            extra["capabilities"] = caps
        state = (
            snap.semantic_state.value if hasattr(snap.semantic_state, "value")
            else str(snap.semantic_state)
        )
        async with self._write_txn():
            await self._upsert_runtime_run_row(snap, state, extra)
            await self.db.commit()

    async def _upsert_runtime_run_row(self, snap, state: str, extra: dict) -> None:
        await self.db.execute(
            "INSERT INTO runtime_runs ("
            " run_id, conversation_id, generation, kind, surface, mode,"
            " session_id, pid, pid_start, semantic_state, failure_kind,"
            " summary, tool_name, tool_target, wait_kind, orphan_possible,"
            " started_at, updated_at, ended_at, last_evidence_at, last_seq,"
            " extra_json, bridge_boot_id, bridge_pid, telemetry_json"
            ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
            # Terminal guard (QDR port): once a row reached a terminal state
            # only another terminal write may update it — a delayed ephemeral
            # upsert can never resurrect a finished run.
            " ON CONFLICT(run_id) DO UPDATE SET"
            " generation=excluded.generation,"
            " kind=excluded.kind, surface=excluded.surface, mode=excluded.mode,"
            " session_id=excluded.session_id, pid=excluded.pid,"
            " pid_start=excluded.pid_start,"
            " semantic_state=excluded.semantic_state,"
            " failure_kind=excluded.failure_kind, summary=excluded.summary,"
            " tool_name=excluded.tool_name, tool_target=excluded.tool_target,"
            " wait_kind=excluded.wait_kind,"
            " orphan_possible=excluded.orphan_possible,"
            " updated_at=excluded.updated_at, ended_at=excluded.ended_at,"
            " last_evidence_at=excluded.last_evidence_at,"
            " last_seq=excluded.last_seq, extra_json=excluded.extra_json,"
            " telemetry_json=CASE"
            " WHEN excluded.telemetry_json = '' THEN runtime_runs.telemetry_json"
            " WHEN runtime_runs.telemetry_json = '' THEN excluded.telemetry_json"
            " WHEN json_type(runtime_runs.telemetry_json, '$.rate_limit') = 'object'"
            " AND ifnull(json_type(excluded.telemetry_json, '$.rate_limit'), '')"
            " != 'object'"
            " THEN runtime_runs.telemetry_json"
            " ELSE excluded.telemetry_json END"
            " WHERE runtime_runs.ended_at = '' OR excluded.ended_at != ''",
            (
                snap.run_id, snap.conversation_id, int(snap.generation),
                snap.kind, snap.surface, snap.mode, snap.session_id,
                snap.pid, snap.pid_start,
                state,
                snap.failure_kind.value if hasattr(snap.failure_kind, "value")
                else str(snap.failure_kind),
                (snap.summary or "")[:500],
                snap.tool_name or "", snap.tool_target or "",
                snap.wait_kind or "",
                int(bool(snap.orphan_possible)),
                snap.started_at, snap.updated_at, snap.ended_at or "",
                snap.last_evidence_at or "", int(snap.last_seq),
                json.dumps(extra, ensure_ascii=False)[:4000],
                self.bridge_boot_id or "", self.bridge_pid,
                self._telemetry_blob(getattr(snap, "telemetry", None)),
            ),
        )
        telem = getattr(snap, "telemetry", None)
        surface = (getattr(snap, "surface", "") or getattr(snap, "kind", "") or "")
        if isinstance(telem, dict) and telem and surface:
            await self._merge_surface_limit(
                surface, telem, getattr(snap, "updated_at", "") or _now(),
            )

    async def append_runtime_event(self, event) -> None:
        payload = event.payload if isinstance(getattr(event, "payload", None), dict) else {}
        async with self._write_txn():
            await self.db.execute(
                "INSERT OR IGNORE INTO runtime_events"
                " (run_id, generation, seq, ts, kind, summary, payload_json)"
                " VALUES (?,?,?,?,?,?,?)",
                (
                    event.run_id, int(event.generation), int(event.seq),
                    event.ts,
                    event.kind.value if hasattr(event.kind, "value") else str(event.kind),
                    (event.summary or "")[:240],
                    json.dumps(payload, ensure_ascii=False)[:2000],
                ),
            )
            # Bound journal: drop oldest beyond cap per run.
            await self.db.execute(
                "DELETE FROM runtime_events WHERE run_id = ? AND id NOT IN ("
                " SELECT id FROM runtime_events WHERE run_id = ?"
                " ORDER BY seq DESC LIMIT 200)",
                (event.run_id, event.run_id),
            )
            await self.db.commit()

    async def load_open_runtime_runs(self) -> list:
        from agent_bridge.runtime.reducer import RunSnapshot
        from agent_bridge.runtime.types import FailureKind, SemanticState

        cur = await self.db.execute(
            "SELECT * FROM runtime_runs WHERE ended_at = ''"
            " OR semantic_state IN ("
            "'starting','alive_quiet','thinking','tool_running',"
            "'waiting_permission','waiting_trust','waiting_input',"
            "'reconnecting')"
        )
        rows = await cur.fetchall()
        return [self._runtime_snap_from_row(r, RunSnapshot, SemanticState, FailureKind)
                for r in rows]

    async def load_runtime_events(
        self, run_id: str, after_seq: int = 0, limit: int = 64
    ) -> list:
        from agent_bridge.runtime.event import RuntimeEvent
        from agent_bridge.runtime.types import EventKind

        cur = await self.db.execute(
            "SELECT * FROM runtime_events WHERE run_id = ? AND seq > ?"
            " ORDER BY seq ASC LIMIT ?",
            (run_id, after_seq, limit),
        )
        rows = await cur.fetchall()
        out = []
        for r in rows:
            try:
                kind = EventKind(r["kind"])
            except ValueError:
                kind = EventKind.MALFORMED
            try:
                payload = json.loads(r["payload_json"] or "{}")
            except ValueError:
                payload = {}
            if not isinstance(payload, dict):
                payload = {}
            out.append(RuntimeEvent(
                run_id=r["run_id"],
                generation=int(r["generation"]),
                seq=int(r["seq"]),
                ts=r["ts"],
                kind=kind,
                summary=r["summary"] or "",
                payload=payload,
            ))
        return out

    async def interrupt_open_runtime_runs(
        self, summary: str, *, orphan_possible: bool = True
    ) -> list[str]:
        """Mark persisted in-flight runs interrupted. Returns run_ids.

        Owner-liveness fence (CLD M8): an open run is reclaimed only when its
        recorded owning bridge pid is DEAD (a crashed / SIGKILLed instance) or
        absent/ours. Runs owned by a LIVE peer bridge pid sharing this DB are
        left untouched, so a concurrent second bridge never marks a healthy
        peer's turns as interrupted.
        """
        now = _now()
        cur = await self.db.execute(
            f"SELECT run_id, bridge_pid FROM runtime_runs"
            f" WHERE ended_at = '' OR semantic_state IN ({_ACTIVE_STATES})"
        )
        rows = await cur.fetchall()
        own_pid = os.getpid()
        reclaim_ids: list[str] = []
        for r in rows:
            owner = r["bridge_pid"]
            if (
                isinstance(owner, int) and owner > 0
                and owner != own_pid and _pid_alive(owner)
            ):
                continue  # a live peer bridge still owns this run
            reclaim_ids.append(r["run_id"])
        if not reclaim_ids:
            return []
        marks = ",".join("?" for _ in reclaim_ids)
        await self.db.execute(
            f"UPDATE runtime_runs SET semantic_state = 'interrupted',"
            " failure_kind = 'bridge_interruption',"
            " orphan_possible = ?, summary = ?, ended_at = ?, updated_at = ?"
            f" WHERE run_id IN ({marks})",
            (int(orphan_possible), summary[:500], now, now, *reclaim_ids),
        )
        await self.db.commit()
        return reclaim_ids

    async def set_orphan_possible(self, run_id: str, orphan_possible: bool) -> None:
        """Update the live-orphan flag without reopening a terminal run."""
        if not run_id:
            return
        await self.db.execute(
            "UPDATE runtime_runs SET orphan_possible = ?, updated_at = ?"
            " WHERE run_id = ?",
            (int(bool(orphan_possible)), _now(), run_id),
        )
        await self.db.commit()

    async def max_runtime_generation(self, conversation_id: str) -> int:
        """C8: durable max generation — restart must never reset counters."""
        cur = await self.db.execute(
            "SELECT MAX(generation) AS mg FROM runtime_runs"
            " WHERE conversation_id = ?",
            (conversation_id,),
        )
        row = await cur.fetchone()
        try:
            return int(row["mg"] or 0) if row is not None else 0
        except (TypeError, ValueError):
            return 0

    async def has_runtime_events_before(self, run_id: str, seq: int) -> bool:
        """True when older journal rows exist below *seq* (replay truncation)."""
        cur = await self.db.execute(
            "SELECT 1 FROM runtime_events WHERE run_id = ? AND seq <= ? LIMIT 1",
            (run_id, seq),
        )
        return await cur.fetchone() is not None

    # PersistHooks aliases used by RuntimeRegistry.
    async def upsert_run(self, snap) -> None:
        await self.upsert_runtime_run(snap)

    async def append_event(self, event) -> None:
        await self.append_runtime_event(event)

    async def load_open_runs(self) -> list:
        return await self.load_open_runtime_runs()

    async def load_events(self, run_id: str, after_seq: int = 0, limit: int = 64) -> list:
        return await self.load_runtime_events(run_id, after_seq, limit)

    async def get_latest_runtime_run(self, conversation_id: str):
        from agent_bridge.runtime.reducer import RunSnapshot
        from agent_bridge.runtime.types import FailureKind, SemanticState

        cur = await self.db.execute(
            "SELECT * FROM runtime_runs WHERE conversation_id = ?"
            " ORDER BY generation DESC LIMIT 1",
            (conversation_id,),
        )
        row = await cur.fetchone()
        if row is None:
            return None
        return self._runtime_snap_from_row(
            row, RunSnapshot, SemanticState, FailureKind
        )

    async def get_runtime_run(self, run_id: str):
        from agent_bridge.runtime.reducer import RunSnapshot
        from agent_bridge.runtime.types import FailureKind, SemanticState

        if not run_id:
            return None
        cur = await self.db.execute(
            "SELECT * FROM runtime_runs WHERE run_id = ?",
            (run_id,),
        )
        row = await cur.fetchone()
        if row is None:
            return None
        return self._runtime_snap_from_row(
            row, RunSnapshot, SemanticState, FailureKind
        )

    @staticmethod
    def _runtime_snap_from_row(row, RunSnapshot, SemanticState, FailureKind):
        try:
            state = SemanticState(row["semantic_state"])
        except ValueError:
            state = SemanticState.INTERRUPTED
        try:
            fail = FailureKind(row["failure_kind"] or "")
        except ValueError:
            fail = FailureKind.NONE
        try:
            extra = json.loads(row["extra_json"] or "{}")
        except ValueError:
            extra = {}
        if not isinstance(extra, dict):
            extra = {}
        caps = extra.pop("capabilities", None)
        if not isinstance(caps, dict):
            caps = {}
        return RunSnapshot(
            run_id=row["run_id"],
            conversation_id=row["conversation_id"],
            generation=int(row["generation"]),
            kind=row["kind"] or "",
            surface=row["surface"] or "",
            mode=row["mode"] or "",
            session_id=row["session_id"] or "",
            pid=row["pid"],
            pid_start=row["pid_start"] or "",
            semantic_state=state,
            failure_kind=fail,
            summary=row["summary"] or "",
            tool_name=row["tool_name"] or "",
            tool_target=row["tool_target"] or "",
            last_tool_name=row["tool_name"] or "",
            last_tool_target=row["tool_target"] or "",
            wait_kind=row["wait_kind"] or "",
            orphan_possible=bool(row["orphan_possible"]),
            started_at=row["started_at"] or "",
            updated_at=row["updated_at"] or "",
            ended_at=row["ended_at"] or "",
            last_evidence_at=row["last_evidence_at"] or "",
            last_seq=int(row["last_seq"] or 0),
            capabilities=caps,
            extra=extra,
            telemetry=_telemetry_from_row(row),
        )

    # -- helpers -------------------------------------------------------

    @staticmethod
    def _job_from_row(row: aiosqlite.Row) -> Job:
        return Job(
            id=row["id"],
            agent_id=row["agent_id"],
            title=row["title"],
            status=row["status"],
            progress=row["progress"] or "",
            heartbeat_at=row["heartbeat_at"] or "",
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            conversation_id=row["conversation_id"] or "",
            error=row["error"] or "",
            template_id=row["template_id"] or "",
        )

    @staticmethod
    def _msg_from_row(row: aiosqlite.Row) -> Message:
        keys = set(row.keys())
        return Message(
            id=row["id"],
            conversation_id=row["conversation_id"],
            role=row["role"],
            content=row["content"],
            created_at=row["created_at"],
            usage_json=(row["usage_json"] if "usage_json" in keys else "") or "",
            run_id=(row["run_id"] if "run_id" in keys else "") or "",
        )

    @staticmethod
    def _conv_from_row(row: aiosqlite.Row) -> Conversation:
        keys = set(row.keys())
        return Conversation(
            id=row["id"],
            agent_id=row["agent_id"],
            channel=row["channel"],
            title=row["title"],
            agent_session_id=row["agent_session_id"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            archived=bool(row["archived"]),
            pinned=bool(row["pinned"]),
            cwd=(row["cwd"] if "cwd" in keys else "") or "",
        )


def _with_store_lock(method):
    """Serialize store calls with the admission ledger.

    A leftover transaction is rolled back before the call. That is the
    state that made every later ``create_conversation`` raise
    ``database is locked`` after another connection committed.
    ``_txn_depth`` stays above zero only while this task holds the lock
    inside ``_write_txn``, so a nested call does not roll that back.
    """

    async def wrapped(self, *args, **kwargs):
        async with self._op_lock:
            if self._txn_depth == 0:
                await self._rollback_if_open()
            return await method(self, *args, **kwargs)

    wrapped.__name__ = method.__name__
    wrapped.__doc__ = method.__doc__
    return wrapped


for _name, _fn in list(vars(ConversationStore).items()):
    if _name.startswith("_") or not asyncio.iscoroutinefunction(_fn):
        continue
    setattr(ConversationStore, _name, _with_store_lock(_fn))
