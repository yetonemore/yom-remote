"""Web routes — phone-first chat pages + HTMX partials."""

from __future__ import annotations

import asyncio
import html
import re
import uuid
from pathlib import Path

from fastapi import APIRouter, File, Form, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.responses import StreamingResponse
from pydantic import BaseModel

from agent_bridge import __version__
from agent_bridge.models import Channel
from agent_bridge.service import TurnBusyError
from agent_bridge.snippets import SnippetConflict
from agent_bridge.surface_roster import picker_label
from agent_bridge.warm import WarmSessionManager
from agent_bridge.web.action_helpers import consume_confirm_token, issue_confirm_tokens
from agent_bridge.web.chat_shared import (
    SSE_HEADERS,
    attachment_rejection,
    btw_block_reason,
    iter_turn_sse,
    safe_filename,
    save_uploads,
    with_attachment_note,
)
from agent_bridge.web.settings_shared import apply_machine_nickname
from agent_bridge.web.surface_shared import (
    add_snippet,
    edit_snippet,
    export_document,
    export_markdown,
    external_sessions,
    hosted_runtime_replay,
    hosted_turn_state,
    matching_chats,
    message_run_events,
    model_id_from_messages,
    read_snippets,
    remove_snippet,
    resolve_model_id,
    resume_external_session,
    snippet_http_error,
    snippet_store,
)

router = APIRouter()


def _model_id_from_messages(messages) -> str:
    """Last agent bubble with CLI-reported model_id, else empty (AB-D48)."""
    return model_id_from_messages(messages)

# Attachments (BL-036) — a narrow, flagged carve-out from the file-transfer
# red line (AB-D26): phone → bridge host only, capped, allowlisted, saved
# under data/uploads/<conv_id>/. Only the saved *paths* join the prompt text
# (still a single argv element); there is no download endpoint.
MAX_ATTACH_COUNT = 5
MAX_ATTACH_BYTES = 16 * 1024 * 1024
ATTACH_EXTS = {
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".heic",
    ".txt", ".md", ".log", ".json", ".yaml", ".yml", ".csv", ".pdf",
}

# Attachment cap — total request body (CLD audit §2.7). The ASGI multipart
# parser buffers the whole body before the route runs; a Content-Length
# pre-check rejects oversized uploads before the host spools them.
MAX_REQUEST_BYTES = 80 * 1024 * 1024  # 80 MB total (5 × 16 MB + overhead)

# Messages rendered per page load / per "load earlier" click (C9).
PAGE_SIZE = 200
# Conversations on the home screen (raised from 30, BL-028 list polish).
CONV_PAGE = 100


@router.get("/health")
def health(request: Request):
    """Open liveness probe.

    I-8: package version and the git commit captured at process start are
    included so a remote caller can see fleet drift. They are read from
    ``app.state.build_identity`` (set once in ``create_app``); this handler
    does not shell out to git. Mode, product name, and busy counts stay off
    this route (BL-049).

    Sync handler + a dedicated SQLite connection (issue #26) so /health
    does not wait on the asyncio store used by in-flight turns.
    """
    service = request.app.state.service
    snap = service.probe_health_sync(timeout_s=1.0)
    identity = getattr(request.app.state, "build_identity", None)
    version = getattr(identity, "version", None) or __version__
    commit = getattr(identity, "sha", None) or "unknown"
    return JSONResponse({
        "ok": bool(snap.get("ok")),
        "db_ok": bool(snap.get("db_ok")),
        "loop_ok": bool(snap.get("loop_ok", True)),
        "host_online": True,
        "bridge": snap.get("bridge") or "degraded",
        "version": version,
        "commit": commit,
    })


@router.post("/settings/machine-name")
async def post_machine_name(request: Request, name: str = Form("")):
    """BL-117: set phone-visible machine nickname (server-side settings.json)."""
    try:
        await apply_machine_nickname(request, name)
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    display = request.app.state.config.display_name
    return JSONResponse({"ok": True, "machine_name": display})


