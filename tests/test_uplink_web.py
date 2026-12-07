"""Streamed web channel on the uplink. Hermetic: no listening server, no socket."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import time
from unittest.mock import MagicMock

import pytest

from agent_bridge.config import BridgeConfig, load_config
from agent_bridge.models import AgentProfile, Channel
from agent_bridge.service import ChatService
from agent_bridge.uplink import MAX_RPC_BYTES, GatewayUplink
from agent_bridge.uplink_web import (
    MAX_CONCURRENT_STREAMS,
    MAX_WEB_FRAME_BYTES,
    WEB_CHUNK_BYTES,
    WEB_WINDOW_BYTES,
    frame_too_large,
)
from agent_bridge.web.app import create_app
from fastapi import Request
from starlette.responses import Response


class FakeWS:
    def __init__(self):
        self.frames: list[dict] = []
        self.times: list[float] = []

    async def send(self, data: str) -> None:
        self.frames.append(json.loads(data))
        self.times.append(time.monotonic())

    async def close(self) -> None:
        return None


def _uplink(mode: str = "full", app=None) -> GatewayUplink:
    cfg = BridgeConfig()
    cfg.gateway_url = "wss://gateway.example/uplink"
    cfg.machine_key = "test-machine-key"
    cfg.uplink_web = mode
    cfg.host = "127.0.0.1"
    cfg.port = 8765
    svc = MagicMock(spec=ChatService)
    ul = GatewayUplink(cfg, svc, app)
    ul._ws = FakeWS()
    return ul


@pytest.fixture(autouse=True)
async def _cancel_leftover_tasks():
    yield
    current = asyncio.current_task()
    pending = [task for task in asyncio.all_tasks() if task is not current and not task.done()]
    for task in pending:
        task.cancel()
    if pending:
        await asyncio.wait(pending, timeout=2)


def _b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


def _body(ws: FakeWS, stream_id: str) -> bytes:
    parts = [
        frame for frame in ws.frames
        if frame.get("type") == "web_body" and frame.get("stream_id") == stream_id
    ]
    parts.sort(key=lambda frame: frame["seq"])
    return b"".join(base64.b64decode(frame["data_b64"]) for frame in parts)


def _of(ws: FakeWS, kind: str, stream_id: str | None = None) -> list[dict]:
    return [
        frame for frame in ws.frames
        if frame.get("type") == kind and (stream_id is None or frame.get("stream_id") == stream_id)
    ]


async def _wait_for(ws: FakeWS, kind: str, stream_id: str, timeout: float = 3.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        found = _of(ws, kind, stream_id)
        if found:
            return found[-1]
        await asyncio.sleep(0.01)
    raise AssertionError(f"no {kind} for {stream_id}; frames={ [f.get('type') for f in ws.frames] }")


async def _open(ul: GatewayUplink, stream_id: str, method: str = "GET", path: str = "/", **extra) -> None:
    frame = {
        "type": "web_open",
        "stream_id": stream_id,
        "method": method,
        "path": path,
        "query": "",
        "headers": {},
    }
    frame.update(extra)
    await ul._handle_message(json.dumps(frame))


async def _chunk(ul: GatewayUplink, stream_id: str, seq: int, raw: bytes) -> None:
    await ul._handle_message(json.dumps({
        "type": "web_body",
        "stream_id": stream_id,
        "seq": seq,
        "data_b64": _b64(raw),
    }))


async def _end(ul: GatewayUplink, stream_id: str) -> None:
    await ul._handle_message(json.dumps({"type": "web_end", "stream_id": stream_id}))


async def _push_body(ul: GatewayUplink, stream_id: str, payload: bytes, *, timeout: float = 30.0) -> int:
    """Send like YOMG: stop at the credit window, resume when the app consumes."""
    credit = WEB_WINDOW_BYTES
    seen = 0
    seq = 0
    offset = 0
    deadline = time.monotonic() + timeout
    while offset < len(payload):
        frames = _of(ul._ws, "web_credit", stream_id)
        while seen < len(frames):
            credit += int(frames[seen]["bytes"])
            seen += 1
        if credit <= 0:
            if time.monotonic() > deadline:
                raise AssertionError(f"no web_credit for {stream_id}")
            await asyncio.sleep(0.01)
            continue
        take = min(credit, WEB_CHUNK_BYTES, len(payload) - offset)
        await _chunk(ul, stream_id, seq, payload[offset:offset + take])
        credit -= take
        offset += take
        seq += 1
        await asyncio.sleep(0)
    return seq


def _ack_responses(ul: GatewayUplink, stream_id: str) -> tuple[asyncio.Event, asyncio.Task]:
    """Grant response credit as body frames arrive, the way the browser's proxy does."""
    stop = asyncio.Event()

    async def _ack() -> None:
        seen = 0
        while not stop.is_set():
            frames = _of(ul._ws, "web_body", stream_id)
            while seen < len(frames):
                raw = base64.b64decode(frames[seen]["data_b64"])
                seen += 1
                if raw:
                    await ul._handle_message(json.dumps({
                        "type": "web_credit",
                        "stream_id": stream_id,
                        "bytes": len(raw),
                    }))
            await asyncio.sleep(0.005)

    return stop, asyncio.create_task(_ack())


