"""Machine-session adapters (BL-027) — hermetic against tmp_path stores.

Fixture layouts mirror the real on-disk formats verified on Laptop (2026-07-29):
grok summary.json trees, claude/qoder project-slug JSONL transcripts.
"""

from __future__ import annotations

import json
import os
import time
import urllib.parse

from agent_bridge.models import AgentProfile
from agent_bridge.session_index import (
    ClaudeSessionAdapter,
    GrokSessionAdapter,
    QoderSessionAdapter,
    list_external_sessions,
    read_grok_model_id,
)

CWD = "C:\\Projects\\Demo"
OTHER_CWD = "C:\\Projects\\Other"


def _profile(kind: str) -> AgentProfile:
    return AgentProfile(id=kind, label=kind, kind=kind, cwd=CWD)


def _age(path, seconds: float) -> None:
    old = time.time() - seconds
    os.utime(path, (old, old))


# -- grok: sessions/<urlencoded-cwd>/<sid>/summary.json ----------------


def _grok_session(root, cwd: str, sid: str, title: str, age_s: float = 3600):
    sess = root / urllib.parse.quote(cwd, safe="") / sid
    sess.mkdir(parents=True)
    summary = sess / "summary.json"
    summary.write_text(json.dumps({
        "info": {"id": sid, "cwd": cwd},
        "generated_title": title,
        "updated_at": "2026-07-29T03:00:00.000Z",
        "num_messages": 6,
    }), encoding="utf-8")
    _age(summary, age_s)


def test_grok_adapter_lists_and_filters_by_cwd(tmp_path):
    root = tmp_path / "grok-sessions"
    _grok_session(root, CWD, "sid-a", "Fix the tests")
    _grok_session(root, OTHER_CWD, "sid-b", "Other project")

    sessions = GrokSessionAdapter(root=root).list_sessions(_profile("grok"))

    assert [s.session_id for s in sessions] == ["sid-a"]
    s = sessions[0]
    assert s.kind == "grok"
    assert s.preview == "Fix the tests"
    assert s.turns == 6
    assert not s.active_recently  # aged 1h


def test_grok_adapter_flags_recent_sessions(tmp_path):
    root = tmp_path / "grok-sessions"
    _grok_session(root, CWD, "sid-hot", "Live one", age_s=5)

    sessions = GrokSessionAdapter(root=root).list_sessions(_profile("grok"))
    assert sessions[0].active_recently


def test_grok_adapter_missing_root_is_empty(tmp_path):
    adapter = GrokSessionAdapter(root=tmp_path / "nope")
    assert adapter.list_sessions(_profile("grok")) == []


# -- claude / qoder: projects/<slug>/…<sid>.jsonl ----------------------


def _jsonl_lines(sid: str, cwd: str, prompt: str) -> str:
    lines = [
        {"type": "system", "cwd": cwd, "sessionId": sid},
        {"type": "user", "cwd": cwd, "sessionId": sid,
         "message": {"role": "user", "content": "Caveat: injected meta"}},
        {"type": "user", "cwd": cwd, "sessionId": sid,
         "message": {"role": "user",
                     "content": [{"type": "text", "text": prompt}]}},
        {"type": "assistant", "cwd": cwd, "sessionId": sid,
         "message": {"role": "assistant", "content": "done"}},
    ]
    return "\n".join(json.dumps(line) for line in lines) + "\n"


def _claude_session(root, cwd, sid, prompt, age_s=3600):
    slug = root / "some-slug"
    slug.mkdir(parents=True, exist_ok=True)
    f = slug / f"{sid}.jsonl"
    f.write_text(_jsonl_lines(sid, cwd, prompt), encoding="utf-8")
    _age(f, age_s)


def test_claude_adapter_reads_sid_cwd_preview(tmp_path):
    root = tmp_path / "claude-projects"
    _claude_session(root, CWD, "c-sid-1", "refactor the store", age_s=7200)
    _claude_session(root, CWD, "c-sid-2", "newer prompt", age_s=60)
    _claude_session(root, OTHER_CWD, "c-sid-3", "elsewhere")

    sessions = ClaudeSessionAdapter(root=root).list_sessions(_profile("claude"))

    assert [s.session_id for s in sessions] == ["c-sid-2", "c-sid-1"]  # newest first
    assert sessions[0].preview == "newer prompt"  # Caveat line skipped
    assert sessions[0].turns == 2
    assert sessions[1].preview == "refactor the store"


def test_qoder_adapter_scans_transcript_subdir(tmp_path):
    root = tmp_path / "qoder-projects"
    slug = root / "proj-slug" / "transcript"
    slug.mkdir(parents=True)
    f = slug / "task-1.session.execution.jsonl"
    f.write_text(_jsonl_lines("q-sid-1", CWD, "build the thing"),
                 encoding="utf-8")

    sessions = QoderSessionAdapter(root=root).list_sessions(_profile("qoder"))
    assert [s.session_id for s in sessions] == ["q-sid-1"]
    assert sessions[0].kind == "qoder"


