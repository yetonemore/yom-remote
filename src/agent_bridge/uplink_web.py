"""Streamed web channel on the gateway uplink (AB-D60).

YOMG opens a stream with web_open / web_body / web_end / web_cancel. This
module feeds that request into the bridge's own ASGI app and streams the
response back as web_head / web_body / web_end. Ordinary chat RPC is untouched.

Flow control is a window, not a wait on the uplink read loop. Each direction
starts with WEB_WINDOW_BYTES of credit (the peer must use the same constant).
As the app consumes request bytes this side sends web_credit. As YOMG writes
response bytes it sends web_credit. A web_body past the remaining credit is a
protocol violation for that stream only. The response pump awaits credit; the
read loop never does.

A stream is an authenticated owner request: the machine key proved YOMG, and
YOMG proved the owner. The only mark is scope["state"]["via_uplink"], which a
direct HTTP request cannot set.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any, Optional

from agent_bridge.web.routes import MAX_REQUEST_BYTES

log = logging.getLogger("agent_bridge.uplink")

WEB_CHUNK_BYTES = 256 * 1024
# base64(256 KiB) is 349528 bytes, plus a small JSON envelope.
MAX_WEB_FRAME_BYTES = 400 * 1024
MAX_CONCURRENT_STREAMS = 16
# Initial credit each way. YOMG must use this same value. The read loop
# accepts at most this many unread request bytes per stream.
WEB_WINDOW_BYTES = 1 * 1024 * 1024
# Unread request bytes across streams. A full window on every stream.
MAX_INFLIGHT_BYTES = MAX_CONCURRENT_STREAMS * WEB_WINDOW_BYTES
# Attachments are 5 x 16 MB; MAX_REQUEST_BYTES is that plus form overhead.
MAX_WEB_REQUEST_BYTES = MAX_REQUEST_BYTES

_STREAM_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_METHODS = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"})
_HOP = frozenset({
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailer", "transfer-encoding", "upgrade", "proxy-connection",
})
_DROP_REQUEST = _HOP | {"cookie", "authorization", "host"}

_END = object()
_DISC = object()


def looks_like_web_frame(message: str) -> bool:
    head = message[:96]
    return '"web_' in head or "'web_" in head


@dataclass
class _Stream:
    stream_id: str
    method: str
    path: str
    queue: asyncio.Queue = field(default_factory=asyncio.Queue)
    task: Optional[asyncio.Task] = None
    queued: int = 0
    received: int = 0
    sent: int = 0
    status: int = 0
    in_seq: int = 0
    out_seq: int = 0
    # Bytes of request body the peer may still send. Starts at the window.
    recv_credit: int = WEB_WINDOW_BYTES
    # Bytes of response body we may still send. Starts at the window.
    send_credit: int = WEB_WINDOW_BYTES
    body_done: bool = False
    ended: bool = False
    cancelled: bool = False
    failed: bool = False
    closed: bool = False
    started: float = field(default_factory=time.monotonic)
    # Wakes the response pump. The uplink read loop never waits on it.
    send_credit_event: asyncio.Event = field(default_factory=asyncio.Event)


class WebMux:
    """Multiplex in-process ASGI streams on one uplink socket."""

    def __init__(self, uplink: Any):
        self.uplink = uplink
        self.streams: dict[str, _Stream] = {}
        self.inflight = 0
        self.cancel_count = 0

    def close_all(self) -> None:
        for stream in list(self.streams.values()):
            stream.cancelled = True
            self._stop(stream)
        self.streams.clear()

    async def handle(self, data: dict) -> None:
        kind = data.get("type")
        stream_id = data.get("stream_id")
        if not isinstance(stream_id, str) or not _STREAM_ID.fullmatch(stream_id):
            return
        mode = getattr(self.uplink.config, "uplink_web", "off")
        if mode != "full":
            if kind == "web_open":
                await self._emit({
                    "type": "web_error",
                    "stream_id": stream_id,
                    "reason": "uplink_web off",
                })
                self._audit_refused(data, "uplink_web off")
            return
        if kind == "web_open":
            await self._open(stream_id, data)
            return
        stream = self.streams.get(stream_id)
        if stream is None or stream.failed:
            return
        if kind == "web_body":
            await self._body(stream, data)
        elif kind == "web_end":
            self._wake_end(stream)
        elif kind == "web_cancel":
            await self._cancel(stream)
        elif kind == "web_credit":
            await self._grant_send(stream, data)

    async def _open(self, stream_id: str, data: dict) -> None:
        if stream_id in self.streams:
            await self._fail_id(stream_id, "duplicate stream", data)
            return
        if len(self.streams) >= MAX_CONCURRENT_STREAMS:
            await self._fail_id(stream_id, "too many streams", data)
            return
        app = self.uplink.app
        if app is None:
            await self._fail_id(stream_id, "web app unavailable", data)
            return
        method = str(data.get("method") or "").upper()
        path = data.get("path")
        query = data.get("query") or ""
        if method not in _METHODS or not _clean_path(path):
            await self._fail_id(stream_id, "bad request", data)
            return
        if not isinstance(query, str) or query.startswith("?"):
            query = str(query)[1:] if isinstance(query, str) and query.startswith("?") else ""
        if len(query) > 8192 or any(c in query for c in "\r\n\x00"):
            await self._fail_id(stream_id, "bad request", data)
            return
        headers = data.get("headers") or {}
        if not isinstance(headers, dict):
            await self._fail_id(stream_id, "bad request", data)
            return
        try:
            if _content_length(headers) > MAX_WEB_REQUEST_BYTES:
                await self._fail_id(stream_id, "body too large", data)
                return
        except ValueError:
            await self._fail_id(stream_id, "bad request", data)
            return
        stream = _Stream(stream_id=stream_id, method=method, path=path)
        self.streams[stream_id] = stream
        stream.task = asyncio.create_task(
            self._serve(stream, method, path, query, headers, app)
        )

    async def _body(self, stream: _Stream, data: dict) -> None:
        if stream.body_done or stream.cancelled:
            return
        seq = data.get("seq")
        if type(seq) is not int or seq != stream.in_seq:
            await self._fail(stream, "bad sequence")
            return
        raw_b64 = data.get("data_b64")
        if not isinstance(raw_b64, str):
            await self._fail(stream, "bad frame")
            return
        try:
            raw = base64.b64decode(raw_b64, validate=True)
        except Exception:
            await self._fail(stream, "bad frame")
            return
        if len(raw) > WEB_CHUNK_BYTES:
            await self._fail(stream, "chunk too large")
            return
        if stream.received + len(raw) > MAX_WEB_REQUEST_BYTES:
            await self._fail(stream, "body too large")
            return
        # Credit is checked and the frame is queued with no wait. A slow
        # app does not stall the uplink read loop; the peer stops sending
        # when its window is empty.
        if raw and len(raw) > stream.recv_credit:
            if not stream.failed and not stream.cancelled:
                await self._fail(stream, "credit")
            return
        stream.in_seq += 1
        stream.received += len(raw)
        if raw:
            stream.recv_credit -= len(raw)
            stream.queued += len(raw)
            self.inflight += len(raw)
            stream.queue.put_nowait(raw)

    def _wake_end(self, stream: _Stream) -> None:
        if stream.body_done or stream.cancelled:
            return
        stream.body_done = True
        stream.queue.put_nowait(_END)

    async def _cancel(self, stream: _Stream) -> None:
        self.cancel_count += 1
        stream.cancelled = True
        self._stop(stream)

    def _stop(self, stream: _Stream) -> None:
        """Cancel the serve task, or wake a reader if there is no task.

        Delivering a queue item and cancelling the same await leaves the task
        stuck in the "cancelling" state, so a live task is only cancelled.
        """
        stream.send_credit_event.set()
        task = stream.task
        if task is not None and task is not asyncio.current_task() and not task.done():
            task.cancel()
            return
        self._wake(stream)

    def _wake(self, stream: _Stream) -> None:
        try:
            stream.queue.put_nowait(_DISC)
        except Exception:
            pass

    async def _serve(
        self,
        stream: _Stream,
        method: str,
        path: str,
        query: str,
        headers: dict,
        app: Any,
    ) -> None:
        host = _bridge_host(self.uplink.config)
        scope = {
            "type": "http",
            # 2.4: the in-process caller cancels on web_cancel. A parallel
            # receive() for disconnect would steal the request body.
            "asgi": {"version": "3.0", "spec_version": "2.4"},
            "http_version": "1.1",
            "method": method,
            "scheme": "http",
            "path": path,
            "raw_path": path.encode("ascii", "ignore"),
            "query_string": query.encode("ascii", "ignore"),
            "headers": _request_headers(headers, host),
            "client": ("uplink", 0),
            "server": (self.uplink.config.host, int(self.uplink.config.port)),
            "state": {"via_uplink": True},
        }

        async def receive() -> dict:
            item = await stream.queue.get()
            if isinstance(item, bytes):
                n = len(item)
                if not stream.closed:
                    self._release(stream, n)
                if stream.cancelled or stream.failed:
                    return {"type": "http.disconnect"}
                # Replenish only what the app just took. This await is the
                # serve task, not the uplink read loop.
                if n:
                    stream.recv_credit += n
                    await self._emit({
                        "type": "web_credit",
                        "stream_id": stream.stream_id,
                        "bytes": n,
                    })
                return {"type": "http.request", "body": item, "more_body": True}
            if item is _END and not stream.cancelled:
                stream.body_done = True
                return {"type": "http.request", "body": b"", "more_body": False}
            return {"type": "http.disconnect"}

        async def send(message: dict) -> None:
            if stream.cancelled or stream.failed:
                return
            kind = message.get("type")
            if kind == "http.response.start":
                stream.status = int(message.get("status") or 500)
                await self._emit({
                    "type": "web_head",
                    "stream_id": stream.stream_id,
                    "status": stream.status,
                    "headers": _response_headers(message.get("headers") or []),
                })
                return
            if kind != "http.response.body":
                return
            body = message.get("body") or b""
            if not isinstance(body, (bytes, bytearray)):
                body = bytes(body)
            stream.sent += len(body)
            offset = 0
            while offset < len(body):
                if stream.cancelled or stream.failed:
                    return
                # Wait here, in the serve task. The read loop stays free
                # to take RPC, pings, and other streams' frames.
                while stream.send_credit <= 0:
                    if stream.cancelled or stream.failed:
                        return
                    stream.send_credit_event.clear()
                    if stream.send_credit > 0 or stream.cancelled or stream.failed:
                        break
                    await stream.send_credit_event.wait()
                if stream.cancelled or stream.failed:
                    return
                take = min(WEB_CHUNK_BYTES, len(body) - offset, stream.send_credit)
                chunk = bytes(body[offset:offset + take])
                stream.send_credit -= take
                offset += take
                await self._emit({
                    "type": "web_body",
                    "stream_id": stream.stream_id,
                    "seq": stream.out_seq,
                    "data_b64": base64.b64encode(chunk).decode("ascii"),
                })
                stream.out_seq += 1
            if not message.get("more_body", False) and not stream.ended:
                stream.ended = True
                await self._emit({"type": "web_end", "stream_id": stream.stream_id})

        try:
            await app(scope, receive, send)
            if stream.cancelled or stream.failed:
                return
            if not stream.status:
                stream.failed = True
                await self._emit({
                    "type": "web_error",
                    "stream_id": stream.stream_id,
                    "reason": "empty response",
                })
                return
            if not stream.ended:
                stream.ended = True
                await self._emit({"type": "web_end", "stream_id": stream.stream_id})
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("uplink web failed %s %s", method, path)
            if not stream.status and not stream.failed:
                stream.failed = True
                await self._emit({
                    "type": "web_error",
                    "stream_id": stream.stream_id,
                    "reason": "internal",
                })
        finally:
            self._audit(stream)
            stream.closed = True
            self._discard(stream)
            self.streams.pop(stream.stream_id, None)

    async def _grant_send(self, stream: _Stream, data: dict) -> None:
        """YOMG replenishes response credit as it writes to the browser."""
        n = data.get("bytes")
        if type(n) is not int or n < 0 or n > MAX_WEB_REQUEST_BYTES:
            await self._fail(stream, "credit")
            return
        if n == 0:
            return
        stream.send_credit += n
        stream.send_credit_event.set()

    def _release(self, stream: _Stream, n: int) -> None:
        if n <= 0:
            return
        stream.queued = max(0, stream.queued - n)
        self.inflight = max(0, self.inflight - n)

    def _discard(self, stream: _Stream) -> None:
        """Return unread body bytes to the inflight budget and drop them."""
        self._release(stream, stream.queued)
        while True:
            try:
                stream.queue.get_nowait()
            except asyncio.QueueEmpty:
                return

    async def _fail(self, stream: _Stream, reason: str) -> None:
        if stream.failed:
            return
        stream.failed = True
        stream.cancelled = True
        self._stop(stream)
        await self._emit({
            "type": "web_error",
            "stream_id": stream.stream_id,
            "reason": reason,
        })

    async def _fail_id(self, stream_id: str, reason: str, data: Optional[dict] = None) -> None:
        await self._emit({"type": "web_error", "stream_id": stream_id, "reason": reason})
        self._audit_refused(data or {}, reason)

    async def _emit(self, payload: dict) -> None:
        await self.uplink._ws_send(payload)

    def _audit(self, stream: _Stream) -> None:
        duration = time.monotonic() - stream.started
        log.info(
            "uplink web %s %s status=%s bytes=%s duration=%.3fs",
            stream.method,
            stream.path,
            stream.status,
            stream.sent,
            duration,
        )

    def _audit_refused(self, data: dict, reason: str) -> None:
        path = data.get("path") if isinstance(data.get("path"), str) else ""
        method = str(data.get("method") or "")
        log.info(
            "uplink web %s %s status=%s bytes=%s duration=%.3fs",
            method,
            path,
            0,
            0,
            0.0,
        )
        log.debug("uplink web refused: %s", reason)


def _clean_path(path: Any) -> bool:
    if not isinstance(path, str) or not path.startswith("/") or path.startswith("//"):
        return False
    if len(path) > 2048 or any(c in path for c in "\r\n\x00\\"):
        return False
    if "://" in path:
        return False
    return all(part != ".." for part in path.split("/"))


def _content_length(headers: dict) -> int:
    for key, value in headers.items():
        if str(key).lower() == "content-length":
            return int(value)
    return 0


def _bridge_host(config: Any) -> str:
    host = config.host or "127.0.0.1"
    port = int(config.port)
    if port in (80, 443):
        return str(host)
    return f"{host}:{port}"


def _request_headers(headers: dict, host: str) -> list[tuple[bytes, bytes]]:
    hop_extra: set[str] = set()
    for key, value in headers.items():
        if str(key).lower() == "connection":
            hop_extra.update(part.strip().lower() for part in str(value).split(",") if part.strip())
    out: list[tuple[bytes, bytes]] = []
    for key, value in headers.items():
        name = str(key).strip().lower()
        if name in _DROP_REQUEST or name in hop_extra or name.startswith("cf-"):
            continue
        text = str(value)
        if "\r" in text or "\n" in text or "\r" in name or "\n" in name:
            continue
        try:
            out.append((name.encode("latin-1"), text.encode("latin-1")))
        except UnicodeEncodeError:
            continue
    out.append((b"host", host.encode("latin-1")))
    return out


def _response_headers(raw: list) -> dict[str, str]:
    acc: dict[str, list[str]] = {}
    for item in raw:
        if not isinstance(item, (tuple, list)) or len(item) != 2:
            continue
        name_b, value_b = item
        name = name_b.decode("latin-1").lower() if isinstance(name_b, (bytes, bytearray)) else str(name_b).lower()
        value = value_b.decode("latin-1") if isinstance(value_b, (bytes, bytearray)) else str(value_b)
        if name in _HOP or name == "set-cookie":
            continue
        acc.setdefault(name, []).append(value)
    return {name: ", ".join(values) for name, values in acc.items()}


def frame_too_large(message: str, rpc_max: int) -> bool:
    """True when a text frame exceeds what a web chunk or an RPC frame may be."""
    if len(message) > MAX_WEB_FRAME_BYTES:
        return True
    if len(message) > rpc_max and not looks_like_web_frame(message):
        return True
    return False