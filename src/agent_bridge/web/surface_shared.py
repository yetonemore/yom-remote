"""Data shared by the hosted UI and /api/v1 for the P1 gaps (G7–G12).

Hosted routes keep their status codes and HTML. They call these helpers
for the bytes and rows. /api/v1 calls the same helpers and returns JSON.
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from pathlib import Path

from fastapi.responses import JSONResponse

from agent_bridge.models import Channel
from agent_bridge.runtime.registry import PERSIST_EVENT_CAP
from agent_bridge.session_index import list_external_sessions, read_grok_model_id
from agent_bridge.snippets import SnippetConflict, SnippetStore
from agent_bridge.web.markup import context_fill_view

# Hosted machine-session partial lists at most this many rows.
SESSION_LIST_LIMIT = 20
_SNIPPET_KINDS = ("templates", "bits")
_EMPTY_FILL = {
    "context_used_tokens": 0,
    "context_tokens": 0,
    "cumulative_tokens": 0,
    "fill_pct": None,
    "over_capacity": False,
}


def model_id_from_messages(messages) -> str:
    """Last agent bubble with a CLI-reported model_id, else empty (AB-D48)."""
    for message in reversed(list(messages or [])):
        if getattr(message, "role", None) != "agent":
            continue
        raw = getattr(message, "usage_json", None) or ""
        if not raw:
            continue
        try:
            data = json.loads(raw)
        except (TypeError, ValueError, json.JSONDecodeError):
            continue
        if not isinstance(data, dict) or data.get("usage_source") != "cli":
            continue
        mid = data.get("model_id")
        if isinstance(mid, str) and mid.strip():
            return mid.strip()
    return ""


def latest_cli_usage(messages) -> dict | None:
    """Newest agent ``usage_json`` the bubble meta would render."""
    for message in reversed(list(messages or [])):
        if getattr(message, "role", None) != "agent":
            continue
        raw = getattr(message, "usage_json", None) or ""
        if not raw:
            continue
        try:
            data = json.loads(raw)
        except (TypeError, ValueError, json.JSONDecodeError):
            continue
        if isinstance(data, dict) and data.get("usage_source") == "cli":
            return data
    return None


def context_fill_from_messages(messages) -> dict:
    data = latest_cli_usage(messages)
    if data is None:
        return dict(_EMPTY_FILL)
    return context_fill_view(data)


async def resolve_model_id(conv, profile, messages) -> str:
    """Chat-page model: last CLI model_id, else the Grok session sidecar."""
    model_id = model_id_from_messages(messages)
    if (
        not model_id
        and getattr(conv, "agent_session_id", "")
        and profile is not None
        and getattr(profile, "kind", "") == "grok"
    ):
        model_id = await asyncio.to_thread(
            read_grok_model_id, conv.agent_session_id
        )
    return model_id


async def message_run_events(store, conv_id: str, msg_id: int) -> list[dict] | None:
    """Journal events for one message's run. None when the hosted page 404s."""
    msg = await store.get_message(msg_id)
    if msg is None or msg.conversation_id != conv_id or not msg.run_id:
        return None
    snap = await store.get_runtime_run(msg.run_id)
    if snap is None or snap.conversation_id != conv_id:
        return None
    events = await store.load_runtime_events(
        msg.run_id, after_seq=0, limit=PERSIST_EVENT_CAP
    )
    return [event.as_dict() for event in events]


async def hosted_turn_state(store, service, conv_id: str) -> dict:
    """JSON body of hosted ``GET /c/{id}/turn``."""
    messages = await store.list_messages(conv_id, limit=1)
    last_id = messages[-1].id if messages else 0
    state = "running" if service.turn_running(conv_id) else "idle"
    view = service.turn_view(conv_id) if state == "running" else None
    generation = service.current_generation(conv_id)
    if generation == 0:
        generation = await store.max_runtime_generation(conv_id)
    body = {
        "state": state,
        "last_message_id": last_id,
        "generation": generation,
        "turn": view,
    }
    if view is None:
        durable = await service.durable_run_view(conv_id)
        if durable is not None:
            body["last_run"] = durable["run"]
        conv = await store.get_conversation(conv_id)
        profile = service.config.agent(conv.agent_id) if conv else None
        body["capabilities"] = service.capabilities_for(conv_id, profile)
    return body