def _attachment_body(text: str, filename: str, content: bytes) -> tuple[bytes, str]:
    """multipart/form-data as the phone sends it: one text field and one file."""
    boundary = "----yomgattach"
    head = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="text"\r\n\r\n'
        f"{text}\r\n"
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="files"; filename="{filename}"\r\n'
        f"Content-Type: text/plain\r\n\r\n"
    ).encode()
    tail = f"\r\n--{boundary}--\r\n".encode()
    return head + content + tail, f"multipart/form-data; boundary={boundary}"


async def _raw_http(app, method: str, path: str, headers: dict | None = None, body: bytes = b"") -> tuple[int, bytes]:
    payload = bytearray()
    status = {"code": 0}

    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}

    async def send(message):
        if message["type"] == "http.response.start":
            status["code"] = int(message["status"])
        elif message["type"] == "http.response.body":
            payload.extend(message.get("body") or b"")

    encoded = [(key.lower().encode(), value.encode()) for key, value in (headers or {}).items()]
    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.4"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": encoded,
        "client": ("203.0.113.5", 1234),
        "server": ("evil.example", 80),
    }
    await app(scope, receive, send)
    return status["code"], bytes(payload)


def _page(text: bytes):
    async def app(scope, receive, send):
        while True:
            message = await receive()
            if message["type"] != "http.request":
                return
            if not message.get("more_body", False):
                break
        await send({
            "type": "http.response.start",
            "status": 200,
            "headers": [(b"content-type", b"text/html"), (b"set-cookie", b"bridge_session=secret-value")],
        })
        await send({"type": "http.response.body", "body": text, "more_body": False})
    return app


@pytest.mark.asyncio
async def test_mode_off_refuses_without_calling_the_app(caplog):
    caplog.set_level(logging.INFO, logger="agent_bridge.uplink")
    called = False

    async def app(scope, receive, send):
        nonlocal called
        called = True

    ul = _uplink("off", app)
    await _open(ul, "s1", path="/files", method="GET")
    assert called is False
    err = _of(ul._ws, "web_error", "s1")
    assert err and err[0]["reason"] == "uplink_web off"
    assert "uplink web GET /files status=0 bytes=0" in caplog.text


@pytest.mark.asyncio
async def test_invalid_mode_falls_back_to_off(tmp_path, monkeypatch, caplog):
    monkeypatch.delenv("BRIDGE_UPLINK_WEB", raising=False)
    env = tmp_path / "bridge.env"
    yml = tmp_path / "config.yaml"
    yml.write_text("{}\n", encoding="utf-8")
    env.write_text("BRIDGE_UPLINK_WEB=sometimes\n", encoding="utf-8")
    caplog.set_level(logging.WARNING, logger="agent_bridge.config")
    cfg = load_config(config_path=str(yml), env_path=str(env))
    assert cfg.uplink_web == "off"
    assert "sometimes" in caplog.text

    monkeypatch.delenv("BRIDGE_UPLINK_WEB", raising=False)
    env.write_text("BRIDGE_UPLINK_WEB=FULL\n", encoding="utf-8")
    cfg = load_config(config_path=str(yml), env_path=str(env))
    assert cfg.uplink_web == "full"