def test_jsonl_adapter_skips_garbage_and_falls_back_to_stem(tmp_path):
    root = tmp_path / "claude-projects"
    slug = root / "slug"
    slug.mkdir(parents=True)
    # No sessionId inside — the filename stem is the sid (claude convention).
    f = slug / "deadbeef.jsonl"
    f.write_text('not-json\n{"cwd": "%s"}\n' % CWD.replace("\\", "\\\\"),
                 encoding="utf-8")

    sessions = ClaudeSessionAdapter(root=root).list_sessions(_profile("claude"))
    assert [s.session_id for s in sessions] == ["deadbeef"]
    assert sessions[0].preview == "deadbeef"  # no prompt found


def test_cwd_filter_normalizes_separators_and_case(tmp_path):
    root = tmp_path / "claude-projects"
    _claude_session(root, "c:/projects/demo", "c-sid-x", "posix-ish cwd")

    sessions = ClaudeSessionAdapter(root=root).list_sessions(_profile("claude"))
    assert [s.session_id for s in sessions] == ["c-sid-x"]


def test_list_external_sessions_dispatch(tmp_path):
    root = tmp_path / "grok-sessions"
    _grok_session(root, CWD, "sid-a", "Hello")
    adapters = {"grok": GrokSessionAdapter(root=root)}

    assert len(list_external_sessions(_profile("grok"), adapters=adapters)) == 1
    # kinds without an adapter (generic / mock) list nothing
    assert list_external_sessions(_profile("generic"), adapters=adapters) == []


# -- BL-099: read_grok_model_id (best-effort sidecar reader) -----------------


def test_read_grok_model_id_valid(tmp_path, monkeypatch):
    """BL-099: valid summary.json → current_model_id returned."""
    monkeypatch.setenv("GROK_HOME", str(tmp_path))
    sess = tmp_path / "sessions" / "encoded-cwd" / "test-sid"
    sess.mkdir(parents=True)
    (sess / "summary.json").write_text(json.dumps({
        "chat_format_version": 1,
        "current_model_id": "grok-4.5",
        "info": {"id": "test-sid"},
    }), encoding="utf-8")

    assert read_grok_model_id("test-sid") == "grok-4.5"


def test_read_grok_model_id_empty_session_id(tmp_path, monkeypatch):
    """BL-099: empty session_id → empty string, no filesystem access."""
    monkeypatch.setenv("GROK_HOME", str(tmp_path))
    assert read_grok_model_id("") == ""


def test_read_grok_model_id_missing_file(tmp_path, monkeypatch):
    """BL-099: session dir exists but no summary.json → empty string."""
    monkeypatch.setenv("GROK_HOME", str(tmp_path))
    (tmp_path / "sessions" / "cwd" / "no-sid").mkdir(parents=True)
    assert read_grok_model_id("missing-sid") == ""


def test_read_grok_model_id_malformed_json(tmp_path, monkeypatch):
    """BL-099: malformed JSON → empty string, never raises."""
    monkeypatch.setenv("GROK_HOME", str(tmp_path))
    sess = tmp_path / "sessions" / "cwd" / "bad-sid"
    sess.mkdir(parents=True)
    (sess / "summary.json").write_text("not valid json {{{", encoding="utf-8")
    assert read_grok_model_id("bad-sid") == ""


def test_read_grok_model_id_wrong_format_version(tmp_path, monkeypatch):
    """BL-099: chat_format_version != 1 → empty string (future format guard)."""
    monkeypatch.setenv("GROK_HOME", str(tmp_path))
    sess = tmp_path / "sessions" / "cwd" / "v2-sid"
    sess.mkdir(parents=True)
    (sess / "summary.json").write_text(json.dumps({
        "chat_format_version": 2,
        "current_model_id": "grok-5.0",
    }), encoding="utf-8")
    assert read_grok_model_id("v2-sid") == ""


def test_read_grok_model_id_no_format_version_still_works(tmp_path, monkeypatch):
    """BL-099: missing chat_format_version → accepted (None guard passes)."""
    monkeypatch.setenv("GROK_HOME", str(tmp_path))
    sess = tmp_path / "sessions" / "cwd" / "no-ver"
    sess.mkdir(parents=True)
    (sess / "summary.json").write_text(json.dumps({
        "current_model_id": "grok-4.5",
    }), encoding="utf-8")
    assert read_grok_model_id("no-ver") == "grok-4.5"


def test_read_grok_model_id_missing_model_id_field(tmp_path, monkeypatch):
    """BL-099: summary exists but no current_model_id → empty string."""
    monkeypatch.setenv("GROK_HOME", str(tmp_path))
    sess = tmp_path / "sessions" / "cwd" / "no-model"
    sess.mkdir(parents=True)
    (sess / "summary.json").write_text(json.dumps({
        "chat_format_version": 1,
        "info": {"id": "no-model"},
    }), encoding="utf-8")
    assert read_grok_model_id("no-model") == ""


def test_read_grok_model_id_no_sessions_dir(tmp_path, monkeypatch):
    """BL-099: GROK_HOME/sessions doesn't exist → empty string."""
    monkeypatch.setenv("GROK_HOME", str(tmp_path))
    # No sessions dir created at all.
    assert read_grok_model_id("any-sid") == ""