@router.get("/", response_class=HTMLResponse)
async def index(
    request: Request, archived: int = 0, agent: str = "", q: str = "",
):
    config = request.app.state.config
    store = request.app.state.store
    runner = request.app.state.runner
    service = request.app.state.service
    agents = [
        {"profile": a, "available": runner.available(a),
         # Surface mode for the settings modal: warm (persistent CLI) vs
         # headless (fresh process per turn). agy has no warm backend.
         "warm": bool(a.warm and WarmSessionManager.supports(a)),
         # New-chat hint uses the profile label, same as the machine card.
         "picker_label": picker_label(a)}
        for a in config.enabled_agents()
    ]
    # All channels — Telegram history is browsable from the web UI too (C16).
    # `?archived=1` flips the list to the archive shelf (BL-047).
    # `?agent=<id>` filters to a single surface (BL-043).
    # `?q=<text>` home search (BL-078): title OR message content, active only.
    # Policy: q applies to the active (non-archived) list only; when
    # show_archived, q is ignored so the shelf stays a plain archive browse.
    show_archived = bool(archived)
    agent_filter = agent if agent else None
    q = (q or "").strip()
    if q and not show_archived:
        conversations = await store.search_conversations(q, limit=CONV_PAGE)
        # Agent chip filter still applies on top of search results.
        if agent_filter:
            conversations = [
                c for c in conversations if c.agent_id == agent_filter
            ]
    else:
        conversations = await store.list_conversations(
            limit=CONV_PAGE, archived=show_archived, agent_id=agent_filter
        )
        # Don't show a stale query chip on the archive shelf.
        if show_archived:
            q = ""
    agent_labels = {a.id: a.label for a in config.agents}
    # BL-106 (AB-D44): a bridge serves the host it runs on; fan-in is the
    # gateway's job. Singular machine dict — no list, no "multi-machine
    # can slot in later" shaping. A surface is "live" when its CLI can
    # actually take a turn right now.
    machine = {
        "name": config.display_name,
        "online": True,  # this box is serving the page
        "surfaces": [
            {
                "id": item["profile"].id,
                "label": item["profile"].label,
                "live": item["available"],
                # Same field the Settings badge reads: the home chip dot and
                # the badge can never disagree about warm vs headless.
                "warm": item["warm"],
            }
            for item in agents
        ],
    }
    # P1-6: generate confirm tokens for actions (single-use, required for /run)
    action_tokens = issue_confirm_tokens(
        config.actions, request.app.state.action_confirm_tokens
    )
    # BL-067: a restart confirm should say how many turns it will interrupt.
    busy_turns = service.busy_count()

    # BL-103/BL-113: closed folder list for New chat picker — agent defaults
    # plus workspace_roots. No free-text paths. Deduped by resolved path.
    folder_options: list[dict] = []
    seen_paths: set[str] = set()
    for item in agents:
        p = item["profile"]
        if not p.cwd:
            continue
        try:
            key = str(Path(p.cwd).expanduser().resolve())
        except OSError:
            key = p.cwd
        if key in seen_paths:
            continue
        seen_paths.add(key)
        folder_options.append({
            "path": p.cwd,
            "name": Path(p.cwd).name or p.cwd,
            "hint": item["picker_label"],
        })
    for root in config.workspace_roots or []:
        if not root:
            continue
        try:
            key = str(Path(root).expanduser().resolve())
        except OSError:
            key = root
        if key in seen_paths:
            continue
        seen_paths.add(key)
        folder_options.append({
            "path": root,
            "name": Path(root).name or root,
            "hint": "workspace root",
        })

    return request.app.state.templates.TemplateResponse(
        request, "index.html",
        {
            "agents": agents,
            "conversations": conversations,
            "agent_labels": agent_labels,
            "warm_ids": {c.id for c in conversations if service.is_warm(c.id)},
            "mode": config.provider_mode,
            "version": __version__,
            "show_archived": show_archived,
            "archived_count": await store.count_conversations(archived=True),
            "machine": machine,
            "hq_enabled": getattr(config, "hq_enabled", False),
            "machine_name": machine["name"],
            "actions": config.actions,
            "action_tokens": action_tokens,  # P1-6: confirm tokens for actions
            "busy_turns": busy_turns,  # BL-067: warn on restart confirms
            "update_available": getattr(request.app.state, "update_available", None),
            "selected_agent": agent_filter,  # BL-043: surface filter
            "search_q": q,  # BL-078: active search query (empty = no filter)
            "folder_options": folder_options,  # BL-103 New chat picker
            "default_new_agent": next(
                (item for item in agents if item["available"]), None
            ),
            # Detached long-run jobs (templates from config + recent handles).
            "job_templates": list(config.jobs),
            "recent_jobs": await store.list_jobs(limit=15),
        },
    )


@router.get("/search/chats", response_class=HTMLResponse)
async def search_chats(request: Request, agent: str = "", q: str = ""):
    """HTMX partial: the home chat-list region, live-filtered as you type
    (BL-078 follow-up). Same template fragment the index page includes, so
    a typed search and a full page load can never drift apart."""
    config = request.app.state.config
    store = request.app.state.store
    service = request.app.state.service
    q, conversations = await matching_chats(
        store, q, limit=CONV_PAGE, agent_id=agent or None
    )
    return request.app.state.templates.TemplateResponse(
        request, "_chat_list.html",
        {
            "conversations": conversations,
            "agent_labels": {a.id: a.label for a in config.agents},
            "warm_ids": {c.id for c in conversations if service.is_warm(c.id)},
            "show_archived": False,
            "selected_agent": agent or None,
            "search_q": q,
        },
    )


@router.post("/new")
async def new_conversation(
    request: Request,
    agent_id: str = Form(...),
    cwd: str = Form(""),
):
    """Start a chat. Optional cwd (BL-103) is allowlist-only — empty means
    the surface's profile.cwd. Unknown agent / bad cwd → home redirect."""
    service = request.app.state.service
    try:
        conv = await service.start_conversation(
            agent_id, Channel.WEB.value, cwd=cwd
        )
    except ValueError:
        return RedirectResponse("/", status_code=303)
    return RedirectResponse(f"/c/{conv.id}", status_code=303)