@pytest.mark.asyncio
async def test_get_page_post_form_and_no_set_cookie():
    seen = {}

    async def app(scope, receive, send):
        body = bytearray()
        while True:
            message = await receive()
            if message["type"] != "http.request":
                return
            body.extend(message.get("body") or b"")
            if not message.get("more_body", False):
                break
        seen["method"] = scope["method"]
        seen["body"] = bytes(body)
        seen["state"] = dict(scope.get("state") or {})
        names = [name.lower() for name, _value in scope["headers"]]
        seen["host"] = dict(scope["headers"]).get(b"host", b"").decode()
        seen["dropped"] = [name for name in (b"cookie", b"authorization", b"cf-connecting-ip") if name in dict(scope["headers"])]
        assert b"cookie" not in names
        text = b"New chat" if scope["method"] == "GET" else body
        await send({"type": "http.response.start", "status": 200, "headers": [
            (b"content-type", b"text/html"),
            (b"set-cookie", b"bridge_session=secret-value"),
        ]})
        await send({"type": "http.response.body", "body": text, "more_body": False})

    ul = _uplink("full", app)
    await _open(ul, "g", headers={"Cookie": "a=b", "Authorization": "Bearer z", "Cf-Connecting-Ip": "1.1.1.1"})
    await _end(ul, "g")
    head = await _wait_for(ul._ws, "web_head", "g")
    assert head["status"] == 200
    assert "set-cookie" not in {k.lower() for k in head["headers"]}
    assert "secret-value" not in json.dumps(head)
    assert _body(ul._ws, "g") == b"New chat"
    assert seen["state"]["via_uplink"] is True
    assert seen["host"] == "127.0.0.1:8765"
    assert seen["dropped"] == []

    await _open(
        ul, "p", method="POST", path="/settings/machine-name",
        headers={"content-type": "application/x-www-form-urlencoded", "content-length": "11"},
    )
    await _chunk(ul, "p", 0, b"name=Pocket")
    await _end(ul, "p")
    await _wait_for(ul._ws, "web_end", "p")
    assert seen["body"] == b"name=Pocket"
    assert _body(ul._ws, "p") == b"name=Pocket"


@pytest.mark.asyncio
async def test_multimb_upload_download_and_sse_are_chunked():
    got = bytearray()

    async def upload(scope, receive, send):
        while True:
            message = await receive()
            if message["type"] != "http.request":
                return
            got.extend(message.get("body") or b"")
            if not message.get("more_body", False):
                break
        text = str(len(got)).encode()
        await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"text/plain")]})
        await send({"type": "http.response.body", "body": text, "more_body": False})

    ul = _uplink("full", upload)
    payload = b"M" * (2 * 1024 * 1024)
    await _open(ul, "up", method="POST", path="/__ul", headers={
        "content-type": "multipart/form-data; boundary=----bound",
        "content-length": str(len(payload)),
    })
    seq = await _push_body(ul, "up", payload)
    assert seq > 1
    await _end(ul, "up")
    await _wait_for(ul._ws, "web_end", "up")
    assert got == payload
    assert _body(ul._ws, "up") == str(len(payload)).encode()

    async def download(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"application/octet-stream")]})
        blob = b"D" * (2 * 1024 * 1024)
        step = 300 * 1024
        for offset in range(0, len(blob), step):
            await asyncio.sleep(0.05)
            await send({"type": "http.response.body", "body": blob[offset:offset + step], "more_body": True})
        await send({"type": "http.response.body", "body": b"", "more_body": False})

    ul = _uplink("full", download)
    started = time.monotonic()
    stop_ack, acker = _ack_responses(ul, "dl")
    try:
        await _open(ul, "dl", path="/__dl")
        await _end(ul, "dl")
        first = await _wait_for(ul._ws, "web_body", "dl")
        first_at = time.monotonic()
        await _wait_for(ul._ws, "web_end", "dl", timeout=5)
        assert time.monotonic() - first_at > 0.15
        assert first_at - started < 0.4
        assert _body(ul._ws, "dl") == b"D" * (2 * 1024 * 1024)
        seqs = [frame["seq"] for frame in _of(ul._ws, "web_body", "dl")]
        assert seqs == list(range(len(seqs)))
        assert len(seqs) > 1
    finally:
        stop_ack.set()
        acker.cancel()

    async def sse(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"text/event-stream")]})
        await send({"type": "http.response.body", "body": b"event: chunk\ndata: one\n\n", "more_body": True})
        await asyncio.sleep(0.25)
        await send({"type": "http.response.body", "body": b"event: chunk\ndata: two\n\n", "more_body": True})
        await send({"type": "http.response.body", "body": b"", "more_body": False})

    ul = _uplink("full", sse)
    await _open(ul, "sse", path="/c/c1/stream")
    await _wait_for(ul._ws, "web_body", "sse")
    await _wait_for(ul._ws, "web_end", "sse", timeout=3)
    bodies = _of(ul._ws, "web_body", "sse")
    assert len(bodies) >= 2
    gap = ul._ws.times[ul._ws.frames.index(bodies[1])] - ul._ws.times[ul._ws.frames.index(bodies[0])]
    assert gap >= 0.15
    assert b"one" in _body(ul._ws, "sse") and b"two" in _body(ul._ws, "sse")


