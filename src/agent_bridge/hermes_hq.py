"""Loopback-only Hermes HQ client (kanban plugin REST). Never iframe the dashboard."""

from __future__ import annotations

import json
import re
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlparse
from urllib.request import Request, urlopen

LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
DEFAULT_BASE = "http://127.0.0.1:9119"
_TASK_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")

Opener = Callable[[str, str, dict[str, str]], tuple[int, Any]]


class HermesHqError(Exception):
    """HQ URL or transport problem. ``available`` is False when the dashboard is not usable."""

    def __init__(self, message: str, *, available: bool = False):
        super().__init__(message)
        self.available = available


def assert_loopback_base(url: str) -> str:
    """Require http(s) to 127.0.0.1 / localhost / ::1. Phone never talks to Hermes directly."""
    raw = (url or "").strip()
    if not raw:
        raise HermesHqError("Hermes HQ base URL is empty")
    parsed = urlparse(raw)
    if parsed.scheme not in ("http", "https"):
        raise HermesHqError("Hermes HQ URL must be http(s) loopback")
    host = (parsed.hostname or "").lower()
    if host not in LOOPBACK_HOSTS:
        raise HermesHqError("Hermes HQ URL must be loopback")
    if parsed.username or parsed.password:
        raise HermesHqError("Hermes HQ URL must not carry credentials")
    netloc = parsed.netloc
    return f"{parsed.scheme}://{netloc}".rstrip("/")


def _task_card(raw: dict, fallback_status: str = "") -> dict[str, str]:
    tid = str(raw.get("id") or "").strip()
    return {
        "id": tid,
        "title": str(raw.get("title") or tid),
        "status": str(raw.get("status") or fallback_status),
        "assignee": str(raw.get("assignee") or ""),
        "description": str(
            raw.get("description") or raw.get("body") or raw.get("latest_summary") or ""
        ),
    }