@router.get("/agents/{agent_id}/sessions", response_class=HTMLResponse)
async def machine_sessions(request: Request, agent_id: str):
    """HTMX partial: sessions in the CLI's own store for this agent (BL-027)."""
    sessions = await external_sessions(request.app, agent_id)
    if sessions is None:
        return HTMLResponse("")
    return request.app.state.templates.TemplateResponse(
        request, "_sessions.html",
        {"agent_id": agent_id, "sessions": sessions},
    )


@router.post("/attach")
async def attach_session(
    request: Request,
    agent_id: str = Form(...),
    session_id: str = Form(...),
    title: str = Form(""),
):
    """Bind (or re-open) a bridge conversation for a machine session."""
    try:
        conv, _created = await resume_external_session(
            request.app, agent_id, session_id, title
        )
    except ValueError:
        return RedirectResponse("/", status_code=303)
    return RedirectResponse(f"/c/{conv.id}", status_code=303)


def _git_branch(cwd: str) -> str:
    """Current git branch of the agent's workspace (BL-044).

    Read straight from `.git/HEAD` — no subprocess (red line: nothing under
    chat control ever spawns a shell), works in hermetic tests.
    """
    if not cwd:
        return ""
    try:
        git = Path(cwd) / ".git"
        if git.is_file():  # worktree/submodule: "gitdir: <path>"
            target = git.read_text(encoding="utf-8").split(":", 1)[1].strip()
            git = Path(target) if Path(target).is_absolute() else Path(cwd) / target
        head = (git / "HEAD").read_text(encoding="utf-8").strip()
    except (OSError, IndexError, UnicodeDecodeError):
        return ""
    if head.startswith("ref:"):
        return head.rsplit("/", 1)[-1]
    return head[:8]  # detached HEAD — short sha


@router.get("/c/{conv_id}", response_class=HTMLResponse)
async def conversation(request: Request, conv_id: str):
    config = request.app.state.config
    store = request.app.state.store
    service = request.app.state.service
    # BL-162: reopen is a load, never a turn replay. Unavailable store is
    # Retry/Back with host still online — not "machine offline".
    reopen = await service.reopen_session(conv_id)
    if not reopen.ok:
        if reopen.reason == "unavailable":
            return request.app.state.templates.TemplateResponse(
                request,
                "unavailable.html",
                {
                    "retry_url": f"/c/{conv_id}",
                    "error": (
                        "Bridge is temporarily unavailable. "
                        "The host is still online."
                    ),
                },
                status_code=503,
            )
        return RedirectResponse("/", status_code=303)
    conv = reopen.conversation
    if conv is None:
        return RedirectResponse("/", status_code=303)
    messages = await store.list_messages(conv_id, limit=PAGE_SIZE)
    total = await store.count_messages(conv_id)
    profile = config.agent(conv.agent_id)
    cwd = profile.cwd if profile else ""
    # Model id — absolute knowledge only (AB-D48). Prefer last agent turn's
    # CLI-reported model_id in usage_json; else Grok session sidecar; never
    # config profile.model (that is "asked for", not "ran").
    model_id = await resolve_model_id(conv, profile, messages)
    if service.turn_running(conv_id):
        service.runtime.emit(conv_id, "reconnect", "client reconnected")
    return request.app.state.templates.TemplateResponse(
        request, "chat.html",
        {
            "conv": conv,
            "messages": messages,
            "has_earlier": total > len(messages),
            "agent_label": profile.label if profile else conv.agent_id,
            "mode": config.provider_mode,
            "warm": bool(profile and profile.warm),
            "warm_hot": service.is_warm(conv_id),
            # A turn may already be running (page reload mid-turn, BL-025).
            "running": service.turn_running(conv_id),
            # BL-065 / BL-138: elapsed + quiet-for (idle-progress honesty).
            "turn_elapsed": service.turn_elapsed(conv_id),
            "turn_quiet": service.turn_quiet_for(conv_id),
            "turn": service.turn_view(conv_id),
            "last_id": messages[-1].id if messages else 0,
            # Session properties (BL-044): where this agent actually works.
            # BL-103: per-conversation override wins over profile.cwd.
            "profile_cwd": (conv.cwd or cwd),
            "project_name": Path(conv.cwd or cwd).name if (conv.cwd or cwd) else "",
            "git_branch": _git_branch(conv.cwd or cwd),
            # Known model id only (empty → template shows n/a).
            "grok_model_id": model_id,
            "config_model": "",  # never surface config as "what ran"
            # BL-109: machine indicator busy when any turn is in flight.
            "busy_turns": service.busy_count(),
            # C2: per-session capability manifest drives interactive controls.
            "capabilities": service.capabilities_for(conv_id, profile),
            "edit_text": (
                next((m.content for m in reversed(messages) if m.role == "user"), "")
                if (
                    not service.turn_running(conv_id)
                    and messages
                    and messages[-1].role == "system"
                    and messages[-1].content == "Turn stopped."
                )
                else ""
            ),
        },
    )