@pytest.mark.asyncio
async def test_real_send_accepts_sixteen_mb_attachment(tmp_path):
    """Form text plus a 16 MB file through the web channel, paced by credit."""
    cfg = BridgeConfig(
        provider_mode="mock",
        auth_token="test-token-value",
        data_dir=str(tmp_path / "data"),
        host="127.0.0.1",
        port=8765,
        gateway_url="",
        uplink_web="full",
        agents=[AgentProfile(id="grok", label="Grok", kind="grok")],
    )
    app = create_app(cfg, skip_auth=False)
    async with app.router.lifespan_context(app):
        conv = await app.state.service.start_conversation("grok", Channel.WEB.value)
        body, ctype = _attachment_body("see attachment", "big.txt", b"y" * (16 * 1024 * 1024))
        assert len(body) > WEB_WINDOW_BYTES
        ul = app.state.uplink
        ul._ws = FakeWS()
        await _open(
            ul, "att", method="POST", path=f"/c/{conv.id}/send",
            headers={"content-type": ctype, "content-length": str(len(body))},
        )
        seq = await _push_body(ul, "att", body)
        assert seq > 1
        await _end(ul, "att")
        await _wait_for(ul._ws, "web_end", "att", timeout=30)
        assert not _of(ul._ws, "web_error", "att")
        head = _of(ul._ws, "web_head", "att")
        assert head and head[0]["status"] == 303

        await _open(ul, "poll", path=f"/c/{conv.id}/new", query="after_id=0")
        await _end(ul, "poll")
        await _wait_for(ul._ws, "web_end", "poll", timeout=5)
        assert b"big.txt" in _body(ul._ws, "poll")


@pytest.mark.asyncio
async def test_cancel_mid_stream():
    seen = asyncio.Event()

    async def app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"partial", "more_body": True})
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            seen.set()
            raise

    ul = _uplink("full", app)
    await _open(ul, "c")
    await _wait_for(ul._ws, "web_body", "c")
    await ul._handle_message(json.dumps({"type": "web_cancel", "stream_id": "c"}))
    await asyncio.wait_for(seen.wait(), timeout=2)
    assert ul.web.cancel_count == 1
    assert "c" not in ul.web.streams


