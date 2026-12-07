"""Phase 1 telemetry: keep what each CLI already prints.

Hermetic fixtures shaped from the 2026-10-24 stream samples in
docs/DESIGN-telemetry-and-surface-parity-2026-10-24.md. No live CLI.
Unknown numbers stay null. Two mutation guards:

- a context window of 0 is unknown, and it is not a percent
- Codex ``cached_input_tokens`` is the cache-read count (the warm SDK
  name ``cached_tokens`` is only the fallback)
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from fastapi.testclient import TestClient

from agent_bridge.models import AgentProfile, Channel, Role, TurnResult
from agent_bridge.runner import (
    _HEADLESS_CLIS,
    _extract_stream_json_reply,
    build_turn_args,
    parse_agy_stream,
)
from agent_bridge.runtime.adapters.acp import ingest_acp_message
from agent_bridge.runtime.adapters.codex import ingest_codex_event
from agent_bridge.runtime.adapters.stream_json import ingest_stream_json_event
from agent_bridge.runtime.event import RuntimeEvent
from agent_bridge.runtime.reducer import RunSnapshot, apply_event
from agent_bridge.runtime.registry import _bound_payload
from agent_bridge.runtime.types import EventKind, SemanticState
from agent_bridge.store import ConversationStore
from agent_bridge.telemetry import (
    cache_read_count,
    codex_usage_from_stdout,
    context_window,
    fill_pct,
    from_acp_update,
    from_agy_envelope,
    from_codex_usage,
    merge_telemetry,
    rate_limit_from_event,
    with_rate_limit,
    with_ratio,
)
from agent_bridge.warm import extract_usage
from agent_bridge.web.app import create_app
from agent_bridge.web.markup import usage_meta

FIXTURES = Path(__file__).parent / "fixtures" / "p0_runtime"
TOKEN = "test-token"


def _claude_result() -> dict:
    """Synthetic Claude result. Field names from the design stream sample.

    No session id, no secret, no thinking text. The last iteration is large
    enough that a real window yields a non-zero percent (25).
    """
    return {
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "result": "OK",
        "total_cost_usd": 0.02,
        "usage": {
            "input_tokens": 11,
            "output_tokens": 4,
            "cache_read_input_tokens": 250000,
            "cache_creation_input_tokens": 0,
            "iterations": [
                {
                    "input_tokens": 10,
                    "cache_read_input_tokens": 250000,
                    "cache_creation_input_tokens": 0,
                }
            ],
        },
        "modelUsage": {
            "claude-opus-5-5": {
                "contextWindow": 1000000,
                "costUSD": 0.02,
                "costBasis": "list",
            }
        },
    }


def _claude_rate() -> dict:
    return {
        "type": "rate_limit_event",
        "rate_limit_info": {
            "status": "allowed",
            "unifiedWindows": {
                "five_hour": {"utilization": 0.42, "resetsAt": 1780000000},
                "seven_day": {"utilization": 0.15, "resetsAt": 1780500000},
            },
        },
    }


def _qoder_result() -> dict:
    """Qoder sample: ratio 0.13, window 0, token counters all 0, credits set."""
    return {
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "result": "OK",
        "total_cost_usd": 0,
        "total_credits": 1.5,
        "usage": {
            "input_tokens": 0,
            "output_tokens": 0,
            "cache_read_input_tokens": 0,
            "cache_creation_input_tokens": 0,
            "context_usage_ratio": 0.13,
            "iterations": [],
        },
        "modelUsage": {
            "qmodel_38max": {"contextWindow": 0, "credits": 1.5}
        },
    }


def _claude_fields() -> dict:
    init_model = "claude-opus-5-5"
    return with_rate_limit(
        extract_usage(_claude_result(), primary_model=init_model),
        rate_limit_from_event(_claude_rate()),
    )


def _snap(run_id: str, conv_id: str, surface: str, telem: dict | None) -> RunSnapshot:
    return RunSnapshot(
        run_id=run_id,
        conversation_id=conv_id,
        generation=1,
        kind=surface,
        surface=surface,
        mode="headless",
        semantic_state=SemanticState.COMPLETED,
        started_at="2026-10-24T00:00:00Z",
        updated_at="2026-10-24T00:00:01Z",
        ended_at="2026-10-24T00:00:01Z",
        telemetry=dict(telem or {}),
    )


# -- mutation guard 1: window 0 is unknown -----------------------------------


def test_mutation_window_zero_is_unknown_not_a_percent():
    assert context_window(0) is None
    assert context_window(None) is None
    assert fill_pct(0, 100) is None
    fields = extract_usage(_qoder_result(), primary_model="Qwen3.8-Max")
    telem = fields["telemetry"]
    assert telem["context_window"] is None
    assert telem["context_window"] != 0
    assert telem["fill_pct"] is None
    assert telem["context_usage_ratio"] == 0.13
    assert telem["total_credits"] == 1.5
    assert telem["cost_list_usd"] is None
    assert telem["input_tokens"] is None
    assert telem["output_tokens"] is None
    # Legacy ints stay 0 so the existing bubble still treats 0 as unknown.
    assert fields["context_tokens"] == 0
    assert "cost" not in "".join(TurnResult(ok=True, reply="OK", **fields).usage_payload())


# -- mutation guard 2: exec cache key wins -----------------------------------


def test_mutation_cached_input_tokens_beats_cached_tokens():
    """A reader of only ``cached_tokens`` would store 0 for exec JSON."""
    exec_only = {"cached_input_tokens": 17, "input_tokens": 20}
    assert "cached_tokens" not in exec_only
    assert cache_read_count(exec_only) == 17
    assert from_codex_usage(exec_only)["cache_read_tokens"] == 17
    assert from_codex_usage({"cached_tokens": 9, "output_tokens": 1})[
        "cache_read_tokens"
    ] == 9
    both = from_codex_usage({
        "cached_input_tokens": 17,
        "cached_tokens": 9,
        "input_tokens": 3,
    })
    assert both["cache_read_tokens"] == 17
    assert from_codex_usage({"input_tokens": 3, "output_tokens": 1})[
        "cache_read_tokens"
    ] is None


def test_codex_exec_fixture_keeps_usage_and_cache_key():
    raw = json.loads((FIXTURES / "codex_exec_events.json").read_text(encoding="utf-8"))
    completed = next(ev for ev in raw if ev.get("type") == "turn.completed")
    telem = from_codex_usage(completed["usage"])
    assert telem["input_tokens"] == 27696
    assert telem["cache_read_tokens"] == 24064
    assert telem["cache_write_input_tokens"] == 0
    assert telem["output_tokens"] == 157
    assert telem["reasoning_output_tokens"] == 0
    assert telem["context_window"] is None
    assert telem["fill_pct"] is None
    assert "thread_id" not in json.dumps(telem)
    ingested = ingest_codex_event(completed)
    assert ingested[0]["kind"] == EventKind.PROCESS_ALIVE
    assert ingested[0]["payload"]["telemetry"]["cache_read_tokens"] == 24064
    stdout = "\n".join(json.dumps(ev) for ev in raw)
    assert codex_usage_from_stdout(stdout)["cache_read_tokens"] == 24064


# -- Claude windows and Qoder ratio ------------------------------------------


def test_claude_rate_limit_and_context_window_round_trip():
    fields = _claude_fields()
    telem = fields["telemetry"]
    assert telem["usage_source"] == "cli"
    assert telem["model_id"] == "claude-opus-5-5"
    assert telem["context_window"] == 1000000
    assert telem["context_used_tokens"] == 250010
    assert telem["fill_pct"] == 25
    assert telem["cost_list_usd"] == 0.02
    assert telem["cost_basis"] == "list"
    limit = telem["rate_limit"]
    assert limit["status"] == "allowed"
    assert limit["five_hour"]["utilization"] == 0.42
    assert limit["five_hour"]["resets_at"] == 1780000000
    assert limit["seven_day"]["utilization"] == 0.15
    assert limit["seven_day"]["resets_at"] == 1780500000
    assert fields["context_tokens"] == 1000000
    payload = TurnResult(ok=True, reply="OK", **fields).usage_payload()
    assert "cost_list_usd" not in payload
    assert payload["telemetry"]["cost_list_usd"] == 0.02
    meta = str(usage_meta(json.dumps(payload)))
    assert "0.02" not in meta
    assert "cost" not in meta.lower()
    assert "25% ctx" in meta

    events = [
        {"type": "system", "subtype": "init", "model": "claude-opus-5-5"},
        _claude_rate(),
        _claude_result(),
    ]
    # A session id on the wire must not land in the stored object.
    events[2] = {**events[2], "session_id": "not-a-real-session"}
    stdout = "\n".join(json.dumps(ev) for ev in events)
    reply, _sid, usage, err, _klass = _extract_stream_json_reply(stdout, "", None)
    assert err == ""
    assert reply == "OK"
    assert usage["telemetry"]["context_window"] == 1000000
    assert usage["telemetry"]["fill_pct"] == 25
    assert usage["telemetry"]["rate_limit"]["five_hour"]["utilization"] == 0.42
    assert "not-a-real-session" not in json.dumps(usage["telemetry"])
    rate_events = ingest_stream_json_event(_claude_rate())
    assert rate_events[0]["payload"]["telemetry"]["rate_limit"]["seven_day"][
        "utilization"
    ] == 0.15


def test_payload_bound_keeps_plan_limit_past_sixteen_keys():
    telem = _claude_fields()["telemetry"]
    assert len(telem) > 16
    bounded = _bound_payload({"telemetry": telem})
    assert bounded["telemetry"]["rate_limit"]["five_hour"]["utilization"] == 0.42
    assert bounded["telemetry"]["context_window"] == 1000000
    assert bounded["telemetry"]["model_id"] == "claude-opus-5-5"


def test_reported_zero_utilization_is_kept():
    rate = rate_limit_from_event({
        "rate_limit_info": {
            "unifiedWindows": {
                "five_hour": {"utilization": 0.0, "resetsAt": 1780000001},
            }
        }
    })
    assert rate["five_hour"]["utilization"] == 0.0
    assert rate["seven_day"] is None


def test_cli_output_flags_unchanged():
    assert _HEADLESS_CLIS["grok"] == ("grok", "plain")
    assert _HEADLESS_CLIS["claude"] == ("claude", "stream-json")
    assert _HEADLESS_CLIS["qoder"] == ("qodercli", "stream-json")
    _args, _sid = build_turn_args(
        AgentProfile(id="goose", label="Goose", kind="goose"), "OK", ""
    )
    assert "--output-format" in _args
    assert _args[_args.index("--output-format") + 1] == "text"
    agy_args, _ = build_turn_args(
        AgentProfile(id="agy", label="AGY", kind="agy"), "OK", ""
    )
    assert agy_args[agy_args.index("--output-format") + 1] == "stream-json"


# -- AGY and ACP -------------------------------------------------------------


def test_agy_error_stays_an_error_and_usage_is_kept():
    line = json.dumps({
        "event": "result",
        "status": "ERROR",
        "error": "RESOURCE_EXHAUSTED",
        "result": {
            "status": "ERROR",
            "error": "RESOURCE_EXHAUSTED",
            "usage": {
                "input_tokens": 3,
                "output_tokens": 1,
                "thinking_tokens": 2,
                "cache_read_tokens": 4,
                "total_tokens": 10,
            },
        },
    })
    reply, _sid, err, complete = parse_agy_stream(line, "fallback")
    assert complete is True
    assert err
    assert "RESOURCE_EXHAUSTED" in err
    telem = from_agy_envelope(json.loads(line))
    assert telem["input_tokens"] == 3
    assert telem["output_tokens"] == 1
    assert telem["thinking_tokens"] == 2
    assert telem["cache_read_tokens"] == 4
    assert telem["total_tokens"] == 10
    assert telem["context_window"] is None
    assert telem["fill_pct"] is None
    assert reply != err


def test_acp_usage_update_does_not_wipe_and_goose_size_is_not_a_window():
    first = from_acp_update({
        "sessionUpdate": "usage_update",
        "usage": {"input_tokens": 12, "output_tokens": 0},
    })
    assert first["input_tokens"] == 12
    assert first["output_tokens"] == 0
    assert from_acp_update({"sessionUpdate": "usage_update"}) is None
    assert from_acp_update({
        "sessionUpdate": "usage_update", "usage": {},
    }) is None
    kept = merge_telemetry(first, from_acp_update({"sessionUpdate": "usage_update"}))
    assert kept["input_tokens"] == 12
    # Goose sends used/size, not the named counters. Do not invent a window.
    goose = {"sessionUpdate": "usage_update", "used": 36069, "size": 128000}
    assert from_acp_update(goose) is None
    emitted = ingest_acp_message({
        "method": "session/update",
        "params": {"update": goose},
    })
    assert "telemetry" not in emitted[0]["payload"]


def test_reducer_keeps_telemetry_on_the_terminal_event():
    telem = _claude_fields()["telemetry"]
    snap = RunSnapshot(run_id="r", conversation_id="c", generation=1)
    snap = apply_event(snap, RuntimeEvent(
        run_id="r", generation=1, seq=1, ts="t",
        kind=EventKind.COMPLETED, summary="result",
        payload={"telemetry": telem},
    ))
    assert snap.semantic_state == SemanticState.COMPLETED
    assert snap.telemetry["fill_pct"] == 25
    assert snap.telemetry["rate_limit"]["five_hour"]["utilization"] == 0.42
    assert snap.as_dict()["telemetry"]["context_window"] == 1000000
    empty = RunSnapshot(run_id="r2", conversation_id="c", generation=1)
    assert "telemetry" not in empty.as_dict()


# -- store and API -----------------------------------------------------------


async def test_store_migration_run_column_and_surface_limits(config):
    import aiosqlite

    db_path = config.db_path
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    db = await aiosqlite.connect(db_path)
    # Pre-telemetry runtime_runs: every column the upsert writes except the
    # new one, so init must ALTER rather than CREATE.
    await db.execute(
        "CREATE TABLE runtime_runs ("
        " run_id TEXT PRIMARY KEY,"
        " conversation_id TEXT NOT NULL,"
        " generation INTEGER NOT NULL,"
        " kind TEXT NOT NULL DEFAULT '',"
        " surface TEXT NOT NULL DEFAULT '',"
        " mode TEXT NOT NULL DEFAULT '',"
        " session_id TEXT NOT NULL DEFAULT '',"
        " pid INTEGER,"
        " pid_start TEXT NOT NULL DEFAULT '',"
        " semantic_state TEXT NOT NULL,"
        " failure_kind TEXT NOT NULL DEFAULT '',"
        " summary TEXT NOT NULL DEFAULT '',"
        " tool_name TEXT NOT NULL DEFAULT '',"
        " tool_target TEXT NOT NULL DEFAULT '',"
        " wait_kind TEXT NOT NULL DEFAULT '',"
        " orphan_possible INTEGER NOT NULL DEFAULT 0,"
        " started_at TEXT NOT NULL,"
        " updated_at TEXT NOT NULL,"
        " ended_at TEXT NOT NULL DEFAULT '',"
        " last_evidence_at TEXT NOT NULL DEFAULT '',"
        " last_seq INTEGER NOT NULL DEFAULT 0,"
        " extra_json TEXT NOT NULL DEFAULT '',"
        " bridge_boot_id TEXT NOT NULL DEFAULT '',"
        " bridge_pid INTEGER)"
    )
    await db.commit()
    await db.close()

    store = ConversationStore(db_path)
    await store.init()
    cur = await store.db.execute("PRAGMA table_info(runtime_runs)")
    cols = {row["name"] for row in await cur.fetchall()}
    assert "telemetry_json" in cols
    cur = await store.db.execute(
        "SELECT name FROM sqlite_master WHERE name = 'surface_plan_limits'"
    )
    assert await cur.fetchone() is not None

    conv = await store.create_conversation("claude", Channel.WEB.value)
    fields = _claude_fields()
    payload = json.dumps(TurnResult(ok=True, reply="OK", **fields).usage_payload())
    await store.upsert_runtime_run(_snap("run-claude", conv.id, "claude", {}))
    await store.add_message(
        conv.id, Role.AGENT.value, "OK", usage_json=payload, run_id="run-claude",
    )
    saved = await store.get_runtime_run("run-claude")
    assert saved.telemetry["context_window"] == 1000000
    assert saved.telemetry["rate_limit"]["seven_day"]["utilization"] == 0.15

    # A later turn with no plan limit must not wipe the five-hour window.
    thin = dict(fields["telemetry"])
    thin["rate_limit"] = None
    thin["context_used_tokens"] = 100
    thin["fill_pct"] = None
    thin_payload = json.dumps({
        "usage_source": "cli",
        "telemetry": thin,
    })
    await store.add_message(
        conv.id, Role.AGENT.value, "again", usage_json=thin_payload, run_id="",
    )
    rows = await store.list_surface_telemetry()
    claude = next(row for row in rows if row["surface"] == "claude")
    assert claude["source"] == "cli"
    assert claude["plan_limits"]["five_hour"]["utilization"] == 0.42
    assert claude["plan_limits"]["seven_day"]["utilization"] == 0.15
    assert claude["context"]["context_used_tokens"] == 100
    assert claude["context"]["context_window"] == 1000000
    assert claude["updated_at"]

    # Empty upsert does not blank the run column.
    await store.upsert_runtime_run(_snap("run-claude", conv.id, "claude", {}))
    assert (await store.get_runtime_run("run-claude")).telemetry["fill_pct"] == 25

    # A bounded snapshot that lost the plan must not replace the stored one.
    stripped = dict(saved.telemetry)
    stripped["rate_limit"] = None
    await store.upsert_runtime_run(_snap("run-claude", conv.id, "claude", stripped))
    kept = await store.get_runtime_run("run-claude")
    assert kept.telemetry["rate_limit"]["five_hour"]["utilization"] == 0.42

    qoder_fields = with_ratio(
        extract_usage(_qoder_result()),
        0.13,
    )
    qoder = await store.create_conversation("qoder", Channel.WEB.value)
    qpayload = json.dumps(
        TurnResult(ok=True, reply="OK", **qoder_fields).usage_payload()
    )
    await store.add_message(qoder.id, Role.AGENT.value, "OK", usage_json=qpayload)
    rows = await store.list_surface_telemetry()
    qrow = next(row for row in rows if row["surface"] == "qoder")
    assert qrow["plan_limits"] is None
    assert qrow["context"]["context_window"] is None
    assert qrow["context"]["context_window"] != 0
    assert qrow["context"]["fill_pct"] is None
    assert qrow["context"]["context_usage_ratio"] == 0.13
    assert claude["surface"] != qrow["surface"]
    await store.close()


def test_api_telemetry_is_additive(config):
    """Message JSON gains telemetry only when present. Unknown is null."""
    # Schema from the app. Seed after close so the HTTP reads committed rows.
    with TestClient(create_app(config)) as client:
        pass
    db = sqlite3.connect(config.db_path)
    fields = _claude_fields()
    payload = json.dumps(TurnResult(ok=True, reply="OK", **fields).usage_payload())
    db.execute(
        "INSERT INTO conversations"
        " (id, agent_id, channel, title, created_at, updated_at)"
        " VALUES ('c-tel', 'claude', 'web', 'tel', ?, ?)",
        ("2026-10-24T00:00:00Z", "2026-10-24T00:00:02Z"),
    )
    db.execute(
        "INSERT INTO messages"
        " (conversation_id, role, content, created_at, usage_json, run_id)"
        " VALUES ('c-tel', 'user', 'hi', '2026-10-24T00:00:00Z', '', '')"
    )
    db.execute(
        "INSERT INTO messages"
        " (conversation_id, role, content, created_at, usage_json, run_id)"
        " VALUES ('c-tel', 'agent', 'OK', '2026-10-24T00:00:02Z', ?, 'run-1')",
        (payload,),
    )
    db.execute(
        "INSERT INTO surface_plan_limits"
        " (surface, plan_json, context_json, source, updated_at)"
        " VALUES ('claude', ?, ?, 'cli', '2026-10-24T00:00:02Z')",
        (
            json.dumps(fields["telemetry"]["rate_limit"]),
            json.dumps({
                "context_window": 1000000,
                "context_used_tokens": 250010,
                "context_usage_ratio": None,
                "fill_pct": 25,
            }),
        ),
    )
    db.commit()
    db.close()

    headers = {"Authorization": f"Bearer {TOKEN}"}
    with TestClient(create_app(config)) as client:
        meta = client.get("/api/v1/meta", headers=headers).json()
        assert meta["api_revision"] == 3
        assert "telemetry" in meta["capabilities"]
        msgs = client.get(
            "/api/v1/conversations/c-tel/messages", headers=headers
        ).json()["messages"]
        user = next(m for m in msgs if m["role"] == "user")
        agent = next(m for m in msgs if m["role"] == "agent")
        assert set(user.keys()) == {
            "id", "conversation_id", "role", "content", "created_at",
        }
        assert agent["telemetry"]["fill_pct"] == 25
        assert agent["telemetry"]["cost_list_usd"] == 0.02
        assert "not-a-real-session" not in json.dumps(agent)
        body = client.get(
            "/api/v1/conversations/c-tel/telemetry", headers=headers
        ).json()
        assert body["conversation_id"] == "c-tel"
        assert body["telemetry"]["rate_limit"]["five_hour"]["utilization"] == 0.42
        assert body["context_fill"]["fill_pct"] == 25
        surfaces = client.get("/api/v1/telemetry", headers=headers).json()["surfaces"]
        claude = next(row for row in surfaces if row["surface"] == "claude")
        assert claude["source"] == "cli"
        assert claude["plan_limits"]["seven_day"]["resets_at"] == 1780500000
        assert claude["context"]["fill_pct"] == 25
        assert claude["context"]["context_window"] != 0
        missing = client.get(
            "/api/v1/conversations/missing/telemetry", headers=headers
        )
        assert missing.status_code == 404