@router.get("/c/{conv_id}/messages/{msg_id}/events", response_class=HTMLResponse)
async def message_events(request: Request, conv_id: str, msg_id: int):
    """Lazy completed-bubble Events: the journal for this message's run only."""
    events = await message_run_events(request.app.state.store, conv_id, msg_id)
    if events is None:
        return HTMLResponse(
            '<p class="turn-ev-empty">No events for this message.</p>',
            status_code=404,
        )
    return request.app.state.templates.TemplateResponse(
        request, "_events_body.html",
        {
            "events": events,
            "tail": None,
        },
    )


@router.get("/c/{conv_id}/earlier", response_class=HTMLResponse)
async def earlier_messages(request: Request, conv_id: str, before_id: int):
    """HTMX partial: the previous page of messages, prepended to the chat."""
    store = request.app.state.store
    messages = await store.list_messages(
        conv_id, limit=PAGE_SIZE, before_id=before_id
    )
    has_earlier = bool(messages) and (
        len(await store.list_messages(conv_id, limit=1,
                                      before_id=messages[0].id)) > 0
    )
    return request.app.state.templates.TemplateResponse(
        request, "_earlier.html",
        {"conv_id": conv_id, "messages": messages, "has_earlier": has_earlier},
    )


@router.post("/c/{conv_id}/rename")
async def rename_conversation(
    request: Request, conv_id: str, title: str = Form("")
):
    """Set a user-chosen chat title (BL-007/BL-047)."""
    store = request.app.state.store
    title = title.strip()[:80]
    renamed = bool(title) and await store.get_conversation(conv_id) is not None
    if renamed:
        await store.set_title(conv_id, title)
    # In-place rename (fetch from the modal): the dialog stays open and the
    # client paints the new title itself — a full redirect would close the
    # modal and read as "the rename ate my menu".
    if request.headers.get("x-requested-with") == "fetch":
        if renamed:
            return JSONResponse({"ok": True, "title": title})
        return JSONResponse({"ok": False}, status_code=400)
    referer = request.headers.get("referer", "")
    # Rename lives in both the home-row menu and the chat menu — go back
    # to wherever the form was submitted from.
    dest = f"/c/{conv_id}" if f"/c/{conv_id}" in referer else "/"
    return RedirectResponse(dest, status_code=303)


@router.post("/c/{conv_id}/archive")
async def archive_conversation(request: Request, conv_id: str):
    """Hide a chat from the home list without losing history (BL-047)."""
    await request.app.state.store.set_archived(conv_id, True)
    return RedirectResponse("/", status_code=303)


@router.post("/c/{conv_id}/unarchive")
async def unarchive_conversation(request: Request, conv_id: str):
    await request.app.state.store.set_archived(conv_id, False)
    return RedirectResponse("/?archived=1", status_code=303)


@router.post("/c/{conv_id}/pin")
async def pin_conversation(request: Request, conv_id: str):
    """BL-083: pin a chat to the top of the home list."""
    store = request.app.state.store
    if await store.get_conversation(conv_id) is None:
        return RedirectResponse("/", status_code=303)
    await store.set_pinned(conv_id, True)
    return RedirectResponse("/", status_code=303)


@router.post("/c/{conv_id}/unpin")
async def unpin_conversation(request: Request, conv_id: str):
    """BL-083: release a pinned chat back to recency order."""
    store = request.app.state.store
    if await store.get_conversation(conv_id) is None:
        return RedirectResponse("/", status_code=303)
    await store.set_pinned(conv_id, False)
    return RedirectResponse("/", status_code=303)


@router.get("/c/{conv_id}/export")
async def export_conversation(request: Request, conv_id: str):
    """Export full conversation history as a Markdown file download (BL-079)."""
    doc = await export_document(request.app, conv_id)
    if doc is None:
        return RedirectResponse("/", status_code=303)
    md_content = export_markdown(doc)
    return Response(
        content=md_content,
        media_type="text/markdown; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="agent-bridge-{conv_id}.md"'
        },
    )


@router.post("/c/{conv_id}/delete")
async def delete_conversation(request: Request, conv_id: str):
    """Delete a conversation and its history (C15)."""
    service = request.app.state.service
    # Cancel + warm close + row delete run under the conversation lock in the
    # service (AB-6/AB-21), so a finishing turn can't write orphan rows and a
    # deleted chat never leaves a hot CLI pinned until the idle reaper.
    await service.delete_conversation(conv_id)
    return RedirectResponse("/", status_code=303)


@router.post("/c/{conv_id}/stop")
async def stop_turn(
    request: Request, conv_id: str,
    generation: int | None = None, run_id: str | None = None,
):
    """Cancel the in-flight turn (kills the CLI process for this chat).

    C3 contract: ``run_id``/``generation`` fence stale Stop from an older
    tab/run. A missing fence stops the current run; a known-stale fence is
    refused without touching the newer run, and the refusal is explicit so
    the UI can re-arm and say why.
    """
    service = request.app.state.service
    outcome = await service.stop_turn(
        conv_id, run_id=run_id, generation=generation
    )
    body = outcome.as_dict()
    body["current_generation"] = service.current_generation(conv_id)
    return JSONResponse(body)