@pytest.mark.asyncio
async def test_concurrency_cap_and_backpressure():
    gate = asyncio.Event()

    async def blocked(scope, receive, send):
        await gate.wait()
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok", "more_body": False})

    ul = _uplink("full", blocked)
    for i in range(MAX_CONCURRENT_STREAMS):
        await _open(ul, f"n{i}", path=f"/{i}")
    await _open(ul, "overflow", path="/overflow")
    await asyncio.sleep(0.05)
    reasons = [frame["reason"] for frame in _of(ul._ws, "web_error")]
    assert "too many streams" in reasons
    assert len(ul.web.streams) == MAX_CONCURRENT_STREAMS
    gate.set()
    for _ in range(50):
        if not ul.web.streams:
            break
        await asyncio.sleep(0.02)
    assert ul.web.streams == {}

    hold = asyncio.Event()

    async def unread(scope, receive, send):
        if scope["path"] == "/upload":
            await hold.wait()
            return
        while True:
            message = await receive()
            if message["type"] != "http.request" or not message.get("more_body", False):
                break
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok", "more_body": False})

    ul = _uplink("full", unread)
    await _open(ul, "b", method="POST", path="/upload")
    chunk = b"x" * WEB_CHUNK_BYTES
    filled = WEB_WINDOW_BYTES // len(chunk)
    for seq in range(filled):
        await _chunk(ul, "b", seq, chunk)
    await asyncio.sleep(0.05)
    # A peer that stops at the window does not fail the stream, and a
    # second page on the same uplink still completes.
    assert not _of(ul._ws, "web_error", "b")
    assert "b" in ul.web.streams
    t0 = time.monotonic()
    await _open(ul, "sib", path="/sib")
    await _end(ul, "sib")
    await _wait_for(ul._ws, "web_end", "sib")
    assert time.monotonic() - t0 < 0.3
    assert _body(ul._ws, "sib") == b"ok"
    assert "b" in ul.web.streams

    t1 = time.monotonic()
    await _chunk(ul, "b", filled, chunk)
    assert time.monotonic() - t1 < 0.3
    err = _of(ul._ws, "web_error", "b")
    assert err and err[0]["reason"] == "credit"
    await _open(ul, "after", path="/after")
    await _end(ul, "after")
    await _wait_for(ul._ws, "web_end", "after")
    assert _body(ul._ws, "after") == b"ok"
    for _ in range(50):
        if "b" not in ul.web.streams and ul.web.inflight == 0:
            break
        await asyncio.sleep(0.02)
    assert "b" not in ul.web.streams
    assert ul.web.inflight == 0


@pytest.mark.asyncio
async def test_chunk_and_frame_limits_and_ping_during_stream():
    async def app(scope, receive, send):
        await asyncio.Event().wait()

    ul = _uplink("full", app)
    await _open(ul, "z", method="POST", path="/z")
    await ul._handle_message(json.dumps({
        "type": "web_body", "stream_id": "z", "seq": True, "data_b64": _b64(b"a"),
    }))
    assert _of(ul._ws, "web_error", "z")[0]["reason"] == "bad sequence"

    ul = _uplink("full", app)
    await _open(ul, "big", method="POST", path="/big")
    too_big = b"y" * (WEB_CHUNK_BYTES + 1)
    raw = json.dumps({
        "type": "web_body", "stream_id": "big", "seq": 0, "data_b64": _b64(too_big),
    })
    assert len(raw) <= MAX_WEB_FRAME_BYTES
    await ul._handle_message(raw)
    assert _of(ul._ws, "web_error", "big")[0]["reason"] == "chunk too large"

    ul = _uplink("full", app)
    await _open(ul, "live", path="/live")
    await ul._handle_message('{"type": "ping"}')
    assert _of(ul._ws, "pong")
    ul.web.close_all()
    await asyncio.sleep(0.05)

    huge = "x" * (MAX_WEB_FRAME_BYTES + 10)
    await ul._handle_message(huge)
    assert frame_too_large(huge, MAX_RPC_BYTES) is True
    ordinary = "y" * (MAX_RPC_BYTES + 10)
    assert frame_too_large(ordinary, MAX_RPC_BYTES) is True
    webish = '{"type": "web_body", "pad": "' + ("z" * (MAX_RPC_BYTES + 10)) + '"}'
    assert frame_too_large(webish, MAX_RPC_BYTES) is False


