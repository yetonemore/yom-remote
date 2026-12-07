"""Gateway uplink module (BL-053, AB-D29).

One outbound WebSocket connection to the central gateway. The bridge speaks
machine-api v1 only — the same JSON contract the local UI uses. The uplink
is optional: when disabled (gateway_url empty), the bridge works standalone.

Security:
- Per-machine key (BRIDGE_MACHINE_KEY) authenticates the bridge to the gateway
- Bounded chat RPC stays the allowlisted ops below. With BRIDGE_UPLINK_WEB=full
  the same socket also carries the streamed web channel (uplink_web.py), which
  runs the bridge's own ASGI app. Off by default.
- Reconnect with exponential backoff on disconnect
- Heartbeat every 30s to detect stale connections

This module is liftable — the OSS core works fine without it.
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict
import json
import logging
import time
from typing import Optional

import websockets
from websockets.exceptions import ConnectionClosed

from agent_bridge import __version__
from agent_bridge.admissions import (
    AdmissionBusy,
    ReceiptConflict,
    gateway_request_key,
    rpc_fingerprint,
)
from agent_bridge.config import BridgeConfig
from agent_bridge.service import (
    ChatService,
    TurnBusyError,
    pop_gateway_request,
    push_gateway_request,
)
from agent_bridge.room import ROOM_PROTOCOL_VERSION, RoomTurnRefused, refuse_if_room
from agent_bridge.surface_roster import profile_surface
from agent_bridge.notify_uplink import frame_for, project_event
from agent_bridge.uplink_web import WebMux, frame_too_large

log = logging.getLogger("agent_bridge.uplink")

# Reconnection parameters
INITIAL_BACKOFF_S = 1.0
MAX_BACKOFF_S = 60.0
HEARTBEAT_S = 30.0
ALLOWED_RPC_OPS = frozenset({
    "conversation.create", "conversation.get", "conversation.list",
    "conversation.drop_empty", "message.post",
    "message.list", "run.replay", "turn.get", "turn.stop",
})
MUTATING_RPC_OPS = {
    "conversation.create", "conversation.drop_empty", "message.post", "turn.stop",
}
RPC_CACHE_SIZE = 256
MAX_RPC_BYTES = 65536


class GatewayUplink:
    """WebSocket client that connects to the central gateway.

    The uplink authenticates with a per-machine key and speaks machine-api v1.
    It reconnects automatically on disconnect with exponential backoff.
    """

    def __init__(self, config: BridgeConfig, service: ChatService, app=None, ssl_context=None):
        self.config = config
        self.service = service
        self.app = app
        self.gateway_url = config.gateway_url
        self.machine_key = config.machine_key
        # Tests against a local self-signed YOMG set this. Production verifies.
        # P1-3: enforce wss:// to prevent cleartext key transmission
        if self.gateway_url and not self.gateway_url.startswith("wss://"):
            raise ValueError(
                f"gateway_url must use wss:// (got {self.gateway_url!r}). "
                "Cleartext ws:// would transmit BRIDGE_MACHINE_KEY in plaintext."
            )
        self._ws: Optional[websockets.WebSocketClientProtocol] = None
        self._task: Optional[asyncio.Task] = None
        self._shutdown = False
        self._backoff = INITIAL_BACKOFF_S
        # P1-1: track connection state manually (websockets 14+ removed .open)
        self._connected = False
        # Replay protection is bounded to this process, including reconnects.
        # Gateway dispatch IDs remain the durable idempotency boundary.
        self._rpc_cache = OrderedDict()
        self._rpc_lock = asyncio.Lock()
        self._send_lock = asyncio.Lock()
        self._ssl = ssl_context
        self.web = WebMux(self)
        # One log line per unknown gateway type, and one send per event id.
        self._unknown_types_logged: set[str] = set()
        self._notify_sent: set[str] = set()
        self._notify_sent_order: list[str] = []
        attach = getattr(service, "attach_uplink", None)
        if callable(attach):
            attach(self)

    async def start(self) -> None:
        """Start the uplink background task."""
        if not self.gateway_url:
            log.info("uplink: gateway_url not configured, uplink disabled")
            return
        if not self.machine_key:
            log.warning("uplink: machine_key not set, uplink disabled")
            return
        self._shutdown = False
        self._task = asyncio.create_task(self._run_loop())
        log.info("uplink: started, connecting to %s", self.gateway_url)

    async def stop(self) -> None:
        """Stop the uplink and close the connection."""
        self._shutdown = True
        self.web.close_all()
        if self._ws:
            await self._ws.close()
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        log.info("uplink: stopped")

    async def _run_loop(self) -> None:
        """Main loop: connect, send messages, reconnect on failure."""
        while not self._shutdown:
            try:
                await self._connect_and_serve()
            except asyncio.CancelledError:
                break
            except Exception as exc:
                # Gateway restart (close 1012) is expected. A traceback per
                # drop drowned the serve log. Unexpected errors still trace.
                if isinstance(exc, ConnectionClosed):
                    log.warning("uplink: connection closed (%s)", exc)
                else:
                    log.exception("uplink: connection failed")
                if not self._shutdown:
                    log.info("uplink: reconnecting in %.1fs", self._backoff)
                    await asyncio.sleep(self._backoff)
                    self._backoff = min(self._backoff * 2, MAX_BACKOFF_S)

    async def _connect_and_serve(self) -> None:
        """Connect to the gateway, authenticate, and handle messages."""
        connect_kwargs = {"additional_headers": {"X-Machine-Key": self.machine_key}}
        if self._ssl is not None:
            connect_kwargs["ssl"] = self._ssl
        async with websockets.connect(self.gateway_url, **connect_kwargs) as ws:
            self._ws = ws
            self._connected = True  # P1-1: track state
            self._backoff = INITIAL_BACKOFF_S  # reset on successful connect
            log.info("uplink: connected to gateway")

            # Send hello message with machine info
            await self._send_hello(ws)

            # Start heartbeat task
            heartbeat_task = asyncio.create_task(self._heartbeat_loop(ws))

            try:
                # Listen for messages from the gateway (future: inbound commands)
                async for message in ws:
                    await self._handle_message(message)
            finally:
                heartbeat_task.cancel()
                try:
                    await heartbeat_task
                except asyncio.CancelledError:
                    pass
                self._ws = None
                self._connected = False  # P1-1: track state

    def _hello_surfaces(self) -> list:
        """Build hello rows off the serving loop.

        ``runner.available`` calls ``shutil.which`` and the roster walk
        calls ``Path.is_file``. Either can block in the kernel on a dead
        PATH entry. Heartbeats do not call this.
        """
        from agent_bridge.runner import AgentRunner

        runner: AgentRunner = self.service.runner
        room = getattr(self.config, "room", None)
        return [
            profile_surface(a, live=runner.available(a), room=room)
            for a in self.config.enabled_agents()
        ]

    async def _send_hello(self, ws) -> None:
        """Send initial handshake with machine info."""
        surfaces = await asyncio.to_thread(self._hello_surfaces)
        hello = {
            "type": "hello",
            "rpc": {"version": 1, "operations": sorted(ALLOWED_RPC_OPS), "fenced_stop": True},
            "machine": {
                "name": self.config.display_name,
                "version": __version__,
                "mode": self.config.provider_mode,
                "surfaces": surfaces,
                "uplink_web": getattr(self.config, "uplink_web", "off"),
                # Absent on older bridges. A gateway refuses room:true until
                # it sees this. The field is optional for a gateway that
                # does not know it.
                "room": {"version": ROOM_PROTOCOL_VERSION},
            },
        }
        await ws.send(json.dumps(hello))

    async def _heartbeat_loop(self, ws) -> None:
        """Send periodic heartbeats to keep the connection alive."""
        while not self._shutdown:
            await asyncio.sleep(HEARTBEAT_S)
            try:
                await self._ws_send({"type": "heartbeat", "ts": time.time()})
            except Exception:
                break  # connection lost, will reconnect

    async def _ws_send(self, payload: dict) -> None:
        """One complete text frame. Shared by RPC and the web channel."""
        ws = self._ws
        if ws is None:
            return
        data = json.dumps(payload)
        async with self._send_lock:
            if self._ws is None:
                return
            await self._ws.send(data)

    async def _handle_message(self, message: str) -> None:
        """Ping, bounded chat RPC, and (when enabled) streamed web frames."""
        if isinstance(message, bytes):
            message = message.decode("utf-8", "replace")
        if not isinstance(message, str):
            return
        if frame_too_large(message, MAX_RPC_BYTES):
            log.warning("uplink: oversized gateway frame rejected")
            return
        try:
            data = json.loads(message)
        except (json.JSONDecodeError, TypeError):
            log.warning("uplink: invalid JSON from gateway")
            return
        if not isinstance(data, dict):
            return
        kind = data.get("type")
        if isinstance(kind, str) and kind.startswith("web_"):
            await self.web.handle(data)
            return
        if len(message) > MAX_RPC_BYTES:
            log.warning("uplink: oversized gateway frame rejected")
            return
        if kind == "ping" and self._ws is not None:
            await self._ws_send({"type": "pong"})
        elif kind == "rpc_request":
            await self._handle_rpc(data)
        else:
            self._note_unknown_type(kind)

    def _note_unknown_type(self, kind) -> None:
        """The gateway may answer that it does not know notify.event.

        Log that once and leave the socket up. With notify.uplink off this
        stays silent, so the flag-off path does not change.
        """
        if not getattr(self.config, "notify_uplink", False):
            return
        label = kind if isinstance(kind, str) and kind else "(missing)"
        if label in self._unknown_types_logged:
            return
        self._unknown_types_logged.add(label)
        log.warning(
            "uplink: gateway type %s is unknown; logged once, uplink continues",
            label,
        )

    async def send_notify_event(self, event: dict) -> bool:
        """Send one notify.event. True when this id is on the wire or was already sent.

        Flag off, a bad event, or no socket returns False so the caller can retry.
        A repeat id returns True and does not send a second frame.
        """
        if not getattr(self.config, "notify_uplink", False):
            return False
        safe = project_event(event)
        if safe is None:
            return False
        event_id = safe["id"]
        if event_id in self._notify_sent:
            return True
        if self._ws is None:
            log.info("notify uplink: not connected, %s not sent", event_id)
            return False
        self._notify_sent.add(event_id)
        self._notify_sent_order.append(event_id)
        if len(self._notify_sent_order) > 500:
            dropped = self._notify_sent_order.pop(0)
            self._notify_sent.discard(dropped)
        await self._ws_send(frame_for(safe))
        return True

    async def _handle_rpc(self, data: dict) -> None:
        request_id = data.get("request_id")
        if not isinstance(request_id, str) or not request_id or len(request_id) > 128:
            return
        op, payload = data.get("op"), data.get("payload", {})
        fingerprint = rpc_fingerprint(op, payload)
        async with self._rpc_lock:
            cached = self._rpc_cache.get(request_id)
            if cached is not None:
                if cached[0] == fingerprint:
                    response = cached[1]
                else:
                    response = self._rpc_response(request_id, 409, {"error": "request_id reused with different payload"})
            else:
                if not isinstance(op, str) or op not in ALLOWED_RPC_OPS:
                    status, body = 403, {"error": "unsupported operation"}
                elif not isinstance(payload, dict):
                    status, body = 400, {"error": "payload must be an object"}
                else:
                    try:
                        status, body = await self._dispatch_rpc(
                            op, payload, request_id=request_id,
                            fingerprint=fingerprint,
                        )
                    except (TurnBusyError, AdmissionBusy, ReceiptConflict) as exc:
                        status, body = 409, {"error": str(exc)}
                    except RoomTurnRefused as exc:
                        status, body = 400, {"error": exc.message, "code": exc.code}
                    except (ValueError, TypeError):
                        status, body = 400, {"error": "invalid RPC payload"}
                    except Exception:
                        log.exception("uplink: RPC failed")
                        status, body = 500, {"error": "internal RPC failure"}
                response = self._rpc_response(request_id, status, body)
                if isinstance(op, str) and op in MUTATING_RPC_OPS:
                    self._rpc_cache[request_id] = (fingerprint, response)
                    if len(self._rpc_cache) > RPC_CACHE_SIZE:
                        self._rpc_cache.popitem(last=False)
            # Cache BEFORE send: a dropped connection must not repeat a mutation.
            if self._ws is not None:
                await self._ws_send(response)

    @staticmethod
    def _rpc_response(request_id: str, status: int, body: dict) -> dict:
        return {"type": "rpc_response", "request_id": request_id,
                "ok": status < 400, "status": status, "payload": body,
                "error": body.get("error") if status >= 400 else None}

    async def _replay_durable_run(
        self,
        conv_id: str,
        run_id: str,
        after_id: int,
        msgs: list,
        identity: dict,
    ) -> tuple[int, dict]:
        """Return a stored run that is not the open in-memory run.

        200 only for a terminal row (completed, interrupted, failed, and the
        other terminal states). ``state`` is that semantic state, so it
        matches ``run.semantic_state``. A non-terminal row, including one a
        live peer bridge still owns, is 409 and never ``running: false``.
        """
        from agent_bridge.runtime.types import TERMINAL_STATES
        from agent_bridge.web.api import _msg_json

        store = self.service.store
        durable = await store.get_runtime_run(run_id)
        known = durable is not None and durable.conversation_id == conv_id
        live_id = identity.get("run_id") or ""
        live_open = bool(identity.get("open"))
        if not known:
            if live_id and live_open:
                return 409, {"error": "requested run is not the current runtime identity"}
            return 404, {"error": "run not found"}
        state_name = (
            durable.semantic_state.value
            if hasattr(durable.semantic_state, "value")
            else str(durable.semantic_state)
        )
        if state_name not in {item.value for item in TERMINAL_STATES}:
            return 409, {"error": "run is still open"}
        fresh = [m for m in msgs if m.id > after_id and m.run_id == run_id]
        body = {
            "messages": [_msg_json(m) for m in fresh],
            "running": False,
            "last_message_id": msgs[-1].id if msgs else 0,
            "run_identity": run_id,
            "generation": durable.generation,
            "state": state_name,
            "run": durable.as_dict(),
            "orphan_possible": bool(durable.orphan_possible),
            "pid": durable.pid,
        }
        record_identity = await self.service.run_record_identity(conv_id, run_id)
        if isinstance(record_identity, dict):
            body["identity"] = record_identity
        return 200, body

    async def _dispatch_rpc(
        self, op: str, payload: dict, request_id: str = "", fingerprint: str = ""
    ) -> tuple[int, dict]:
        from agent_bridge.models import Channel
        from agent_bridge.web.api import API_PAGE_SIZE, _conv_json, _msg_json

        if op == "conversation.create":
            agent_id = str(payload.get("surface_id") or payload.get("agent_id") or "").strip()
            title = str(payload.get("title") or "").strip()
            if not agent_id:
                return 400, {"error": "surface_id is required"}
            try:
                conv = await self.service.start_conversation(agent_id, Channel.WEB.value, title)
            except ValueError as exc:
                return 400, {"error": str(exc)}
            return 201, _conv_json(conv)
        store = self.service.store
        if op == "conversation.get":
            conv_id = str(payload.get("conversation_id") or "")
            conv = await store.get_conversation(conv_id)
            if conv is None:
                return 404, {"error": "conversation not found"}
            msgs = await store.list_messages(conv_id, limit=API_PAGE_SIZE)
            return 200, {
                "conversation": _conv_json(conv),
                "messages": [_msg_json(m) for m in msgs],
                "running": self.service.turn_running(conv_id),
            }
        if op == "conversation.list":
            archived = bool(payload.get("archived"))
            convs = await store.list_conversations(archived=archived)
            return 200, {"conversations": [_conv_json(c) for c in convs]}
        if op == "conversation.drop_empty":
            # Room cleanup only. A conversation with a message or a CLI
            # session is left alone.
            conv_id = str(payload.get("conversation_id") or "")
            conv = await store.get_conversation(conv_id)
            if conv is None:
                return 200, {"dropped": False, "reason": "missing"}
            if (getattr(conv, "agent_session_id", "") or "").strip():
                return 409, {
                    "error": "conversation is not empty",
                    "code": "not_empty",
                }
            if await store.list_messages(conv_id, limit=1):
                return 409, {
                    "error": "conversation is not empty",
                    "code": "not_empty",
                }
            await self.service.delete_conversation(conv_id)
            return 200, {"dropped": True}
        if op == "message.post":
            conv_id = str(payload.get("conversation_id") or "")
            text = str(payload.get("text") or "").strip()
            if not text:
                return 400, {"error": "text is required"}
            if "room" in payload and type(payload.get("room")) is not bool:
                return 400, {"error": "room must be a boolean", "code": "invalid"}
            room = payload.get("room") is True
            key = gateway_request_key(self.config, request_id)
            fp = fingerprint or rpc_fingerprint(op, payload)
            # Replay before refuse_if_room. That check sees the admitted
            # user message and would answer room_resume_refused. A matching
            # admission returns the original 202; only a new request is checked.
            prior = await self.service.admissions.get_by_request_key(key)
            if prior is not None:
                if (
                    prior["fingerprint"] != fp
                    or prior["conversation_id"] != conv_id
                ):
                    return 409, {
                        "error": "request_id reused with different payload"
                    }
                msg = await store.get_message(prior["message_id"])
                if msg is None:
                    return 404, {"error": "admitted message not found"}
                return 202, {
                    "message": _msg_json(msg),
                    "running": self.service.turn_running(conv_id),
                    "run_identity": prior["turn_id"],
                    "turn_identity": prior["turn_id"],
                    "generation": None,
                }
            if room:
                # A new request only. Replay already returned above.
                await refuse_if_room(self.service, conv_id)
            if self.service.turn_running(conv_id):
                return 409, {"error": "conversation already has an active turn"}
            token = push_gateway_request(key, fp)
            try:
                msg = await self.service.start_turn(conv_id, text, room=room)
            finally:
                pop_gateway_request(token)
            if msg is None:
                return 404, {"error": "conversation not found"}
            # Correlate with this admission, never with whichever run is latest.
            # A fast completed run may already have been superseded locally.
            # turn_identity is that same initial run id.
            run_id = self.service.admitted_run_id(msg.id)
            if not run_id:
                return 409, {"error": "no admitted run identity; inspect conversation messages"}
            identity = {}
            record_identity = None
            for _ in range(25):
                current = self.service.runtime.current_run_identity(conv_id)
                if current.get("run_id") == run_id:
                    identity = current
                    record_identity = await self.service.run_record_identity(conv_id, run_id)
                    break
                if not self.service.turn_running(conv_id):
                    break
                await asyncio.sleep(0.01)
            body = {
                "message": _msg_json(msg), "running": self.service.turn_running(conv_id),
                "run_identity": run_id,
                "turn_identity": run_id,
                "generation": identity.get("generation"),
            }
            if isinstance(record_identity, dict):
                body["identity"] = record_identity
            return 202, body
        if op in {"message.list", "run.replay"}:
            conv_id = str(payload.get("conversation_id") or "")
            conv = await store.get_conversation(conv_id)
            if conv is None:
                return 404, {"error": "conversation not found"}
            after_id = payload.get("after_id", 0)
            if type(after_id) is not int or after_id < 0:
                return 400, {"error": "after_id must be a nonnegative integer"}
            if op == "run.replay" and "turn_identity" in payload:
                return await self._replay_turn(conv_id, payload, after_id)
            run_id = payload.get("run_identity") if op == "run.replay" else None
            if run_id is not None and (not isinstance(run_id, str) or not run_id.strip()):
                return 400, {"error": "run_identity must be a nonempty string"}
            # Snapshot state AFTER the DB await so a new begin() cannot slip
            # between the identity check and returning another run's messages.
            msgs = await store.list_messages(conv_id, limit=API_PAGE_SIZE)
            identity = self.service.runtime.current_run_identity(conv_id)
            if run_id and identity.get("run_id") != run_id:
                return await self._replay_durable_run(
                    conv_id, run_id, after_id, msgs, identity,
                )
            fresh = [m for m in msgs if m.id > after_id and (not run_id or m.run_id == run_id)]
            last_id = msgs[-1].id if msgs else 0
            body = {
                "messages": [_msg_json(m) for m in fresh],
                "running": self.service.turn_running(conv_id),
                "last_message_id": last_id,
                "run_identity": identity.get("run_id"),
                "generation": identity.get("generation"),
            }
            record_identity = await self.service.run_record_identity(
                conv_id, identity.get("run_id") or None
            )
            if isinstance(record_identity, dict):
                body["identity"] = record_identity
            return 200, body
        if op == "turn.get":
            conv_id = str(payload.get("conversation_id") or "")
            conv = await store.get_conversation(conv_id)
            if conv is None:
                return 404, {"error": "conversation not found"}
            if "turn_identity" in payload:
                return await self._turn_receipt(conv_id, payload.get("turn_identity"))
            msgs = await store.list_messages(conv_id, limit=1)
            running = self.service.turn_running(conv_id)
            body = {
                "state": "running" if running else "idle",
                "last_message_id": msgs[-1].id if msgs else 0,
            }
            asked = payload.get("run_identity")
            snap = None
            if isinstance(asked, str) and asked.strip():
                snap = await store.get_runtime_run(asked.strip())
                if snap is not None and snap.conversation_id != conv_id:
                    snap = None
            elif not running:
                snap = await store.get_latest_runtime_run(conv_id)
            if snap is not None:
                semantic = (
                    snap.semantic_state.value
                    if hasattr(snap.semantic_state, "value")
                    else str(snap.semantic_state)
                )
                body["run_identity"] = snap.run_id
                body["run_state"] = semantic
                body["orphan_possible"] = bool(snap.orphan_possible)
                body["pid"] = snap.pid
                body["run"] = snap.as_dict()
            return 200, body
        if op == "turn.stop":
            conv_id = str(payload.get("conversation_id") or "")
            if await store.get_conversation(conv_id) is None:
                return 404, {"error": "conversation not found"}
            run_id = payload.get("run_identity")
            generation = payload.get("generation")
            if run_id is not None and (not isinstance(run_id, str) or not run_id.strip()):
                return 400, {"error": "run_identity must be a nonempty string"}
            if generation is not None and (type(generation) is not int or generation <= 0):
                return 400, {"error": "generation must be a positive integer"}
            if not run_id and generation is None:
                return 409, {"error": "a recorded run_identity or generation is required"}
            # Reject unknown identity before service's compatibility stop-current
            # fallback can act during a spawn window.
            if not self.service.runtime.current_run_identity(conv_id).get("run_id"):
                return 409, {"error": "runtime identity unavailable; retry after turn begins"}
            outcome = await self.service.stop_turn(conv_id, run_id=run_id, generation=generation)
            body = outcome.as_dict()
            if not outcome.cancelled:
                body["error"] = outcome.reason
            return (200 if outcome.cancelled else 409), body
        return 403, {"error": f"unsupported op {op}"}

    async def _turn_receipt(self, conv_id: str, turn_id) -> tuple[int, dict]:
        if not isinstance(turn_id, str) or not turn_id.strip():
            return 400, {"error": "turn_identity must be a nonempty string"}
        receipt = await self.service.admissions.get(turn_id.strip())
        if receipt is None or receipt["conversation_id"] != conv_id:
            return 404, {"error": "turn not found"}
        state = self.service.admissions.reported_state(receipt)
        body = {
            "state": state,
            "turn_identity": receipt["turn_id"],
            "run_identity": receipt["latest_run_id"] or receipt["turn_id"],
            "last_message_id": receipt["message_id"],
        }
        reason = receipt.get("ended_reason") or ""
        if reason:
            body["ended_reason"] = reason
        return 200, body

    async def _replay_turn(
        self, conv_id: str, payload: dict, after_id: int
    ) -> tuple[int, dict]:
        """Receipt replay: only messages whose run is a member of the turn."""
        from agent_bridge.web.api import API_PAGE_SIZE, _msg_json

        turn_id = payload.get("turn_identity")
        if not isinstance(turn_id, str) or not turn_id.strip():
            return 400, {"error": "turn_identity must be a nonempty string"}
        receipt = await self.service.admissions.get(turn_id.strip())
        if receipt is None or receipt["conversation_id"] != conv_id:
            return 404, {"error": "turn not found"}
        state = self.service.admissions.reported_state(receipt)
        members = set(await self.service.admissions.run_ids(receipt["turn_id"]))
        msgs = await self.service.store.list_messages(conv_id, limit=API_PAGE_SIZE)
        fresh = [
            m for m in msgs
            if m.id > after_id and m.run_id and m.run_id in members
        ]
        latest = receipt["latest_run_id"] or receipt["turn_id"]
        running = (
            state == "running"
            and receipt["owner_id"] == self.service.admissions.owner_id
            and self.service.turn_running(conv_id)
        )
        identity = self.service.runtime.current_run_identity(conv_id)
        generation = (
            identity.get("generation")
            if identity.get("run_id") == latest
            else None
        )
        body = {
            "messages": [_msg_json(m) for m in fresh],
            "running": running,
            "last_message_id": fresh[-1].id if fresh else 0,
            "run_identity": latest,
            "turn_identity": receipt["turn_id"],
            "generation": generation,
            "state": state,
        }
        reason = receipt.get("ended_reason") or ""
        if reason:
            body["ended_reason"] = reason
        return 200, body

    @property
    def connected(self) -> bool:
        """True when the uplink is connected to the gateway."""
        # P1-1: use tracked state instead of .open (removed in websockets 14+)
        return self._connected and self._ws is not None