@router.get("/c/{conv_id}/turn")
async def turn_state(request: Request, conv_id: str):
    """JSON turn state for this conversation (BL-025)."""
    body = await hosted_turn_state(
        request.app.state.store, request.app.state.service, conv_id
    )
    return JSONResponse(body)


@router.get("/c/{conv_id}/runtime")
async def runtime_replay(request: Request, conv_id: str, after_seq: int = 0,
                         generation: int | None = None):
    """Bounded milestone replay for reconnect (generation-fenced).

    Live run replays from the RAM ring; when no live run exists (e.g. after
    a Bridge restart) the durable SQLite journal reconstructs the last run's
    terminal truth (Track B B6).
    """
    payload = await hosted_runtime_replay(
        request.app.state.service, conv_id,
        after_seq=after_seq, generation=generation,
    )
    return JSONResponse(payload)


@router.get("/c/{conv_id}/stream")
async def stream_turn(request: Request, conv_id: str):
    """SSE endpoint — streams partial reply chunks during a warm turn (BL-032).

    Events:
      event: chunk  data: <JSON text fragment>
      event: done   data:

    The client opens this when a turn starts. Chunks render into a live
    typing bubble; on `done` the bubble is removed and the poll delivers
    the final server-rendered message. If the connection drops the poll
    remains the fallback — nothing is lost.

    Headless turns produce no chunks; the stream emits only `done`.
    Heartbeat comments keep proxies from closing a quiet turn. The bytes
    come from ``iter_turn_sse``, which ``/api/v1`` uses too.
    """
    service = request.app.state.service
    return StreamingResponse(
        iter_turn_sse(service, conv_id),
        media_type="text/event-stream",
        headers=SSE_HEADERS,
    )


def _safe_filename(name: str) -> str:
    """Basename only, hostile characters flattened, length-capped."""
    return safe_filename(name)


def _attach_error(is_htmx: bool, conv_id: str, msg: str):
    """Inline system bubble (not persisted — pure validation feedback)."""
    if is_htmx:
        return HTMLResponse(
            f'<div class="bubble bubble-system">'
            f'<div class="bubble-content">{html.escape(msg)}</div></div>'
        )
    return RedirectResponse(f"/c/{conv_id}", status_code=303)


@router.post("/c/{conv_id}/send", response_class=HTMLResponse)
async def send_message(
    request: Request, conv_id: str, text: str = Form(""), btw: str = Form(""),
    files: list[UploadFile] = File(default=[]),
):
    """Start one turn in the background and return immediately (BL-025).

    The reply is delivered by the `GET /c/{id}/new` poll — the HTTP request
    never spans the CLI turn, so a phone losing WiFi/sleeping mid-turn still
    finds the reply on the next poll or reload.

    `btw=1` queues a message while a turn is running (BL-034): the
    per-conversation lock in the service serializes it to run right after
    the current turn, so nothing is interrupted.
    """
    service = request.app.state.service
    is_htmx = request.headers.get("HX-Request") == "true"

    # CLD audit §2.7: reject oversized bodies before the ASGI parser spools
    # them to memory/disk. Content-Length is optional (chunked TE omits it)
    # but when present it's the cheapest guard.
    content_length = request.headers.get("content-length")
    if content_length is not None:
        try:
            if int(content_length) > MAX_REQUEST_BYTES:
                return _attach_error(
                    is_htmx, conv_id,
                    f"error: request body over {MAX_REQUEST_BYTES // (1024 * 1024)} MB",
                )
        except ValueError:
            pass

    text = text.strip()
    files = [f for f in files if f and f.filename]
    if not text and not files:
        return HTMLResponse("") if is_htmx else RedirectResponse(
            f"/c/{conv_id}", status_code=303
        )

    # Attachment validation happens before anything touches the disk.
    rejected = attachment_rejection(files)
    if rejected:
        return _attach_error(is_htmx, conv_id, rejected)

    was_running = service.turn_running(conv_id)
    # C2: server-side capability enforcement — BTW is only honored when the
    # actual session can service a queued follow-up (hidden UI is not the
    # enforcement point). Shared with /api/v1.
    if was_running and btw:
        blocked = await btw_block_reason(request.app, conv_id)
        if blocked:
            return _attach_error(is_htmx, conv_id, blocked)
    # Double-submit guard: one turn per conversation at a time — unless the
    # user explicitly queued a btw message.
    if was_running and not btw:
        if is_htmx:
            # Dropped: a turn is already running and this wasn't a btw queue.
            # Signal the client (turnBusy) so it can warn AND keep the text —
            # never silently eat the message (the composer only clears on the
            # composerSent trigger below).
            resp = request.app.state.templates.TemplateResponse(
                request, "_poll.html",
                {"conv_id": conv_id, "messages": [], "running": True,
                 "after_id": await _last_id(request, conv_id)},
            )
            resp.headers["HX-Trigger"] = "turnBusy"
            return resp
        return RedirectResponse(f"/c/{conv_id}", status_code=303)

    if files:
        # Conversation must exist before uploads land on disk.
        if await request.app.state.store.get_conversation(conv_id) is None:
            return RedirectResponse("/", status_code=303)
        dest_dir = (
            Path(request.app.state.config.data_dir) / "uploads" / conv_id
        )
        saved, save_err = await save_uploads(dest_dir, files)
        if save_err:
            return _attach_error(is_htmx, conv_id, save_err)
        # Paths only — the CLI agent reads the files itself from its own cwd
        # privileges; the prompt stays one argv element (red line intact).
        text = with_attachment_note(text, saved)

    try:
        user_msg = await service.start_turn(conv_id, text, allow_queue=bool(btw))
    except TurnBusyError:
        # Another caller can win admission after the early UI busy check.
        # Keep the composer draft: never emit composerSent on rejection.
        if is_htmx:
            resp = request.app.state.templates.TemplateResponse(
                request, "_poll.html",
                {"conv_id": conv_id, "messages": [], "running": True,
                 "after_id": await _last_id(request, conv_id)},
            )
            resp.headers["HX-Trigger"] = "turnBusy"
            return resp
        return RedirectResponse(f"/c/{conv_id}", status_code=303)
    if user_msg is None:
        return RedirectResponse("/", status_code=303)

    if not is_htmx:
        return RedirectResponse(f"/c/{conv_id}", status_code=303)

    if was_running:
        # btw queue: a live poller already owns everything after its
        # after_id — rendering the bubble here would duplicate it. The
        # poll picks the queued user message up on its next tick.
        # composerSent tells the client the message was accepted (queued), so
        # it is safe to clear the composer + saved draft.
        resp = HTMLResponse("")
        resp.headers["HX-Trigger"] = "composerSent"
        return resp

    # User bubble + self-polling placeholder; everything after this message id
    # (agent reply, system notes) arrives via the poll (fixes G-3 / AB-7).
    # composerSent: the message was persisted + a turn started — the client
    # clears the composer and the saved draft only on this signal, never on a
    # bare 200 (a dropped double-submit must not wipe the user's text).
    resp = request.app.state.templates.TemplateResponse(
        request, "_poll.html",
        {"conv_id": conv_id, "messages": [user_msg], "running": True,
         "after_id": user_msg.id},
    )
    resp.headers["HX-Trigger"] = "composerSent"
    return resp