@pytest.mark.asyncio
async def test_slow_upload_leaves_the_read_loop_free(tmp_path):
    """A 16 MB upload whose app is not reading must not delay RPC or another GET."""
    release = asyncio.Event()
    started = asyncio.Event()
    cfg = BridgeConfig(
        provider_mode="mock",
        auth_token="test-token-value",
        data_dir=str(tmp_path / "slow"),
        host="127.0.0.1",
        port=8765,
        gateway_url="",
        uplink_web="full",
        agents=[AgentProfile(id="grok", label="Grok", kind="grok")],
    )
    app = create_app(cfg, skip_auth=False)

    @app.post("/__slow")
    async def slow(request: Request):
        started.set()
        await release.wait()
        total = 0
        async for part in request.stream():
            total += len(part)
        return {"bytes": total}

    @app.get("/__fast")
    async def fast():
        return Response(content=b"fast")

    payload = b"S" * (16 * 1024 * 1024)
    async with app.router.lifespan_context(app):
        ul = app.state.uplink
        ul._ws = FakeWS()
        inbox: asyncio.Queue[str | None] = asyncio.Queue()

        async def reader() -> None:
            while True:
                message = await inbox.get()
                if message is None:
                    return
                await ul._handle_message(message)

        reader_task = asyncio.create_task(reader())

        async def feed() -> None:
            credit = WEB_WINDOW_BYTES
            seen = 0
            seq = 0
            offset = 0
            await inbox.put(json.dumps({
                "type": "web_open",
                "stream_id": "slow",
                "method": "POST",
                "path": "/__slow",
                "query": "",
                "headers": {
                    "content-type": "application/octet-stream",
                    "content-length": str(len(payload)),
                },
            }))
            while offset < len(payload):
                frames = _of(ul._ws, "web_credit", "slow")
                while seen < len(frames):
                    credit += int(frames[seen]["bytes"])
                    seen += 1
                if credit <= 0:
                    await asyncio.sleep(0.01)
                    continue
                take = min(credit, WEB_CHUNK_BYTES, len(payload) - offset)
                await inbox.put(json.dumps({
                    "type": "web_body",
                    "stream_id": "slow",
                    "seq": seq,
                    "data_b64": _b64(payload[offset:offset + take]),
                }))
                credit -= take
                offset += take
                seq += 1
            await inbox.put(json.dumps({"type": "web_end", "stream_id": "slow"}))

        feed_task = asyncio.create_task(feed())
        try:
            await asyncio.wait_for(started.wait(), timeout=5)
            await asyncio.sleep(0.05)
            assert not _of(ul._ws, "web_error", "slow")
            t0 = time.monotonic()
            await inbox.put(json.dumps({
                "type": "rpc_request",
                "request_id": "r-list",
                "op": "conversation.list",
                "payload": {},
            }))
            await inbox.put(json.dumps({
                "type": "web_open",
                "stream_id": "page",
                "method": "GET",
                "path": "/__fast",
                "query": "",
                "headers": {},
            }))
            await inbox.put(json.dumps({"type": "web_end", "stream_id": "page"}))
            deadline = time.monotonic() + 0.3
            listed = None
            while time.monotonic() < deadline:
                for frame in ul._ws.frames:
                    if frame.get("type") == "rpc_response" and frame.get("request_id") == "r-list":
                        listed = frame
                if listed is not None and _of(ul._ws, "web_end", "page"):
                    break
                await asyncio.sleep(0.005)
            elapsed = time.monotonic() - t0
            assert listed is not None and listed.get("ok") is True, listed
            assert _of(ul._ws, "web_end", "page")
            assert _body(ul._ws, "page") == b"fast"
            assert elapsed < 0.3
            assert "slow" in ul.web.streams
            release.set()
            await asyncio.wait_for(feed_task, timeout=30)
            await _wait_for(ul._ws, "web_end", "slow", timeout=30)
            assert not _of(ul._ws, "web_error", "slow")
            assert str(len(payload)).encode() in _body(ul._ws, "slow")
        finally:
            release.set()
            feed_task.cancel()
            await inbox.put(None)
            reader_task.cancel()


