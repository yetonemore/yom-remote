"""Machine-API v1 — versioned JSON seam (BL-048).

The same ChatService that backs the HTMX pages, exposed as a small stable
JSON contract. This is the "Lego stud": the local UI's future rich clients
and the hosted multi-machine gateway (AB-D29) both speak *only* this API and
never gain more power than the phone web UI already has.

Hard red line (AB-D28): no arbitrary execution. Every endpoint here is a thin
wrapper over existing chat operations — prompts remain a single argv element
downstream, there is no command channel, no file transfer, no shell.

Mounted at /api/v1 by create_app(), behind the same token auth middleware.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import uuid
from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response
from starlette.responses import StreamingResponse

from agent_bridge import __version__
from agent_bridge.models import Channel, Conversation, Message
from agent_bridge.surface_roster import profile_surface
from agent_bridge.service import TurnBusyError
from agent_bridge.snippets import SnippetConflict
from agent_bridge.web.action_helpers import consume_confirm_token, issue_confirm_tokens
from agent_bridge.web.chat_shared import (
    SSE_HEADERS,
    attachment_rejection,
    btw_block_reason,
    iter_turn_sse,
    save_uploads,
    with_attachment_note,
)
from agent_bridge.web.idempotency import idempotent
from agent_bridge.web.settings_shared import apply_machine_nickname, settings_view
from agent_bridge.web.surface_shared import (
    add_snippet,
    chat_snippet,
    edit_snippet,
    export_document,
    export_markdown,
    external_sessions,
    lookup_snippets,
    matching_chats,
    message_run_events,
    read_snippets,
    remove_snippet,
    context_fill_from_messages,
    resume_external_session,
    session_json,
    session_runtime_view,
    snippet_http_error,
    snippet_store,
)

router = APIRouter()

# Cap on messages returned by a single poll/list — mirrors routes.PAGE_SIZE.
API_PAGE_SIZE = 200

# Revision 1 was the original BL-048 chat contract. Revision 2 adds the P0
# headless gaps (meta, stream, attachments, before_id, conversation
# management, cwd, btw). Revision 3 adds the P1 gaps (events, runtime view,
# search, session resume, export, snippets). G13 ``settings`` is additive
# on revision 3: a client that ignores an unknown capability keeps working,
# so the revision stays 3.
API_REVISION = 3

# Families the headless client may rely on. Every P0 and P1 endpoint is
# named. ``settings`` (G13) is additive and does not bump the revision.
API_CAPABILITIES = (
    "meta",
    "machine",
    "conversations",
    "conversations.cwd",
    "conversations.rename",
    "conversations.pin",
    "conversations.unpin",
    "conversations.archive",
    "conversations.unarchive",
    "conversations.delete",
    "conversations.runtime",
    "conversations.export",
    "messages",
    "messages.btw",
    "messages.attach",
    "messages.before_id",
    "messages.stream",
    "messages.events",
    "turn",
    "stop",
    "run",
    "search.chats",
    "agents.sessions",
    "snippets",
    "actions",
    "jobs",
    "files",
    "kanban",
    "settings",
    # Additive: normalized CLI telemetry. Does not bump the revision.
    "telemetry",
)

# PATCH /settings may carry the nickname plus the shared idempotency id.
# Any other key is rejected and nothing is written.
_SETTINGS_PATCH_KEYS = frozenset({"machine_name", "client_request_id"})

# CLD audit §2.2: explicit field projection — the API contract is what we
# *choose* to expose, not a mirror of the dataclass. cwd and agent_session_id
# stay off this list (allowlisted folder is accepted on create, not echoed).
# pinned is user-visible state for the management endpoints.
_CONV_KEYS = {"id", "agent_id", "channel", "title", "created_at",
              "updated_at", "archived", "pinned"}
_MSG_KEYS = {"id", "conversation_id", "role", "content", "created_at"}


def _conv_json(conv: Conversation) -> dict:
    return {k: getattr(conv, k) for k in _CONV_KEYS}


def _msg_json(msg: Message) -> dict:
    body = {k: getattr(msg, k) for k in _MSG_KEYS}
    from agent_bridge.telemetry import from_stored_usage

    telem = from_stored_usage(getattr(msg, "usage_json", "") or "")
    if telem:
        body["telemetry"] = telem
    return body


def _limits():
    from agent_bridge.web import routes

    return routes


def _header(request, name: str, default: str | None = None):
    """Header lookup that also accepts the header-less test doubles."""
    headers = getattr(request, "headers", None)
    if headers is None:
        return default
    return headers.get(name, default)


def _body_too_large(request: Request) -> JSONResponse | None:
    raw = _header(request, "content-length")
    if raw is None:
        return None
    try:
        size = int(raw)
    except ValueError:
        return None
    cap = _limits().MAX_REQUEST_BYTES
    if size > cap:
        return JSONResponse(
            {"error": f"request body over {cap // (1024 * 1024)} MB"},
            status_code=413,
        )
    return None


def _api_error(message: str, status: int = 400) -> JSONResponse:
    text = message[7:] if message.startswith("error: ") else message
    return JSONResponse({"error": text}, status_code=status)


def _btw_flag(value) -> bool:
    """Hosted forms treat any non-empty string as BTW. JSON booleans too."""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    return bool(str(value or "").strip())


def _as_text(value) -> str:
    if value is None or hasattr(value, "filename"):
        return ""
    return str(value)


async def _read_json_object(request: Request) -> tuple[dict | None, JSONResponse | None]:
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001 — malformed JSON
        return None, JSONResponse({"error": "invalid JSON body"}, status_code=400)
    if not isinstance(body, dict):
        return None, JSONResponse({"error": "invalid JSON body"}, status_code=400)
    return body, None


async def _optional_json(request: Request) -> tuple[dict, JSONResponse | None]:
    """JSON object when the client sent one. Empty or non-JSON bodies are {}."""
    raw = await request.body()
    if not raw or not raw.strip():
        return {}, None
    ctype = (_header(request, "content-type", "") or "").lower()
    if "application/json" not in ctype and not raw.lstrip().startswith(b"{"):
        return {}, None
    return await _read_json_object(request)


async def _require_conversation(request: Request, conv_id: str):
    conv = await request.app.state.store.get_conversation(conv_id)
    if conv is None:
        return None, JSONResponse({"error": "conversation not found"}, status_code=404)
    return conv, None


def _public_build(request: Request) -> dict:
    identity = getattr(request.app.state, "build_identity", None)
    if identity is not None:
        return identity.as_public_dict()
    return {"product": "Yet One More Remote", "version": __version__, "build": "unknown"}


@router.get("/telemetry")
async def telemetry_index(request: Request):
    """Latest plan limits and last context usage, one row per surface.

    Unknown windows and missing plan limits are null, never 0. ``source`` is
    ``cli`` when the numbers came from the surface's own stream.
    """
    rows = await request.app.state.store.list_surface_telemetry()
    return JSONResponse({"surfaces": rows})


@router.get("/meta")
async def meta(request: Request):
    """API revision, capabilities, and the same limits the hosted UI enforces.

    ``client_request_id`` replay state is an in-memory LRU on this process
    (see ``agent_bridge.web.idempotency``). It does not survive a restart.
    """
    routes = _limits()
    config = request.app.state.config
    public = _public_build(request)
    caps = list(API_CAPABILITIES)
    if getattr(config, "hq_enabled", False):
        caps.append("hq")
    return JSONResponse({
        "api": "v1",
        "api_revision": API_REVISION,
        "bridge_version": public["version"],
        "build": public["build"],
        "capabilities": caps,
        "limits": {
            "attach_count": routes.MAX_ATTACH_COUNT,
            "attach_bytes": routes.MAX_ATTACH_BYTES,
            "attach_exts": sorted(routes.ATTACH_EXTS),
            "request_bytes": routes.MAX_REQUEST_BYTES,
            "page_size": API_PAGE_SIZE,
        },
        "uplink_web": getattr(config, "uplink_web", "off"),
        "hq_enabled": getattr(config, "hq_enabled", False),
    })


@router.get("/machine")
async def machine(request: Request):
    """This host as one machine card — the shape BL-009/the gateway federate.

    Carries the operational fields that used to leak from the open /health
    probe (mode/warm/busy); they now live behind auth here (BL-049 #3).
    """
    config = request.app.state.config
    runner = request.app.state.runner
    service = request.app.state.service
    surfaces = [
        profile_surface(a, live=runner.available(a), room=getattr(config, "room", None))
        for a in config.enabled_agents()
    ]
    identity = getattr(request.app.state, "build_identity", None)
    public = identity.as_public_dict() if identity is not None else {
        "product": "Yet One More Remote",
        "version": __version__,
        "build": "unknown",
    }
    snap = service.availability_snapshot()
    return JSONResponse({
        "name": config.display_name,
        "online": True,
        "host_online": True,
        "bridge": snap.get("bridge") or "ok",
        "product": public["product"],
        "version": public["version"],
        "build": public["build"],
        "mode": config.provider_mode,
        "busy": service.busy_count(),
        "warm_sessions": service.warm.hot_count(),
        "surfaces": surfaces,
        # off | full. YOMG reads this to decide whether the phone can open
        # the bridge web UI through the uplink.
        "uplink_web": getattr(config, "uplink_web", "off"),
    })


def _settings_patch_error(body: dict) -> JSONResponse | None:
    unknown = sorted(key for key in body if key not in _SETTINGS_PATCH_KEYS)
    if unknown:
        if len(unknown) == 1:
            message = f"unknown field: {unknown[0]}"
        else:
            message = "unknown fields: " + ", ".join(unknown)
        return JSONResponse({"error": message}, status_code=400)
    if "machine_name" not in body:
        return JSONResponse({"error": "machine_name is required"}, status_code=400)
    if not isinstance(body.get("machine_name"), str):
        return JSONResponse(
            {"error": "machine_name must be a string"}, status_code=400
        )
    return None


@router.get("/settings")
async def get_settings(request: Request):
    """Stored nickname, resolved display label, and which fields PATCH may set."""
    return JSONResponse(await settings_view(request))


@router.patch("/settings")
async def patch_settings(request: Request):
    """Set or clear the machine nickname. Same effect as the hosted form.

    Optional ``client_request_id`` uses the process-local POST idempotency
    LRU. PATCH is a mutation, so a replay returns the first response and
    does not write again.
    """
    body, err = await _read_json_object(request)
    if err is not None:
        return err
    assert body is not None
    async with idempotent(request, body) as decision:
        if decision.response is not None:
            return decision.response
        rejected = _settings_patch_error(body)
        if rejected is not None:
            return decision.finish(rejected)
        try:
            await apply_machine_nickname(request, body["machine_name"])
        except ValueError as exc:
            return decision.finish(JSONResponse({"error": str(exc)}, status_code=400))
        return decision.finish(JSONResponse(await settings_view(request)))


@router.get("/conversations")
async def list_conversations(request: Request, archived: int = 0):
    store = request.app.state.store
    convs = await store.list_conversations(archived=bool(archived))
    return JSONResponse({"conversations": [_conv_json(c) for c in convs]})


@router.post("/conversations")
async def create_conversation(request: Request):
    service = request.app.state.service
    body, err = await _read_json_object(request)
    if err is not None:
        return err
    assert body is not None
    async with idempotent(request, body) as decision:
        if decision.response is not None:
            return decision.response
        agent_id = str(body.get("agent_id", "")).strip()
        title = str(body.get("title", "")).strip()
        cwd = str(body.get("cwd", "") or "").strip()
        if not agent_id:
            return decision.finish(JSONResponse(
                {"error": "agent_id is required"}, status_code=400
            ))
        try:
            # Same allowlist as hosted POST /new (BL-103).
            conv = await service.start_conversation(
                agent_id, Channel.WEB.value, title, cwd=cwd
            )
        except ValueError as exc:
            return decision.finish(JSONResponse({"error": str(exc)}, status_code=400))
        return decision.finish(JSONResponse(_conv_json(conv), status_code=201))


@router.get("/conversations/{conv_id}")
async def get_conversation(request: Request, conv_id: str):
    store = request.app.state.store
    service = request.app.state.service
    reopen = await service.reopen_session(conv_id)
    if not reopen.ok:
        if reopen.reason == "unavailable":
            return JSONResponse(
                {
                    "error": (
                        "Bridge is temporarily unavailable. "
                        "The host is still online."
                    ),
                    "retry": True,
                    "back": True,
                    "host_online": True,
                    "bridge": "degraded",
                },
                status_code=503,
            )
        return JSONResponse(
            {
                "error": "conversation not found",
                "retry": False,
                "back": True,
                "host_online": True,
            },
            status_code=404,
        )
    conv = reopen.conversation
    if conv is None:
        return JSONResponse(
            {
                "error": "conversation not found",
                "retry": False,
                "back": True,
                "host_online": True,
            },
            status_code=404,
        )
    msgs = await store.list_messages(conv_id, limit=API_PAGE_SIZE)
    profile = request.app.state.config.agent(conv.agent_id)
    return JSONResponse({
        "conversation": _conv_json(conv),
        "messages": [_msg_json(m) for m in msgs],
        "running": service.turn_running(conv_id),
        "capabilities": service.capabilities_for(conv_id, profile),
        "replayed": False,
        "retry": False,
        "back": False,
        "host_online": True,
    })


@router.post("/conversations/{conv_id}/messages")
async def post_message(request: Request, conv_id: str):
    """Start one async turn (BL-025 semantics): persist the user message and
    return immediately; the reply lands via the messages poll below.

    JSON ``{text, btw?}`` or multipart ``text``, ``btw``, ``files`` /
    ``files[]``. Same attachment rules as hosted ``POST /c/{id}/send``.
    """
    too_big = _body_too_large(request)
    if too_big is not None:
        return too_big
    ctype = (_header(request, "content-type", "") or "").lower()
    if "multipart/form-data" in ctype:
        return await _post_message_multipart(request, conv_id)
    return await _post_message_json(request, conv_id)


async def _post_message_json(request: Request, conv_id: str):
    service = request.app.state.service
    body, err = await _read_json_object(request)
    if err is not None:
        return err
    assert body is not None
    async with idempotent(request, body) as decision:
        if decision.response is not None:
            return decision.response
        text = str(body.get("text", "")).strip()
        if not text:
            return decision.finish(JSONResponse(
                {"error": "text is required"}, status_code=400
            ))
        queued = _btw_flag(body.get("btw"))
        blocked = await _busy_or_btw(request, conv_id, queued)
        if blocked is not None:
            return decision.finish(blocked)
        try:
            msg = await service.start_turn(conv_id, text, allow_queue=queued)
        except TurnBusyError as exc:
            return decision.finish(JSONResponse(
                {"error": str(exc), "running": True}, status_code=409
            ))
        if msg is None:
            return decision.finish(JSONResponse(
                {"error": "conversation not found"}, status_code=404
            ))
        return decision.finish(_accepted(service, conv_id, msg))


async def _post_message_multipart(request: Request, conv_id: str):
    service = request.app.state.service
    form = await request.form()
    staged: list[Path] = []
    stage_dir: Path | None = None
    try:
        text = _as_text(form.get("text")).strip()
        btw_raw = _as_text(form.get("btw"))
        crid = _as_text(form.get("client_request_id")).strip()
        files = [
            item for item in list(form.getlist("files")) + list(form.getlist("files[]"))
            if getattr(item, "filename", None)
        ]
        payload: dict = {
            "text": text,
            "btw": btw_raw,
            "files": [{"name": item.filename} for item in files],
        }
        if crid:
            payload["client_request_id"] = crid
        if not text and not files:
            async with idempotent(request, payload) as decision:
                if decision.response is not None:
                    return decision.response
                return decision.finish(JSONResponse(
                    {"error": "text is required"}, status_code=400
                ))
        rejected = attachment_rejection(files)
        if rejected:
            async with idempotent(request, payload) as decision:
                if decision.response is not None:
                    return decision.response
                status = 413 if " is over " in rejected else 400
                return decision.finish(_api_error(rejected, status))
        queued = _btw_flag(btw_raw)
        if files:
            _conv, missing = await _require_conversation(request, conv_id)
            if missing is not None:
                return missing
            stage_dir = (
                Path(request.app.state.config.data_dir) / "uploads" / ".staging" / uuid.uuid4().hex
            )
            staged, save_err = await save_uploads(stage_dir, files)
            if save_err:
                payload["files"] = [{"name": item.filename, "rejected": save_err} for item in files]
                async with idempotent(request, payload) as decision:
                    if decision.response is not None:
                        return decision.response
                    return decision.finish(_api_error(save_err, 413))
            payload["files"] = await _file_meta(files, staged)
        async with idempotent(request, payload) as decision:
            if decision.response is not None:
                return decision.response
            blocked = await _busy_or_btw(request, conv_id, queued)
            if blocked is not None:
                return decision.finish(blocked)
            prompt = text
            if staged:
                moved = _commit_uploads(request, conv_id, staged)
                staged = []
                prompt = with_attachment_note(text, moved)
            try:
                msg = await service.start_turn(conv_id, prompt, allow_queue=queued)
            except TurnBusyError as exc:
                return decision.finish(JSONResponse(
                    {"error": str(exc), "running": True}, status_code=409
                ))
            if msg is None:
                return decision.finish(JSONResponse(
                    {"error": "conversation not found"}, status_code=404
                ))
            return decision.finish(_accepted(service, conv_id, msg))
    finally:
        for path in staged:
            path.unlink(missing_ok=True)
        if stage_dir is not None:
            shutil.rmtree(stage_dir, ignore_errors=True)
        await form.close()


def _accepted(service, conv_id: str, msg: Message) -> JSONResponse:
    return JSONResponse(
        {"message": _msg_json(msg), "running": service.turn_running(conv_id)},
        status_code=202,
    )


async def _busy_or_btw(request: Request, conv_id: str, queued: bool) -> JSONResponse | None:
    service = request.app.state.service
    if not service.turn_running(conv_id):
        return None
    if queued:
        blocked = await btw_block_reason(request.app, conv_id)
        if blocked:
            return JSONResponse({"error": blocked[7:], "running": True}, status_code=409)
        return None
    return JSONResponse(
        {"error": "conversation already has an active turn", "running": True},
        status_code=409,
    )


async def _file_meta(files, staged: list[Path]) -> list[dict]:
    meta = []
    for item, path in zip(files, staged):
        digest = hashlib.sha256()
        size = 0
        with path.open("rb") as handle:
            while chunk := handle.read(1 << 20):
                size += len(chunk)
                digest.update(chunk)
        meta.append({
            "name": item.filename,
            "sha256": digest.hexdigest(),
            "size": size,
        })
    return meta


def _commit_uploads(request: Request, conv_id: str, staged: list[Path]) -> list[Path]:
    dest_dir = Path(request.app.state.config.data_dir) / "uploads" / conv_id
    dest_dir.mkdir(parents=True, exist_ok=True)
    moved: list[Path] = []
    for path in staged:
        dest = dest_dir / path.name
        path.replace(dest)
        moved.append(dest)
    return moved


@router.get("/conversations/{conv_id}/messages")
async def list_messages(
    request: Request,
    conv_id: str,
    after_id: int = 0,
    before_id: int | None = None,
    limit: int | None = None,
):
    """Poll (``after_id``) or an older page (``before_id`` + ``limit``).

    Both are ascending and include ``has_more``. A poll is a complete delta
    (oldest rows after ``after_id`` first), so a client that fell behind
    pages forward instead of missing rows; the other keys are unchanged.
    """
    store = request.app.state.store
    service = request.app.state.service
    conv = await store.get_conversation(conv_id)
    if conv is None:
        return JSONResponse({"error": "conversation not found"}, status_code=404)
    if before_id is not None and after_id:
        return JSONResponse(
            {"error": "before_id and after_id are mutually exclusive"},
            status_code=400,
        )
    page = API_PAGE_SIZE if limit is None else limit
    if page < 1 or page > API_PAGE_SIZE:
        return JSONResponse(
            {"error": f"limit must be from 1 to {API_PAGE_SIZE}"},
            status_code=400,
        )
    if before_id is not None:
        msgs = await store.list_messages(conv_id, limit=page, before_id=before_id)
        has_more = False
        if msgs:
            older = await store.list_messages(conv_id, limit=1, before_id=msgs[0].id)
            has_more = bool(older)
        newest = await store.list_messages(conv_id, limit=1)
        return JSONResponse({
            "messages": [_msg_json(m) for m in msgs],
            "has_more": has_more,
            "running": service.turn_running(conv_id),
            "last_message_id": newest[-1].id if newest else 0,
        })
    # Complete delta, oldest first (shared-UI review #3): more than a page
    # of new rows comes back in pages with has_more instead of skipping the
    # middle. Same keys as before plus has_more.
    fresh = await store.list_messages_after(conv_id, after_id, limit=page + 1)
    has_more = len(fresh) > page
    fresh = fresh[:page]
    newest = await store.list_messages(conv_id, limit=1)
    return JSONResponse({
        "messages": [_msg_json(m) for m in fresh],
        "running": service.turn_running(conv_id),
        "last_message_id": newest[-1].id if newest else 0,
        "has_more": has_more,
    })


@router.get("/conversations/{conv_id}/stream")
async def stream_conversation(request: Request, conv_id: str):
    """SSE: the same chunk / done / heartbeat events as hosted ``/c/{id}/stream``.

    A client that cannot stream keeps polling ``GET .../messages``.
    """
    _conv, missing = await _require_conversation(request, conv_id)
    if missing is not None:
        return missing
    service = request.app.state.service
    return StreamingResponse(
        iter_turn_sse(service, conv_id),
        media_type="text/event-stream",
        headers=SSE_HEADERS,
    )


@router.post("/conversations/{conv_id}/rename")
async def rename_conversation_api(request: Request, conv_id: str):
    body, err = await _read_json_object(request)
    if err is not None:
        return err
    assert body is not None
    async with idempotent(request, body) as decision:
        if decision.response is not None:
            return decision.response
        _conv, missing = await _require_conversation(request, conv_id)
        if missing is not None:
            return decision.finish(missing)
        title = str(body.get("title", "")).strip()[:80]
        if not title:
            return decision.finish(JSONResponse(
                {"error": "title is required"}, status_code=400
            ))
        await request.app.state.store.set_title(conv_id, title)
        conv = await request.app.state.store.get_conversation(conv_id)
        return decision.finish(JSONResponse(_conv_json(conv)))


@router.post("/conversations/{conv_id}/pin")
async def pin_conversation_api(request: Request, conv_id: str):
    return await _set_flag(request, conv_id, pinned=True)


@router.post("/conversations/{conv_id}/unpin")
async def unpin_conversation_api(request: Request, conv_id: str):
    return await _set_flag(request, conv_id, pinned=False)


@router.post("/conversations/{conv_id}/archive")
async def archive_conversation_api(request: Request, conv_id: str):
    return await _set_flag(request, conv_id, archived=True)


@router.post("/conversations/{conv_id}/unarchive")
async def unarchive_conversation_api(request: Request, conv_id: str):
    return await _set_flag(request, conv_id, archived=False)


async def _set_flag(request: Request, conv_id: str, *, pinned: bool | None = None,
                    archived: bool | None = None):
    body, err = await _optional_json(request)
    if err is not None:
        return err
    async with idempotent(request, body) as decision:
        if decision.response is not None:
            return decision.response
        _conv, missing = await _require_conversation(request, conv_id)
        if missing is not None:
            return decision.finish(missing)
        store = request.app.state.store
        if pinned is not None:
            await store.set_pinned(conv_id, pinned)
        if archived is not None:
            await store.set_archived(conv_id, archived)
        conv = await store.get_conversation(conv_id)
        return decision.finish(JSONResponse(_conv_json(conv)))


@router.delete("/conversations/{conv_id}")
async def delete_conversation_api(request: Request, conv_id: str):
    _conv, missing = await _require_conversation(request, conv_id)
    if missing is not None:
        return missing
    await request.app.state.service.delete_conversation(conv_id)
    return Response(status_code=204)


@router.get("/conversations/{conv_id}/turn")
async def turn_state(request: Request, conv_id: str):
    store = request.app.state.store
    service = request.app.state.service
    conv = await store.get_conversation(conv_id)
    if conv is None:
        return JSONResponse({"error": "conversation not found"}, status_code=404)
    msgs = await store.list_messages(conv_id, limit=1)
    running = service.turn_running(conv_id)
    # C8: generation truth survives restart — live counter or durable max.
    generation = service.current_generation(conv_id)
    if generation == 0:
        generation = await store.max_runtime_generation(conv_id)
    body = {
        "state": "running" if running else "idle",
        "last_message_id": msgs[-1].id if msgs else 0,
        "generation": generation,
        "turn": service.turn_view(conv_id) if running else None,
    }
    if not running:
        durable = await service.durable_run_view(conv_id)
        if durable is not None:
            body["last_run"] = durable["run"]
        profile = request.app.state.config.agent(conv.agent_id)
        body["capabilities"] = service.capabilities_for(conv_id, profile)
    return JSONResponse(body)


@router.post("/conversations/{conv_id}/stop")
async def stop_turn(request: Request, conv_id: str,
                    generation: int | None = None, run_id: str | None = None):
    """C3 contract on the machine API — identical semantics to the phone
    route: missing fence stops current, known-stale fence refused with the
    current run identity, refusal never touches the newer run."""
    payload, err = await _optional_json(request)
    if err is not None:
        return err
    async with idempotent(request, payload) as decision:
        if decision.response is not None:
            return decision.response
        service = request.app.state.service
        outcome = await service.stop_turn(
            conv_id, run_id=run_id, generation=generation
        )
        body = outcome.as_dict()
        body["current_generation"] = service.current_generation(conv_id)
        return decision.finish(JSONResponse(body))


@router.get("/conversations/{conv_id}/run")
async def run_replay(request: Request, conv_id: str, after_seq: int = 0,
                     generation: int | None = None):
    """B6: bounded milestone replay — live ring first, durable journal after
    restart. after_seq paging with explicit truncation."""
    service = request.app.state.service
    payload = service.runtime.replay(
        conv_id, after_seq=after_seq, generation=generation
    )
    if payload.get("run") is None:
        durable = await service.durable_run_view(
            conv_id, after_seq=after_seq, generation=generation
        )
        if durable is not None:
            return JSONResponse(durable)
    payload["running"] = service.turn_running(conv_id)
    return JSONResponse(payload)


# -- BL-050: predefined actions (same surface, no new powers) -----------------


@router.get("/actions")
async def list_actions_api(request: Request):
    """Operator-defined actions from config.yaml (Red Lines v2, AB-D28a).

    P1-6: each action gets a single-use confirm_token that must be passed
    to POST /actions/{id}/run. This enforces the confirm-tap requirement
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


@router.post("/actions/{action_id}/run")
async def run_action_api(request: Request, action_id: str):
    """Execute one predefined action. Command from config only — no user
    input ever reaches the argv (AB-D28a). Audit-logged.

    P1-6: requires ?confirm_token=<token> matching the one from GET /actions.
    Token is single-use — invalidated after successful validation.
    """
    config = request.app.state.config
    action_runner = request.app.state.action_runner

    payload, body_err = await _optional_json(request)
    if body_err is not None:
        return body_err
    async with idempotent(request, payload) as decision:
        if decision.response is not None:
            return decision.response
        # P1-6: require + consume the single-use confirm token.
        ok, err, status = consume_confirm_token(
            request.app.state.action_confirm_tokens,
            action_id,
            request.query_params.get("confirm_token", ""),
        )
        if not ok:
            return decision.finish(JSONResponse({"error": err}, status_code=status))

        action = next((a for a in config.actions if a.id == action_id), None)
        if action is None:
            return decision.finish(JSONResponse({"error": "unknown action"}, status_code=404))
        result = await action_runner.run(action)
        return decision.finish(JSONResponse(result.to_dict()))


@router.get("/actions/audit")
async def action_audit_api(request: Request, limit: int = 50):
    store = request.app.state.store
    rows = await store.list_audit_log(limit=min(limit, 200))
    return JSONResponse(rows)


# -- Detached long-run jobs (fixed templates only) ---------------------------


def _job_json(job) -> dict:
    return {
        "id": job.id,
        "agent_id": job.agent_id,
        "title": job.title,
        "status": job.status,
        "progress": job.progress,
        "heartbeat_at": job.heartbeat_at,
        "created_at": job.created_at,
        "updated_at": job.updated_at,
        "conversation_id": job.conversation_id,
        "error": job.error,
        "template_id": job.template_id,
    }


@router.get("/jobs/templates")
async def list_job_templates_api(request: Request):
    """Operator-defined job templates from config (fixed argv only)."""
    runner = request.app.state.job_runner
    return JSONResponse([
        {
            "id": t.id,
            "label": t.label,
            "description": t.description,
            "timeout": t.timeout,
            "idle_timeout": t.idle_timeout,
        }
        for t in runner.list_templates()
    ])


@router.get("/jobs")
async def list_jobs_api(request: Request, status: str = "", limit: int = 50):
    store = request.app.state.store
    jobs = await store.list_jobs(
        status=status or None, limit=min(limit, 100)
    )
    return JSONResponse([_job_json(j) for j in jobs])


@router.get("/jobs/{job_id}")
async def get_job_api(request: Request, job_id: str):
    store = request.app.state.store
    job = await store.get_job(job_id)
    if job is None:
        return JSONResponse({"error": "job not found"}, status_code=404)
    running = request.app.state.job_runner.is_running(job_id)
    body = _job_json(job)
    body["running"] = running
    return JSONResponse(body)


@router.post("/jobs")
async def start_job_api(request: Request):
    """Start a job from a template id. Body: {template_id, title?, conversation_id?}."""
    body, err = await _read_json_object(request)
    if err is not None:
        return err
    assert body is not None
    async with idempotent(request, body) as decision:
        if decision.response is not None:
            return decision.response
        template_id = str(body.get("template_id", "")).strip()
        if not template_id:
            return decision.finish(JSONResponse(
                {"error": "template_id is required"}, status_code=400
            ))
        title = str(body.get("title", "")).strip()
        conversation_id = str(body.get("conversation_id", "")).strip()
        try:
            job = await request.app.state.job_runner.start(
                template_id,
                conversation_id=conversation_id,
                title=title,
            )
        except ValueError as exc:
            return decision.finish(JSONResponse({"error": str(exc)}, status_code=400))
        return decision.finish(JSONResponse(_job_json(job), status_code=201))


@router.post("/jobs/{job_id}/cancel")
async def cancel_job_api(request: Request, job_id: str):
    payload, err = await _optional_json(request)
    if err is not None:
        return err
    async with idempotent(request, payload) as decision:
        if decision.response is not None:
            return decision.response
        ok = await request.app.state.job_runner.cancel(job_id)
        if not ok:
            return decision.finish(JSONResponse({"error": "job not found"}, status_code=404))
        job = await request.app.state.store.get_job(job_id)
        body = _job_json(job) if job else {"id": job_id, "status": "cancelled"}
        return decision.finish(JSONResponse(body))


# -- BL-052: read-only workspace file browser (Red Lines v2, AB-D28b) ---------


@router.get("/files/roots")
async def file_roots_api(request: Request):
    """List the allowlisted workspace roots (for the UI dropdown)."""
    browser = request.app.state.file_browser
    return JSONResponse(browser.get_roots())


@router.get("/files/{root_idx}/list")
async def file_list_api(request: Request, root_idx: int, path: str = ""):
    """List entries in a directory under the given root."""
    browser = request.app.state.file_browser
    try:
        entries = browser.list_dir(root_idx, path)
    except IndexError:
        return JSONResponse({"error": "root not found"}, status_code=404)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    return JSONResponse([e.to_dict() for e in entries])


@router.get("/files/{root_idx}/read")
async def file_read_api(request: Request, root_idx: int, path: str):
    """Read the contents of a file (size-limited, UTF-8)."""
    browser = request.app.state.file_browser
    try:
        content = browser.read_file(root_idx, path)
    except IndexError:
        return JSONResponse({"error": "root not found"}, status_code=404)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    return JSONResponse({"path": path, "content": content})


def _hq_unavailable() -> JSONResponse:
    return JSONResponse(
        {"ok": False, "available": False, "columns": [], "error": "dashboard unavailable"},
        status_code=200,
    )


@router.get("/hq/kanban")
async def hq_kanban_api(request: Request):
    """Read-only Hermes kanban board (loopback dashboard). Auth is YOMR cookie."""
    client = getattr(request.app.state, "hermes_hq", None)
    if client is None:
        return _hq_unavailable()
    return JSONResponse(client.list_board())


@router.get("/hq/kanban/{task_id}")
async def hq_kanban_task_api(request: Request, task_id: str):
    client = getattr(request.app.state, "hermes_hq", None)
    if client is None:
        return JSONResponse(
            {"ok": False, "available": False, "task": None, "comments": [],
             "error": "dashboard unavailable"},
            status_code=200,
        )
    return JSONResponse(client.get_task(task_id))


# -- P1 headless gaps (G7–G12). Same helpers as the hosted pages. -----------


def _search_limit(request: Request) -> tuple[int | None, JSONResponse | None]:
    cap = _limits().CONV_PAGE
    raw = request.query_params.get("limit")
    if raw is None or str(raw).strip() == "":
        return cap, None
    try:
        value = int(str(raw).strip())
    except ValueError:
        return None, JSONResponse({"error": "invalid limit"}, status_code=400)
    if value < 1:
        return None, JSONResponse({"error": "invalid limit"}, status_code=400)
    return min(value, cap), None


def _download(content: str, media_type: str, filename: str) -> Response:
    return Response(
        content=content,
        media_type=media_type,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/conversations/{conv_id}/messages/{msg_id}/events")
async def message_events_api(request: Request, conv_id: str, msg_id: str):
    """Journal for one message's run. Same rows as the hosted Events panel."""
    _conv, missing = await _require_conversation(request, conv_id)
    if missing is not None:
        return missing
    try:
        parsed = int(msg_id)
    except ValueError:
        return JSONResponse({"error": "invalid message id"}, status_code=400)
    events = await message_run_events(request.app.state.store, conv_id, parsed)
    if events is None:
        return JSONResponse(
            {"error": "no events for this message"}, status_code=404
        )
    return JSONResponse(events)


@router.get("/conversations/{conv_id}/runtime")
async def conversation_runtime_api(
    request: Request, conv_id: str, after_seq: int = 0,
    generation: int | None = None,
):
    """Model, warm state, context fill, and the running turn.

    ``turn`` is the hosted ``/c/{id}/turn`` body. ``runtime`` is the hosted
    ``/c/{id}/runtime`` body (same ``after_seq`` / ``generation`` fence).
    """
    conv, missing = await _require_conversation(request, conv_id)
    if missing is not None:
        return missing
    body = await session_runtime_view(
        request.app, conv, after_seq=after_seq, generation=generation
    )
    return JSONResponse(body)


@router.get("/conversations/{conv_id}/telemetry")
async def conversation_telemetry(request: Request, conv_id: str):
    """Latest normalized telemetry for one chat, plus the context-fill view.

    ``fill_pct`` stays null when the window is unknown. List price, when
    present, is inside ``telemetry`` and is not a chat-header field.
    """
    _conv, missing = await _require_conversation(request, conv_id)
    if missing is not None:
        return missing
    store = request.app.state.store
    messages = await store.list_messages(conv_id, limit=API_PAGE_SIZE)
    telem = None
    for message in reversed(messages):
        from agent_bridge.telemetry import from_stored_usage

        telem = from_stored_usage(message.usage_json)
        if telem:
            break
    return JSONResponse({
        "conversation_id": conv_id,
        "telemetry": telem,
        "context_fill": context_fill_from_messages(messages),
    })


@router.get("/search/chats")
async def search_chats_api(request: Request, q: str = ""):
    """Same chat match as hosted ``/search/chats``. ``limit`` caps the page."""
    limit, err = _search_limit(request)
    if err is not None:
        return err
    assert limit is not None
    store = request.app.state.store
    q, conversations = await matching_chats(store, q, limit=limit, agent_id=None)
    results = []
    for conv in conversations:
        results.append({
            "id": conv.id,
            "title": conv.title,
            "agent_id": conv.agent_id,
            "channel": conv.channel,
            "pinned": conv.pinned,
            "updated_at": conv.updated_at,
            "snippet": await chat_snippet(store, conv, q),
        })
    return JSONResponse({"q": q, "results": results})


@router.get("/agents/{agent_id}/sessions")
async def agent_sessions_api(request: Request, agent_id: str):
    """CLI sessions this surface can resume. Same list as the hosted partial."""
    sessions = await external_sessions(request.app, agent_id)
    if sessions is None:
        return JSONResponse({"error": "unknown agent"}, status_code=404)
    return JSONResponse({"sessions": [session_json(item) for item in sessions]})


@router.post("/agents/{agent_id}/sessions/{session_id}/resume")
async def resume_session_api(request: Request, agent_id: str, session_id: str):
    """Attach or reopen the bridge chat for a CLI session (hosted ``/attach``)."""
    body, err = await _optional_json(request)
    if err is not None:
        return err
    async with idempotent(request, body) as decision:
        if decision.response is not None:
            return decision.response
        title = str(body.get("title", "") or "")
        try:
            conv, created = await resume_external_session(
                request.app, agent_id, session_id, title
            )
        except ValueError as exc:
            return decision.finish(JSONResponse({"error": str(exc)}, status_code=400))
        return decision.finish(JSONResponse(
            _conv_json(conv), status_code=201 if created else 200
        ))


@router.get("/conversations/{conv_id}/export")
async def export_conversation_api(request: Request, conv_id: str, format: str = "md"):
    """Markdown or JSON of the hosted export. Same fields in both formats."""
    kind = (format or "md").strip().lower()
    if kind not in ("md", "json"):
        return JSONResponse(
            {"error": "format must be md or json"}, status_code=400
        )
    doc = await export_document(request.app, conv_id)
    if doc is None:
        return JSONResponse({"error": "conversation not found"}, status_code=404)
    if kind == "json":
        payload = json.dumps(doc, ensure_ascii=False, indent=2) + "\n"
        return _download(
            payload, "application/json; charset=utf-8",
            f"agent-bridge-{conv_id}.json",
        )
    return _download(
        export_markdown(doc), "text/markdown; charset=utf-8",
        f"agent-bridge-{conv_id}.md",
    )


def _snippet_rev(body: dict) -> tuple[int | None, JSONResponse | None]:
    if "rev" not in body or body.get("rev") is None:
        return None, None
    rev = body.get("rev")
    if isinstance(rev, bool) or not isinstance(rev, int):
        return None, JSONResponse({"error": "invalid rev"}, status_code=400)
    return rev, None


async def _one_snippet(store, snippet_id: str, kind: str | None):
    try:
        hits = await lookup_snippets(store, snippet_id)
    except ValueError as exc:
        return None, snippet_http_error(exc)
    if kind:
        hits = [hit for hit in hits if hit[0] == kind]
    if not hits:
        return None, JSONResponse({"error": "not found"}, status_code=404)
    if len(hits) > 1:
        return None, JSONResponse(
            {"error": "snippet id is not unique"}, status_code=409
        )
    return hits[0], None


@router.get("/snippets")
async def list_snippets_api(request: Request):
    """Same document as ``GET /api/snippets``."""
    store = snippet_store(request)
    try:
        data = await read_snippets(store)
    except ValueError as exc:
        return snippet_http_error(exc)
    return JSONResponse(data)


@router.post("/snippets")
async def create_snippet_api(request: Request):
    body, err = await _read_json_object(request)
    if err is not None:
        return err
    assert body is not None
    async with idempotent(request, body) as decision:
        if decision.response is not None:
            return decision.response
        kind = str(body.get("kind", "") or "").strip()
        name = str(body.get("name", "") or "")
        text = str(body.get("text", "") or "")
        store = snippet_store(request)
        try:
            entry = await add_snippet(store, kind, name, text)
        except ValueError as exc:
            return decision.finish(snippet_http_error(exc))
        shown = dict(entry)
        shown["kind"] = kind
        return decision.finish(JSONResponse(shown, status_code=201))


@router.get("/snippets/{snippet_id}")
async def get_snippet_api(request: Request, snippet_id: str):
    found, err = await _one_snippet(
        snippet_store(request), snippet_id, request.query_params.get("kind")
    )
    if err is not None:
        return err
    assert found is not None
    kind, entry = found
    entry["kind"] = kind
    return JSONResponse(entry)


@router.patch("/snippets/{snippet_id}")
async def patch_snippet_api(request: Request, snippet_id: str):
    body, err = await _read_json_object(request)
    if err is not None:
        return err
    assert body is not None
    rev, rev_err = _snippet_rev(body)
    if rev_err is not None:
        return rev_err
    raw_kind = body.get("kind")
    kind = str(raw_kind).strip() if raw_kind is not None and str(raw_kind).strip() else None
    found, missing = await _one_snippet(snippet_store(request), snippet_id, kind)
    if missing is not None:
        return missing
    assert found is not None
    resolved, current = found
    if "name" in body:
        name = str(body.get("name") or "")
    else:
        name = str(current.get("name") or "")
    if "text" not in body:
        return JSONResponse({"error": "text is required"}, status_code=400)
    text = str(body.get("text") or "")
    try:
        entry = await edit_snippet(
            snippet_store(request), resolved, snippet_id, name, text, rev
        )
    except (SnippetConflict, KeyError, ValueError) as exc:
        return snippet_http_error(exc)
    shown = dict(entry)
    shown["kind"] = resolved
    return JSONResponse(shown)


@router.delete("/snippets/{snippet_id}")
async def delete_snippet_api(request: Request, snippet_id: str):
    raw_kind = request.query_params.get("kind")
    kind = str(raw_kind).strip() if raw_kind is not None and str(raw_kind).strip() else None
    found, missing = await _one_snippet(snippet_store(request), snippet_id, kind)
    if missing is not None:
        return missing
    assert found is not None
    resolved, _current = found
    try:
        ok = await remove_snippet(snippet_store(request), resolved, snippet_id)
    except ValueError as exc:
        return snippet_http_error(exc)
    if not ok:
        return JSONResponse({"error": "not found"}, status_code=404)
    return JSONResponse({"ok": True})