@router.get("/c/{conv_id}/new", response_class=HTMLResponse)
async def new_messages(request: Request, conv_id: str, after_id: int = 0):
    """HTMX poll partial: bubbles newer than after_id + poller when running."""
    service = request.app.state.service
    store = request.app.state.store
    # D4: snapshot turn_running BEFORE the SELECT. If the turn finishes and
    # persists its final reply in the gap between the SELECT and the
    # turn_running() check below, the SELECT can miss that reply. Detecting
    # the running->idle transition here lets us re-read once so a response
    # never comes back with neither the reply nor a follow-up poller.
    running_before = service.turn_running(conv_id)
    messages = [
        m for m in await store.list_messages(conv_id, limit=PAGE_SIZE)
        if m.id > after_id
    ]
    running = service.turn_running(conv_id)
    retry_text = ""
    edit_text = ""
    if not running:
        all_msgs = await store.list_messages(conv_id, limit=PAGE_SIZE)
        if running_before:
            # The turn was live when this request started but finished
            # mid-request: the first SELECT may predate its final message.
            messages = [m for m in all_msgs if m.id > after_id]
        last_system = next(
            (m for m in reversed(all_msgs) if m.role == "system"),
            None,
        )
        last_user = next(
            (m for m in reversed(all_msgs) if m.role == "user"),
            None,
        )
        # D5: the "error:" / "Turn stopped." system row only reflects the
        # LATEST turn's outcome when it is newer than the latest user
        # message. A stale system row from an earlier failed turn must not
        # re-offer Retry/Edit for a prompt that has since succeeded.
        system_is_current = (
            last_user and last_system and last_system.id > last_user.id
        )
        if system_is_current and last_system.content.startswith("error:"):
            retry_text = last_user.content
        elif system_is_current and last_system.content == "Turn stopped.":
            edit_text = last_user.content
    return request.app.state.templates.TemplateResponse(
        request, "_poll.html",
        {
            "conv_id": conv_id,
            "messages": messages,
            "running": running,
            # BL-065 / BL-138: elapsed + quiet-for of the in-flight turn.
            "turn_elapsed": service.turn_elapsed(conv_id) if running else None,
            "turn_quiet": service.turn_quiet_for(conv_id) if running else None,
            "turn": service.turn_view(conv_id) if running else None,
            "after_id": messages[-1].id if messages else after_id,
            "retry_text": retry_text,
            "edit_text": edit_text,
        },
    )


async def _last_id(request: Request, conv_id: str) -> int:
    store = request.app.state.store
    messages = await store.list_messages(conv_id, limit=1)
    return messages[-1].id if messages else 0


# ---- Snippets API (BL-055) ----

class SnippetCreate(BaseModel):
    kind: str
    name: str = ""
    text: str


class SnippetUpdate(BaseModel):
    name: str = ""
    text: str
    rev: int | None = None


def _snippet_store(request: Request):
    """Lazy-init the snippet store on app.state."""
    return snippet_store(request)