@pytest.mark.asyncio
async def test_direct_http_cannot_claim_uplink_and_real_pages_work(tmp_path, caplog):
    caplog.set_level(logging.INFO, logger="agent_bridge.uplink")
    cfg = BridgeConfig(
        provider_mode="mock",
        auth_token="test-token-value",
        data_dir=str(tmp_path / "data"),
        host="127.0.0.1",
        port=8765,
        uplink_web="full",
        agents=[AgentProfile(id="grok", label="Grok", kind="grok")],
    )
    app = create_app(cfg, skip_auth=False)

    @app.get("/__echo")
    async def echo(request: Request):
        return {
            "host": request.headers.get("host"),
            "cookie": request.headers.get("cookie"),
            "authorization": request.headers.get("authorization"),
            "cf": request.headers.get("cf-connecting-ip"),
            "via": (request.scope.get("state") or {}).get("via_uplink"),
        }

    @app.get("/__cookie")
    async def cookie():
        resp = Response(content=b"ok")
        resp.set_cookie("bridge_session", "secret-value")
        return resp

    async with app.router.lifespan_context(app):
        status, body = await _raw_http(app, "GET", "/", {
            "via_uplink": "true",
            "x-via-uplink": "1",
            "cookie": "bridge_session=nope",
        })
        text = body.decode("utf-8", "replace")
        assert status == 200
        assert "Enter access token" in text
        assert "New chat" not in text
        status, _body_bytes = await _raw_http(app, "GET", "/api/v1/machine", {"x-via-uplink": "1"})
        assert status == 401

        ul = app.state.uplink
        ul._ws = FakeWS()
        await _open(ul, "home", headers={
            "cookie": "bridge_session=nope",
            "authorization": "Bearer secret-body",
            "cf-connecting-ip": "9.9.9.9",
            "host": "evil.example",
        }, query="access_token=token-in-query")
        await _end(ul, "home")
        await _wait_for(ul._ws, "web_end", "home")
        page = _body(ul._ws, "home").decode("utf-8", "replace")
        assert "New chat" in page
        assert "Enter access token" not in page
        # The audit line is written when the ASGI app returns, which is after
        # web_end on a slow homepage. Wait for it; do not treat web_end as the log.
        deadline = time.monotonic() + 2
        while "uplink web GET / status=200" not in caplog.text and time.monotonic() < deadline:
            await asyncio.sleep(0.02)
        assert "token-in-query" not in caplog.text
        assert "secret-body" not in caplog.text
        assert "uplink web GET / status=200" in caplog.text

        await _open(ul, "echo", path="/__echo", headers={
            "cookie": "a=b",
            "authorization": "Bearer z",
            "cf-connecting-ip": "1.2.3.4",
        })
        await _end(ul, "echo")
        await _wait_for(ul._ws, "web_end", "echo")
        echoed = json.loads(_body(ul._ws, "echo"))
        assert echoed["via"] is True
        assert echoed["cookie"] is None
        assert echoed["authorization"] is None
        assert echoed["cf"] is None
        assert echoed["host"] == "127.0.0.1:8765"

        await _open(ul, "cookie", path="/__cookie")
        await _end(ul, "cookie")
        head = await _wait_for(ul._ws, "web_head", "cookie")
        dumped = json.dumps(head).lower()
        assert "set-cookie" not in dumped
        assert "secret-value" not in dumped

        await _open(ul, "machine", path="/api/v1/machine")
        await _end(ul, "machine")
        await _wait_for(ul._ws, "web_end", "machine")
        assert json.loads(_body(ul._ws, "machine"))["uplink_web"] == "full"

        await _open(
            ul, "name", method="POST", path="/settings/machine-name",
            headers={"content-type": "application/x-www-form-urlencoded"},
        )
        await _chunk(ul, "name", 0, b"name=Pocket")
        await _end(ul, "name")
        await _wait_for(ul._ws, "web_end", "name")
        assert json.loads(_body(ul._ws, "name"))["ok"] is True