class HermesHqClient:
    """Read-only kanban list/card against the loopback dashboard plugin API."""

    def __init__(
        self,
        base_url: str = DEFAULT_BASE,
        token: str = "",
        opener: Opener | None = None,
        timeout: float = 5.0,
    ):
        self.base_url = assert_loopback_base(base_url)
        self.token = token or ""
        self._opener = opener
        self.timeout = timeout

    def list_board(self, board: str | None = None) -> dict[str, Any]:
        try:
            status, data = self._get(
                "/api/plugins/kanban/board",
                {"board": board} if board else None,
            )
        except HermesHqError as exc:
            return {
                "ok": False,
                "available": False,
                "columns": [],
                "error": str(exc) if str(exc) else "dashboard unavailable",
            }
        if status != 200 or not isinstance(data, dict):
            return {
                "ok": False,
                "available": False,
                "columns": [],
                "error": "dashboard unavailable",
            }
        columns: list[dict[str, Any]] = []
        for col in data.get("columns") or []:
            if not isinstance(col, dict):
                continue
            name = str(col.get("name") or "")
            tasks = [
                _task_card(t, name)
                for t in (col.get("tasks") or [])
                if isinstance(t, dict) and t.get("id")
            ]
            columns.append({"name": name, "tasks": tasks})
        return {"ok": True, "available": True, "columns": columns, "error": ""}

    def get_task(self, task_id: str, board: str | None = None) -> dict[str, Any]:
        tid = (task_id or "").strip()
        if not _TASK_ID_RE.match(tid):
            return {
                "ok": False,
                "available": True,
                "task": None,
                "comments": [],
                "error": "invalid task id",
            }
        try:
            status, data = self._get(
                f"/api/plugins/kanban/tasks/{quote(tid, safe='')}",
                {"board": board} if board else None,
            )
        except HermesHqError as exc:
            return {
                "ok": False,
                "available": False,
                "task": None,
                "comments": [],
                "error": str(exc) if str(exc) else "dashboard unavailable",
            }
        if status == 404:
            return {
                "ok": False,
                "available": True,
                "task": None,
                "comments": [],
                "error": "task not found",
            }
        if status != 200 or not isinstance(data, dict):
            return {
                "ok": False,
                "available": False,
                "task": None,
                "comments": [],
                "error": "dashboard unavailable",
            }
        raw_task = data.get("task")
        if not isinstance(raw_task, dict):
            raw_task = {}
        comments = []
        for c in data.get("comments") or []:
            if isinstance(c, dict):
                comments.append({
                    "author": str(c.get("author") or ""),
                    "body": str(c.get("body") or c.get("text") or ""),
                })
        return {
            "ok": True,
            "available": True,
            "task": _task_card(raw_task),
            "comments": comments,
            "error": "",
        }

    def get_seats(self) -> tuple[int, Any]:
        return self._get("/api/v1/hq/seats", None)

    def get_room(self, since: str | None = None) -> tuple[int, Any]:
        params = {"since": since.strip()} if since and since.strip() else None
        return self._get("/api/v1/hq/room", params)

    def post_room(self, payload: dict) -> tuple[int, Any]:
        return self._post("/api/v1/hq/room", payload)

    def open_room_events(self):
        url = self.base_url + "/api/v1/hq/room/events"
        headers = {"Accept": "text/event-stream"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        if self._opener is not None:
            try:
                res = self._opener("GET", url, headers)
                if isinstance(res, tuple):
                    status, body = res
                    if status != 200:
                        raise HermesHqError(f"upstream returned {status}")
                    def gen():
                        if hasattr(body, "__iter__"):
                            for chunk in body:
                                yield chunk if isinstance(chunk, bytes) else str(chunk).encode("utf-8")
                        else:
                            yield str(body).encode("utf-8")
                    return gen()
            except URLError as exc:
                raise HermesHqError("dashboard unavailable") from exc
        req = Request(url, headers=headers, method="GET")
        try:
            resp = urlopen(req, timeout=30.0)
        except (URLError, TimeoutError, OSError) as exc:
            raise HermesHqError("dashboard unavailable") from exc

        def gen():
            try:
                while True:
                    # read() blocks until 1024 bytes or EOF, so a short SSE
                    # event never reaches the phone and the 5s poll never starts.
                    chunk = resp.read1(1024)
                    if not chunk:
                        break
                    yield chunk
            finally:
                resp.close()

        return gen()

    def stream_room_events(self):
        return self.open_room_events()

    def _post(self, path: str, payload: dict | None) -> tuple[int, Any]:
        url = self.base_url + path
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
        }
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        data = json.dumps(payload or {}).encode("utf-8")
        if self._opener is not None:
            try:
                import inspect
                sig = inspect.signature(self._opener)
                if len(sig.parameters) >= 4:
                    return self._opener("POST", url, headers, data)
                return self._opener("POST", url, headers)
            except URLError as exc:
                raise HermesHqError("dashboard unavailable") from exc
        req = Request(url, data=data, headers=headers, method="POST")
        try:
            with urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                status = getattr(resp, "status", 200)
                try:
                    return status, json.loads(raw) if raw else {}
                except json.JSONDecodeError as exc:
                    raise HermesHqError("dashboard unavailable") from exc
        except HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace") if exc.fp else ""
            try:
                payload_out = json.loads(body) if body else {}
            except json.JSONDecodeError:
                payload_out = {}
            return int(exc.code), payload_out
        except (URLError, TimeoutError, OSError) as exc:
            raise HermesHqError("dashboard unavailable") from exc

    def _get(self, path: str, params: dict | None) -> tuple[int, Any]:
        url = self.base_url + path
        if params:
            q = urlencode({k: v for k, v in params.items() if v})
            if q:
                url = f"{url}?{q}"
        headers = {"Accept": "application/json"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        if self._opener is not None:
            try:
                return self._opener("GET", url, headers)
            except URLError as exc:
                raise HermesHqError("dashboard unavailable") from exc
        req = Request(url, headers=headers, method="GET")
        try:
            with urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                status = getattr(resp, "status", 200)
                try:
                    return status, json.loads(raw) if raw else {}
                except json.JSONDecodeError as exc:
                    raise HermesHqError("dashboard unavailable") from exc
        except HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace") if exc.fp else ""
            try:
                payload = json.loads(body) if body else {}
            except json.JSONDecodeError:
                payload = {}
            return int(exc.code), payload
        except (URLError, TimeoutError, OSError) as exc:
            raise HermesHqError("dashboard unavailable") from exc