@router.get("/api/snippets")
async def list_snippets(request: Request):
    store = _snippet_store(request)
    try:
        data = await read_snippets(store)
    except ValueError as exc:
        return snippet_http_error(exc)
    return JSONResponse(data)


@router.post("/api/snippets")
async def create_snippet(request: Request, payload: SnippetCreate):
    store = _snippet_store(request)
    try:
        entry = await add_snippet(store, payload.kind, payload.name, payload.text)
    except ValueError as exc:
        return snippet_http_error(exc)
    return JSONResponse(entry)


@router.put("/api/snippets/{kind}/{snippet_id}")
async def update_snippet(
    request: Request, kind: str, snippet_id: str, payload: SnippetUpdate
):
    """BL-164: in-place edit. Never delete+recreate (id must stay stable).

    ``rev`` is the revision the client last loaded. A mismatch returns 409
    with the current row so the phone can show a truthful conflict instead
    of silently clobbering a concurrent save.
    """
    store = _snippet_store(request)
    try:
        entry = await edit_snippet(
            store, kind, snippet_id, payload.name, payload.text, payload.rev
        )
    except (SnippetConflict, KeyError, ValueError) as exc:
        return snippet_http_error(exc)
    return JSONResponse(entry)


@router.delete("/api/snippets/{kind}/{snippet_id}")
async def delete_snippet(request: Request, kind: str, snippet_id: str):
    store = _snippet_store(request)
    try:
        ok = await remove_snippet(store, kind, snippet_id)
    except ValueError as exc:
        return snippet_http_error(exc)
    if not ok:
        return JSONResponse({"error": "not found"}, status_code=404)
    return JSONResponse({"ok": True})


# -- BL-050: predefined actions (Red Lines v2, AB-D28a) -----------------------


@router.get("/api/actions")
async def list_actions(request: Request):
    """Return the operator-defined actions from config.yaml.

    P1-6: each action gets a single-use confirm_token that must be passed
    to POST /api/actions/{id}/run. This enforces the confirm-tap requirement
    server-side (not just a UI hint).
    """
    actions = request.app.state.config.actions
    issued = issue_confirm_tokens(
        actions, request.app.state.action_confirm_tokens
    )
    busy = request.app.state.service.busy_count()  # BL-067
    return JSONResponse([
        {
            "id": a.id,
            "label": a.label,
            "description": a.description,
            "confirm": a.confirm_text or f"Run {a.label}?",
            "category": a.category,
            "confirm_token": issued[a.id],  # P1-6: required for POST /run
            "busy_turns": busy,
        }
        for a in actions
    ])


@router.post("/api/actions/{action_id}/run")
async def run_action(request: Request, action_id: str):
    """Execute one predefined action. The command comes from config.yaml only
    — no user input is ever interpolated into the argv (AB-D28a).

    P1-6: requires ?confirm_token=<token> matching the one from GET /api/actions.
    Token is single-use — invalidated after successful validation.
    """
    config = request.app.state.config
    action_runner = request.app.state.action_runner

    # P1-6: require + consume the single-use confirm token.
    ok, err, status = consume_confirm_token(
        request.app.state.action_confirm_tokens,
        action_id,
        request.query_params.get("confirm_token", ""),
    )
    if not ok:
        return JSONResponse({"error": err}, status_code=status)

    action = next((a for a in config.actions if a.id == action_id), None)
    if action is None:
        return JSONResponse({"error": "unknown action"}, status_code=404)
    result = await action_runner.run(action)
    return JSONResponse(result.to_dict())


@router.get("/api/actions/audit")
async def action_audit(request: Request, limit: int = 50):
    """Recent action invocations from the audit log."""
    store = request.app.state.store
    rows = await store.list_audit_log(limit=min(limit, 200))
    return JSONResponse(rows)


# -- BL-052: read-only workspace file browser (Red Lines v2, AB-D28b) ---------


@router.get("/files", response_class=HTMLResponse)
async def files_page(request: Request, root: int = 0, path: str = ""):
    """File browser page — read-only, allowlisted roots only."""
    browser = request.app.state.file_browser
    roots = browser.get_roots()
    if not roots:
        return request.app.state.templates.TemplateResponse(
            request, "files.html",
            {"roots": [], "entries": [], "current_path": "", "current_root": 0,
             "parent_path": "", "error": "No workspace roots configured. Set agent cwd in config.yaml."},
        )
    # Clamp root index to valid range
    root_idx = max(0, min(root, len(roots) - 1))
    # Compute parent path for the .. link
    parent_path = str(Path(path).parent).replace("\\", "/") if path else ""
    if parent_path == ".":
        parent_path = ""
    try:
        entries = browser.list_dir(root_idx, path)
    except ValueError as exc:
        return request.app.state.templates.TemplateResponse(
            request, "files.html",
            {"roots": roots, "entries": [], "current_path": path,
             "current_root": root_idx, "parent_path": parent_path, "error": str(exc)},
        )
    return request.app.state.templates.TemplateResponse(
        request, "files.html",
        {"roots": roots, "entries": entries, "current_path": path,
         "current_root": root_idx, "parent_path": parent_path, "error": ""},
    )


