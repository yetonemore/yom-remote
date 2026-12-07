"""Read-only index of CLI sessions started OUTSIDE the bridge (BL-027).

the operator starts a session in the Grok TUI / `claude` / `qodercli` on the desktop
and continues it from the phone: the bridge lists each CLI's own session store
and "attach" binds a bridge conversation to the existing session id — the
next turn resumes via warm `session/load` / `--resume` with zero runtime
changes.

On-disk formats (verified on Laptop, 2026-07-29 — see docs/CLI-CONTRACT.md):

* grok   — `~/.grok/sessions/<urlencoded-cwd>/<sid>/summary.json`
           (info.id, info.cwd, generated_title, updated_at, num_messages)
* claude — `~/.claude/projects/<slug>/<sid>.jsonl`
           (every line carries cwd, sessionId; message.content = preview)
* qoder  — `~/.qoder/projects/<slug>/transcript/<sid>.jsonl`
           (same line shape as claude)
* hermes — `$HERMES_HOME/state.db` (or `~/.hermes/profiles/<name>/state.db`)
           read-only `sessions` table; never write Hermes SQLite

Red lines: adapters NEVER write/delete CLI store files — strictly read-only,
forever. Sessions touched less than _ACTIVE_RECENT_S ago are flagged so the UI
can warn "may still be open in a TUI".
"""

from __future__ import annotations

import json
import sqlite3
import time
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path

from agent_bridge.models import AgentProfile

# mtime younger than this → "may still be open in a TUI" warning in the UI.
_ACTIVE_RECENT_S = 120
# Preview text cap (phone list rows).
_PREVIEW_LEN = 120
# Max JSONL lines inspected per file when hunting the first user prompt.
_SCAN_LINES = 40
# Max candidate files stat'd per adapter run (newest first) — keeps a big
# machine-wide store cheap to index.
_SCAN_FILES = 200


@dataclass
class ExternalSession:
    kind: str            # grok | claude | qoder
    session_id: str
    cwd: str             # project dir the session belongs to
    preview: str         # first user prompt / title, <= _PREVIEW_LEN chars
    updated_at: str      # ISO timestamp (store metadata or file mtime)
    turns: int = 0       # best-effort message count (0 = unknown)
    active_recently: bool = False  # touched < _ACTIVE_RECENT_S ago
    attached_conv_id: str = ""     # bridge conv already bound to this sid
    mtime: float = field(default=0.0, repr=False)  # sort key


def _norm_cwd(path: str) -> str:
    """Normalize a path for cwd comparison (separators + case, Windows-safe)."""
    return str(path).replace("/", "\\").rstrip("\\").lower()


def _iso_from_mtime(mtime: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(mtime))


def _clip(text: str) -> str:
    text = " ".join(text.split())
    return text[:_PREVIEW_LEN]


