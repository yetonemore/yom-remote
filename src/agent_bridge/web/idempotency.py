"""Optional POST idempotency for /api/v1.

A client may send ``client_request_id`` (8–64 characters, ``[A-Za-z0-9_-]``).
The same id and the same payload returns the first response. The same id with
a different payload is 409. The record is an in-memory LRU on this process
(``IDEMPOTENCY_MAX`` entries). It does not survive a restart and is not shared
with any other process or machine.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from collections import OrderedDict
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, Iterator

from fastapi import Request
from fastapi.responses import JSONResponse

IDEMPOTENCY_MAX = 256
_ID = re.compile(r"^[A-Za-z0-9_-]{8,64}$")


class IdempotencyStore:
    """Process-local LRU of ``id → (payload digest, status, JSON body)``."""

    def __init__(self, max_entries: int = IDEMPOTENCY_MAX) -> None:
        self.max_entries = max_entries
        self._items: OrderedDict[str, tuple[str, int, Any]] = OrderedDict()
        self._locks: dict[str, asyncio.Lock] = {}

    def get(self, key: str) -> tuple[str, int, Any] | None:
        found = self._items.get(key)
        if found is None:
            return None
        self._items.move_to_end(key)
        return found

    def put(self, key: str, digest: str, status: int, body: Any) -> None:
        self._items[key] = (digest, status, body)
        self._items.move_to_end(key)
        while len(self._items) > self.max_entries:
            old, _ = self._items.popitem(last=False)
            lock = self._locks.get(old)
            if lock is not None and not lock.locked():
                self._locks.pop(old, None)

    def lock_for(self, key: str) -> asyncio.Lock:
        lock = self._locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[key] = lock
        return lock


def get_store(app: Any) -> IdempotencyStore:
    store = getattr(app.state, "api_idempotency", None)
    if store is None:
        store = IdempotencyStore()
        app.state.api_idempotency = store
    return store


def _invalid() -> JSONResponse:
    return JSONResponse({"error": "invalid client_request_id"}, status_code=400)


def _pick_id(request: Request, payload: dict) -> tuple[str | None, JSONResponse | None]:
    seen: list[str] = []
    body_id = payload.get("client_request_id", None)
    if body_id is not None and str(body_id).strip():
        seen.append(str(body_id).strip())
    params = getattr(request, "query_params", None)
    query_id = None if params is None else params.get("client_request_id")
    if query_id is not None and str(query_id).strip():
        seen.append(str(query_id).strip())
    if not seen:
        return None, None
    if any(item != seen[0] for item in seen):
        return None, _invalid()
    if not _ID.fullmatch(seen[0]):
        return None, _invalid()
    return seen[0], None


def _digest(request: Request, payload: dict) -> str:
    clean = {key: value for key, value in payload.items() if key != "client_request_id"}
    params = getattr(request, "query_params", None)
    if params is None:
        query = []
    else:
        query = [
            (key, value)
            for key, value in params.multi_items()
            if key != "client_request_id"
        ]
    query.sort()
    url = getattr(request, "url", None)
    blob = {
        "method": str(getattr(request, "method", "POST") or "POST").upper(),
        "path": "" if url is None else str(getattr(url, "path", "") or ""),
        "query": query,
        "body": clean,
    }
    raw = json.dumps(blob, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _replay(status: int, body: Any) -> JSONResponse:
    return JSONResponse(body, status_code=status)


@dataclass
class Decision:
    response: JSONResponse | None = None
    key: str | None = None
    digest: str = ""
    store: IdempotencyStore | None = None
    lock: asyncio.Lock | None = None
    stored: bool = False

    def finish(self, response: JSONResponse) -> JSONResponse:
        if self.store is not None and self.key and not self.stored:
            raw = response.body
            if isinstance(raw, memoryview):
                raw = raw.tobytes()
            parsed = json.loads(bytes(raw).decode() or "null")
            self.store.put(self.key, self.digest, response.status_code, parsed)
            self.stored = True
            if self.lock is not None and self.lock.locked():
                self.lock.release()
        return response


@asynccontextmanager
async def idempotent(request: Request, payload: dict) -> Iterator[Decision]:
    """Hold the id lock until the first response is stored.

    A replay or a conflict is ``decision.response`` and does not hold the lock.
    No ``client_request_id`` yields a no-op decision.
    """
    key, err = _pick_id(request, payload)
    if err is not None:
        yield Decision(response=err)
        return
    if key is None:
        yield Decision()
        return
    store = get_store(request.app)
    digest = _digest(request, payload)
    lock = store.lock_for(key)
    await lock.acquire()
    found = store.get(key)
    if found is not None:
        if lock.locked():
            lock.release()
        previous, status, body = found
        if previous == digest:
            yield Decision(response=_replay(status, body))
            return
        yield Decision(response=JSONResponse(
            {"error": "client_request_id reused with a different payload"},
            status_code=409,
        ))
        return
    decision = Decision(key=key, digest=digest, store=store, lock=lock)
    try:
        yield decision
    finally:
        if decision.lock is not None and decision.lock.locked():
            decision.lock.release()