def _hq_client(request: Request):
    return getattr(request.app.state, "hermes_hq", None)


@router.get("/hq/kanban", response_class=HTMLResponse)
async def hq_kanban_page(request: Request):
    """Phone-first Hermes kanban list. Phone auth only; Hermes stays loopback."""
    client = _hq_client(request)
    if client is None:
        board = {"ok": False, "available": False, "columns": [],
                 "error": "dashboard unavailable"}
    else:
        board = client.list_board()
    return request.app.state.templates.TemplateResponse(
        request, "kanban.html",
        {"board": board},
    )


@router.get("/hq/kanban/{task_id}", response_class=HTMLResponse)
async def hq_kanban_task_page(request: Request, task_id: str):
    client = _hq_client(request)
    if client is None:
        card = {"ok": False, "available": False, "task": None, "comments": [],
                "error": "dashboard unavailable"}
    else:
        card = client.get_task(task_id)
    return request.app.state.templates.TemplateResponse(
        request, "kanban_task.html",
        {"card": card},
    )


# ---------- HQ phone app (HQ-PHONE-CONTRACT.md) ----------

@router.get("/hq")
async def hq_app(request: Request):
    """Open the phone app on the HQ screen. Same sign-in gate as ``/``."""
    del request
    return RedirectResponse("/app/#hq", status_code=302)


@router.get("/hq/room")
async def hq_room_app(request: Request):
    """Notify path ``/hq/room``. Opens the phone app on the HQ room."""
    del request
    return RedirectResponse("/app/#hq/room", status_code=302)


# ---------- HQ proxy routes (HQ-PHONE-CONTRACT.md) ----------

from agent_bridge.hermes_hq import HermesHqError


def _room_body(data):
    """The home's room list is ``{"messages": [...]}``. A bare array is not a room."""
    if isinstance(data, dict) and isinstance(data.get("messages"), list):
        return data
    return None


def _hq_enabled(request: Request) -> bool:
    config = getattr(request.app.state, "config", None)
    return bool(config and getattr(config, "hq_enabled", False))


@router.get("/hq/api/seats")
async def hq_seats_api(request: Request):
    """Proxy GET /api/v1/hq/seats to YOMBot home."""
    if not _hq_enabled(request):
        return JSONResponse({"error": "HQ disabled"}, status_code=404)
    client = _hq_client(request)
    if client is None:
        return JSONResponse({"error": "YOMBot home unreachable"}, status_code=502)
    try:
        status, data = await asyncio.to_thread(client.get_seats)
        return JSONResponse(data, status_code=status)
    except HermesHqError as exc:
        return JSONResponse({"error": "YOMBot home unreachable", "detail": str(exc)}, status_code=502)


@router.get("/hq/api/room")
async def hq_get_room_api(request: Request, since: str | None = None):
    """Proxy GET /api/v1/hq/room?since= to YOMBot home."""
    if not _hq_enabled(request):
        return JSONResponse({"error": "HQ disabled"}, status_code=404)
    client = _hq_client(request)
    if client is None:
        return JSONResponse({"error": "YOMBot home unreachable"}, status_code=502)
    try:
        status, data = await asyncio.to_thread(client.get_room, since)
    except HermesHqError as exc:
        return JSONResponse({"error": "YOMBot home unreachable", "detail": str(exc)}, status_code=502)
    if status == 200:
        room = _room_body(data)
        if room is None:
            return JSONResponse(
                {"error": "YOMBot home unreachable", "detail": "room response has no messages"},
                status_code=502,
            )
        return JSONResponse(room, status_code=200)
    if not isinstance(data, dict):
        data = {"error": "YOMBot home unreachable"}
    return JSONResponse(data, status_code=status)


@router.post("/hq/api/room")
async def hq_post_room_api(request: Request):
    """Proxy POST /api/v1/hq/room to YOMBot home."""
    if not _hq_enabled(request):
        return JSONResponse({"error": "HQ disabled"}, status_code=404)
    client = _hq_client(request)
    if client is None:
        return JSONResponse({"error": "YOMBot home unreachable"}, status_code=502)
    try:
        body = await request.json()
    except Exception:
        body = {}
    try:
        status, data = await asyncio.to_thread(client.post_room, body)
        return JSONResponse(data, status_code=status)
    except HermesHqError as exc:
        return JSONResponse({"error": "YOMBot home unreachable", "detail": str(exc)}, status_code=502)


@router.get("/hq/api/room/events")
async def hq_room_events_api(request: Request):
    """Proxy GET /api/v1/hq/room/events (SSE) to YOMBot home."""
    if not _hq_enabled(request):
        return JSONResponse({"error": "HQ disabled"}, status_code=404)
    client = _hq_client(request)
    if client is None:
        return JSONResponse({"error": "YOMBot home unreachable"}, status_code=502)
    try:
        gen = await asyncio.to_thread(client.open_room_events)
    except HermesHqError as exc:
        return JSONResponse({"error": "YOMBot home unreachable", "detail": str(exc)}, status_code=502)

    return StreamingResponse(
        gen,
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