async def hosted_runtime_replay(
    service, conv_id: str, after_seq: int = 0, generation: int | None = None,
) -> dict:
    """JSON body of hosted ``GET /c/{id}/runtime``."""
    payload = service.runtime.replay(
        conv_id, after_seq=after_seq, generation=generation
    )
    if payload.get("run") is None:
        durable = await service.durable_run_view(
            conv_id, after_seq=after_seq, generation=generation
        )
        if durable is not None:
            durable["elapsed_s"] = None
            durable["quiet_s"] = None
            durable["running"] = False
            return durable
    payload["elapsed_s"] = service.turn_elapsed(conv_id)
    payload["quiet_s"] = service.turn_quiet_for(conv_id)
    payload["running"] = service.turn_running(conv_id)
    return payload


def _page_size() -> int:
    from agent_bridge.web import routes

    return routes.PAGE_SIZE


async def session_runtime_view(
    app, conv, *, after_seq: int = 0, generation: int | None = None,
) -> dict:
    """Model, warm state, context fill, and the hosted turn + runtime bodies."""
    store = app.state.store
    service = app.state.service
    profile = app.state.config.agent(conv.agent_id)
    messages = await store.list_messages(conv.id, limit=_page_size())
    model = await resolve_model_id(conv, profile, messages)
    warm = bool(profile and profile.warm)
    warm_hot = bool(service.is_warm(conv.id))
    if warm and warm_hot:
        warm_state = "hot"
    elif warm:
        warm_state = "cold"
    else:
        warm_state = "headless"
    return {
        "model": model,
        "warm": warm,
        "warm_hot": warm_hot,
        "warm_state": warm_state,
        "context_fill": context_fill_from_messages(messages),
        "running": service.turn_running(conv.id),
        "capabilities": service.capabilities_for(conv.id, profile),
        "turn": await hosted_turn_state(store, service, conv.id),
        "runtime": await hosted_runtime_replay(
            service, conv.id, after_seq=after_seq, generation=generation
        ),
    }


async def matching_chats(store, q: str, *, limit: int, agent_id: str | None):
    """Rows for hosted ``GET /search/chats``.

    A non-empty query searches title or message text, then applies the
    surface filter. An empty query lists active chats. Limit is applied
    inside the store call, before the surface filter, matching the page.
    """
    q = (q or "").strip()
    agent_filter = agent_id or None
    if q:
        conversations = await store.search_conversations(q, limit=limit)
        if agent_filter:
            conversations = [
                conv for conv in conversations if conv.agent_id == agent_filter
            ]
    else:
        conversations = await store.list_conversations(
            limit=limit, archived=False, agent_id=agent_filter
        )
    return q, conversations