def _first_text(content) -> str:
    """Extract plain text from a claude/qoder message content field."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                text = block.get("text")
                if isinstance(text, str) and text.strip():
                    return text
    return ""


class GrokSessionAdapter:
    """`~/.grok/sessions/<urlencoded-cwd>/<sid>/summary.json` (read-only)."""

    kind = "grok"

    def __init__(self, root: Path | None = None):
        self.root = root or (Path.home() / ".grok" / "sessions")

    def list_sessions(
        self, profile: AgentProfile, limit: int = 20
    ) -> list[ExternalSession]:
        if not self.root.is_dir():
            return []
        want_cwd = _norm_cwd(profile.cwd) if profile.cwd else ""
        out: list[ExternalSession] = []
        for cwd_dir in self.root.iterdir():
            if not cwd_dir.is_dir():
                continue
            decoded = urllib.parse.unquote(cwd_dir.name)
            if want_cwd and _norm_cwd(decoded) != want_cwd:
                continue
            for sess_dir in cwd_dir.iterdir():
                summary = sess_dir / "summary.json"
                if not sess_dir.is_dir() or not summary.is_file():
                    continue
                try:
                    meta = json.loads(summary.read_text(encoding="utf-8"))
                    mtime = summary.stat().st_mtime
                except (OSError, ValueError):
                    continue
                info = meta.get("info") or {}
                sid = str(info.get("id") or sess_dir.name)
                out.append(ExternalSession(
                    kind=self.kind,
                    session_id=sid,
                    cwd=str(info.get("cwd") or decoded),
                    preview=_clip(str(
                        meta.get("generated_title")
                        or meta.get("session_summary") or sid
                    )),
                    updated_at=str(meta.get("updated_at") or "")[:19]
                    or _iso_from_mtime(mtime),
                    turns=int(meta.get("num_messages") or 0),
                    active_recently=(time.time() - mtime) < _ACTIVE_RECENT_S,
                    mtime=mtime,
                ))
        out.sort(key=lambda s: s.mtime, reverse=True)
        return out[:limit]


class _JsonlProjectAdapter:
    """Shared scan for the claude/qoder `projects/<slug>/…<sid>.jsonl` stores.

    Slug algorithms differ per CLI and per version, so we never re-implement
    them: every candidate file's first JSON line carries the real `cwd`, and
    that is what we filter on.
    """

    kind = ""
    glob = ""  # relative glob under each project slug dir

    def __init__(self, root: Path | None = None):
        self.root = root or self._default_root()

    def _default_root(self) -> Path:  # pragma: no cover — overridden
        raise NotImplementedError

    def list_sessions(
        self, profile: AgentProfile, limit: int = 20
    ) -> list[ExternalSession]:
        if not self.root.is_dir():
            return []
        want_cwd = _norm_cwd(profile.cwd) if profile.cwd else ""
        candidates: list[tuple[float, Path]] = []
        for slug_dir in self.root.iterdir():
            if not slug_dir.is_dir():
                continue
            for f in slug_dir.glob(self.glob):
                try:
                    candidates.append((f.stat().st_mtime, f))
                except OSError:
                    continue
        candidates.sort(key=lambda t: t[0], reverse=True)

        out: list[ExternalSession] = []
        for mtime, f in candidates[:_SCAN_FILES]:
            sess = self._read_one(f, mtime, want_cwd)
            if sess is not None:
                out.append(sess)
                if len(out) >= limit:
                    break
        return out

    def _read_one(
        self, path: Path, mtime: float, want_cwd: str
    ) -> ExternalSession | None:
        sid = ""
        cwd = ""
        preview = ""
        turns = 0
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as fh:
                for i, line in enumerate(fh):
                    if i >= _SCAN_LINES:  # best-effort head scan only
                        break
                    try:
                        rec = json.loads(line)
                    except ValueError:
                        continue
                    if not isinstance(rec, dict):
                        continue
                    sid = sid or str(rec.get("sessionId") or "")
                    cwd = cwd or str(rec.get("cwd") or "")
                    if rec.get("type") == "user":
                        turns += 1
                        if not preview:
                            text = _first_text(
                                (rec.get("message") or {}).get("content")
                            )
                            # Skip CLI-injected meta lines, keep real prompts.
                            if text and not text.startswith(("Caveat:", "<")):
                                preview = _clip(text)
        except OSError:
            return None
        if not sid:
            # claude names the file after the session id.
            sid = path.name[: -len(".jsonl")] if path.name.endswith(".jsonl") \
                else path.stem
        if not sid:
            return None
        if want_cwd and _norm_cwd(cwd) != want_cwd:
            return None
        return ExternalSession(
            kind=self.kind,
            session_id=sid,
            cwd=cwd,
            preview=preview or sid,
            updated_at=_iso_from_mtime(mtime),
            turns=turns,
            active_recently=(time.time() - mtime) < _ACTIVE_RECENT_S,
            mtime=mtime,
        )


class ClaudeSessionAdapter(_JsonlProjectAdapter):
    kind = "claude"
    glob = "*.jsonl"

    def _default_root(self) -> Path:
        return Path.home() / ".claude" / "projects"


class QoderSessionAdapter(_JsonlProjectAdapter):
    kind = "qoder"
    glob = "transcript/*.jsonl"

    def _default_root(self) -> Path:
        return Path.home() / ".qoder" / "projects"


def _hermes_profile_name(profile: AgentProfile) -> str:
    extra = list(getattr(profile, "extra_args", None) or [])
    i = 0
    while i < len(extra):
        tok = extra[i]
        if tok in ("-p", "--profile") and i + 1 < len(extra):
            return str(extra[i + 1])
        if isinstance(tok, str) and tok.startswith("--profile="):
            return tok.split("=", 1)[1]
        i += 1
    return ""


def hermes_state_db_path(profile: AgentProfile, db_path: Path | None = None) -> Path:
    """Read-only Hermes ``state.db`` for this YomR row (never write)."""
    if db_path is not None:
        return db_path
    import os
    env = os.environ.get("HERMES_HOME")
    if env:
        return Path(env) / "state.db"
    name = _hermes_profile_name(profile)
    home = Path.home() / ".hermes"
    if name:
        return home / "profiles" / name / "state.db"
    return home / "state.db"


class HermesSessionAdapter:
    """Hermes ``state.db`` sessions table (read-only, BL-027)."""

    kind = "hermes"

    def __init__(self, db_path: Path | None = None, root: Path | None = None):
        # ``root`` accepted as a directory containing state.db, matching
        # the grok adapter's injected-root tests.
        if db_path is not None:
            self.db_path = Path(db_path)
        elif root is not None:
            candidate = Path(root)
            self.db_path = candidate if candidate.suffix == ".db" else candidate / "state.db"
        else:
            self.db_path = None  # resolved per profile

    def list_sessions(
        self, profile: AgentProfile, limit: int = 20
    ) -> list[ExternalSession]:
        path = hermes_state_db_path(profile, self.db_path)
        if not path.is_file():
            return []
        want_cwd = _norm_cwd(profile.cwd) if profile.cwd else ""
        want_profile = _hermes_profile_name(profile)
        out: list[ExternalSession] = []
        try:
            con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        except sqlite3.Error:
            return []
        try:
            rows = con.execute(
                """
                SELECT id, profile_name, title, cwd, message_count,
                       last_activity_at, ended_at, started_at, archived, hidden
                FROM sessions
                WHERE COALESCE(archived, 0) = 0 AND COALESCE(hidden, 0) = 0
                ORDER BY COALESCE(last_activity_at, started_at, 0) DESC
                LIMIT ?
                """,
                (max(limit * 4, 80),),
            ).fetchall()
        except sqlite3.Error:
            return []
        finally:
            con.close()
        now = time.time()
        for row in rows:
            sid, profile_name, title, cwd, turns, last_at, ended_at, started_at, _arch, _hid = row
            sid = str(sid or "")
            if not sid:
                continue
            cwd = str(cwd or "")
            if want_cwd and cwd and _norm_cwd(cwd) != want_cwd:
                continue
            pname = str(profile_name or "")
            if want_profile and pname and pname != want_profile:
                continue
            mtime = float(last_at or started_at or 0.0)
            out.append(ExternalSession(
                kind=self.kind,
                session_id=sid,
                cwd=cwd,
                preview=_clip(str(title or sid)),
                updated_at=_iso_from_mtime(mtime) if mtime else "",
                turns=int(turns or 0),
                active_recently=(ended_at is None) and mtime > 0
                and (now - mtime) < _ACTIVE_RECENT_S,
                mtime=mtime,
            ))
            if len(out) >= limit:
                break
        return out


def default_adapters() -> dict[str, object]:
    """kind -> adapter with the real home-dir roots. generic/mock: no adapter."""
    return {
        "grok": GrokSessionAdapter(),
        "claude": ClaudeSessionAdapter(),
        "qoder": QoderSessionAdapter(),
        "hermes": HermesSessionAdapter(),
    }


def list_external_sessions(
    profile: AgentProfile, limit: int = 20,
    adapters: dict[str, object] | None = None,
) -> list[ExternalSession]:
    """Sessions in the CLI's own store for this profile (newest first).

    Synchronous (directory walk) — call via `asyncio.to_thread` from routes.
    """
    adapter = (adapters or default_adapters()).get(profile.kind)
    if adapter is None:
        return []
    return adapter.list_sessions(profile, limit=limit)  # type: ignore[attr-defined]


# ---------------------------------------------------------------------------
# BL-099: grok model id from on-disk sidecar (best-effort, strictly read-only)
# ---------------------------------------------------------------------------

def _grok_home() -> Path:
    """Grok's home directory — honours GROK_HOME if set."""
    import os
    env = os.environ.get("GROK_HOME")
    if env:
        return Path(env)
    return Path.home() / ".grok"