def clip_snippet(text: str, needle: str, limit: int = 160) -> str:
    """Short single-line window around ``needle`` (or the start of ``text``)."""
    flat = " ".join((text or "").split())
    if not flat:
        return ""
    needle = (needle or "").strip()
    if not needle:
        return flat[:limit]
    idx = flat.lower().find(needle.lower())
    if idx < 0:
        return flat[:limit]
    room = max(limit - len(needle), 0)
    start = max(0, idx - room // 2)
    end = min(len(flat), start + limit)
    start = max(0, end - limit)
    snip = flat[start:end]
    if start > 0:
        snip = "…" + snip[1:]
    if end < len(flat):
        snip = snip[:-1] + "…"
    return snip


async def chat_snippet(store, conv, q: str) -> str:
    """Why this chat matched, or the list label when there is no query."""
    title = conv.title or "New chat"
    needle = (q or "").strip()
    if not needle or needle.lower() in title.lower():
        return clip_snippet(title, needle)
    content = await store.latest_message_matching(conv.id, needle)
    if content:
        return clip_snippet(content, needle)
    return clip_snippet(title, "")


async def external_sessions(app, agent_id: str):
    """CLI sessions for hosted ``GET /agents/{id}/sessions``. None if unknown."""
    profile = app.state.config.agent(agent_id)
    if profile is None:
        return None
    adapters = getattr(app.state, "session_adapters", None)
    sessions = await asyncio.to_thread(
        list_external_sessions, profile, SESSION_LIST_LIMIT, adapters
    )
    store = app.state.store
    for item in sessions:
        conv = await store.find_by_agent_session(agent_id, item.session_id)
        if conv is not None:
            item.attached_conv_id = conv.id
    return sessions


def session_json(item) -> dict:
    return {
        "session_id": item.session_id,
        "kind": item.kind,
        "cwd": item.cwd,
        "preview": item.preview,
        "updated_at": item.updated_at,
        "turns": item.turns,
        "active_recently": bool(item.active_recently),
        "attached_conv_id": item.attached_conv_id or "",
    }


async def export_document(app, conv_id: str) -> dict | None:
    """Fields hosted ``GET /c/{id}/export`` writes into the markdown file."""
    store = app.state.store
    config = app.state.config
    conv = await store.get_conversation(conv_id)
    if conv is None:
        return None
    profile = config.agent(conv.agent_id)
    agent_label = profile.label if profile else conv.agent_id
    exported_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    messages = await store.list_messages(conv_id, limit=100000)
    return {
        "title": conv.title or agent_label,
        "agent": agent_label,
        "machine": config.display_name,
        "created_at": conv.created_at,
        "exported_at": exported_at,
        "messages": [
            {"role": message.role, "created_at": message.created_at,
             "content": message.content}
            for message in messages
        ],
    }


def export_markdown(doc: dict) -> str:
    """Markdown bytes of ``export_document`` (BL-079 layout)."""
    lines = [
        f"# {doc['title']}",
        (
            f"Agent: {doc['agent']} | Machine: {doc['machine']} | "
            f"Created: {doc['created_at']} | Exported: {doc['exported_at']}"
        ),
        "",
    ]
    for message in doc["messages"]:
        lines.append(f"**{message['role']}** · {message['created_at']}")
        lines.append(message["content"])
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def snippet_store(request) -> SnippetStore:
    """Lazy-init the snippet store on app.state. One store for both APIs."""
    if not hasattr(request.app.state, "snippets"):
        path = Path(request.app.state.config.data_dir) / "snippets.json"
        request.app.state.snippets = SnippetStore(path)
    return request.app.state.snippets


def snippet_http_error(exc: Exception) -> JSONResponse:
    """Error body shared by ``/api/snippets`` and ``/api/v1/snippets``."""
    if isinstance(exc, SnippetConflict):
        return JSONResponse(
            {"error": str(exc), "current": exc.current},
            status_code=409,
        )
    if isinstance(exc, KeyError):
        return JSONResponse({"error": "not found"}, status_code=404)
    return JSONResponse({"error": str(exc)}, status_code=400)


async def read_snippets(store: SnippetStore) -> dict:
    return await asyncio.to_thread(store.list_all)


async def add_snippet(store: SnippetStore, kind: str, name: str, text: str) -> dict:
    return await asyncio.to_thread(store.add, kind, name, text)


async def edit_snippet(
    store: SnippetStore, kind: str, snippet_id: str, name: str, text: str,
    expected_rev: int | None,
) -> dict:
    return await asyncio.to_thread(
        store.update, kind, snippet_id, name, text, expected_rev
    )


async def remove_snippet(store: SnippetStore, kind: str, snippet_id: str) -> bool:
    return await asyncio.to_thread(store.delete, kind, snippet_id)


async def lookup_snippets(store: SnippetStore, snippet_id: str) -> list[tuple[str, dict]]:
    data = await read_snippets(store)
    hits: list[tuple[str, dict]] = []
    for kind in _SNIPPET_KINDS:
        for row in data.get(kind) or []:
            if row.get("id") == snippet_id:
                hits.append((kind, dict(row)))
    return hits


async def resume_external_session(app, agent_id: str, session_id: str, title: str):
    """Bind a bridge chat to a CLI session. Same call as hosted ``POST /attach``."""
    service = app.state.service
    session_id = (session_id or "").strip()
    title = (title or "").strip()[:80]
    existing = await app.state.store.find_by_agent_session(agent_id, session_id)
    conv = await service.attach_session(
        agent_id, session_id, Channel.WEB.value, title=title
    )
    return conv, existing is None