def read_grok_model_id(session_id: str) -> str:
    """Best-effort model id from grok's session sidecar.

    Grok writes ``~/.grok/sessions/<encoded-cwd>/<sid>/summary.json`` with
    ``current_model_id`` (the string shown bottom-right in the TUI, e.g.
    ``grok-4.5``). The encoded-cwd is inconsistent on Windows (``%2F`` and
    ``%5C`` variants coexist), so we **glob on the session id** rather than
    trying to reconstruct the path.

    Returns the model id string, or ``""`` if not found / unreadable /
    ``chat_format_version != 1`` (format guard). Never raises into a turn.
    """
    if not session_id:
        return ""
    try:
        grok_sessions = _grok_home() / "sessions"
        if not grok_sessions.is_dir():
            return ""
        # Glob: sessions/*/<session_id>/summary.json — the first (only) hit.
        pattern = f"*/{session_id}/summary.json"
        matches = list(grok_sessions.glob(pattern))
        if len(matches) != 1:
            return ""
        data = json.loads(matches[0].read_text(encoding="utf-8", errors="replace"))
        if not isinstance(data, dict):
            return ""
        # Format guard: only trust chat_format_version == 1.
        version = data.get("chat_format_version")
        if version is not None and version != 1:
            return ""
        mid = data.get("current_model_id")
        return mid if isinstance(mid, str) and mid else ""
    except (OSError, json.JSONDecodeError, ValueError, UnicodeDecodeError):
        return ""
