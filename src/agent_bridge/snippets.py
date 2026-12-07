"""Snippets — saved prompt templates and prompt bits (BL-055 / BL-164).

Stored as a small JSON file under the data dir.  Two kinds:
- **templates**: full prompts that replace the composer textarea.
- **bits**: reusable text fragments inserted at the cursor position.

The file is read/written synchronously (tiny file, single-user host)
behind ``asyncio.to_thread`` in the route handlers.

Writes are transactional: a lock serializes in-process readers/writers, the
payload is fsynced to a sibling temp file, then ``os.replace`` swaps it into
place so a crash cannot leave a truncated ``snippets.json``. Existing saved
rows keep their ids; update is in-place (never delete+recreate).

    Malformed schema (top-level not an object, a kind that is not a list, a row
    missing ``id``, wrong field types, or duplicate ids) raises ``ValueError``
    and leaves the file bytes unchanged.
Legacy rows without ``rev`` stay editable. Unknown top-level keys and extra
row fields are preserved when the rest of the file is valid.

Concurrency is in-process only (``threading.Lock`` + ``rev``). Two OS
processes writing the same file can still race; this host is a single-process
phone bridge. This is not multi-host storage.
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
import uuid
from pathlib import Path

SNIPPET_KINDS = {"templates", "bits"}


class SnippetConflict(Exception):
    """Optimistic-concurrency failure: the row changed since the client read it."""

    def __init__(self, current: dict):
        super().__init__("snippet was updated elsewhere")
        self.current = current


class SnippetStore:
    """JSON-backed snippet store with atomic replace + in-process lock."""

    def __init__(self, path: Path):
        self._path = Path(path)
        self._lock = threading.Lock()

    # ---- sync I/O (called via to_thread) ----

    def _empty(self) -> dict:
        return {"templates": [], "bits": []}

    def _normalize_entry(self, entry: object, *, kind: str, index: int) -> dict:
        if not isinstance(entry, dict) or not isinstance(entry.get("id"), str) or not entry.get("id"):
            raise ValueError(
                f"snippets.json {kind}[{index}] is malformed "
                "(each row needs a non-empty string id) — file left untouched"
            )
        text = entry.get("text", "")
        if not isinstance(text, str):
            raise ValueError(
                f"snippets.json {kind}[{index}] has a non-string text — file left untouched"
            )
        name = entry.get("name", "")
        if not isinstance(name, str):
            raise ValueError(
                f"snippets.json {kind}[{index}] has a non-string name — file left untouched"
            )
        rev = entry.get("rev", 0)
        if isinstance(rev, bool) or not isinstance(rev, int) or rev < 0:
            raise ValueError(
                f"snippets.json {kind}[{index}] has an invalid rev — file left untouched"
            )
        # Preserve unknown keys (future fields) but keep the contract keys.
        out = dict(entry)
        out["id"] = entry["id"]
        out["name"] = name
        out["text"] = text
        out["rev"] = rev
        return out

    def _normalize(self, data: object) -> dict:
        if not isinstance(data, dict):
            raise ValueError(
                "snippets.json must be a JSON object with templates and bits "
                "lists — file left untouched"
            )
        # Keep unknown top-level metadata (not the two kind lists).
        out = {key: value for key, value in data.items() if key not in SNIPPET_KINDS}
        for kind in SNIPPET_KINDS:
            if kind not in data:
                out[kind] = []
                continue
            rows = data[kind]
            if not isinstance(rows, list):
                raise ValueError(
                    f"snippets.json {kind} must be a list — file left untouched"
                )
            cleaned = []
            seen_ids = set()
            for index, row in enumerate(rows):
                normalized = self._normalize_entry(row, kind=kind, index=index)
                if normalized["id"] in seen_ids:
                    raise ValueError(
                        f"snippets.json {kind}[{index}] repeats id {normalized['id']!r} "
                        "— file left untouched"
                    )
                seen_ids.add(normalized["id"])
                cleaned.append(normalized)
            out[kind] = cleaned
        return out

    def _read_unlocked(self) -> dict:
        if not self._path.exists():
            return self._empty()
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise ValueError(
                "snippets.json is not valid JSON — file left untouched"
            ) from exc
        except OSError as exc:
            raise ValueError(f"could not read snippets: {exc}") from exc
        return self._normalize(raw)

    def _write_unlocked(self, data: dict) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(self._normalize(data), indent=2, ensure_ascii=False)
        fd, tmp_name = tempfile.mkstemp(
            prefix=self._path.name + ".",
            suffix=".tmp",
            dir=str(self._path.parent),
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, self._path)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    # ---- public API ----

    def list_all(self) -> dict:
        with self._lock:
            return self._read_unlocked()

    def add(self, kind: str, name: str, text: str) -> dict:
        if kind not in SNIPPET_KINDS:
            raise ValueError(f"unknown snippet kind: {kind}")
        if not text.strip():
            raise ValueError("snippet text must not be empty")
        with self._lock:
            data = self._read_unlocked()
            entry = {
                "id": uuid.uuid4().hex[:8],
                "name": name.strip()[:80],
                "text": text.strip(),
                "rev": 1,
            }
            data[kind].append(entry)
            self._write_unlocked(data)
            return dict(entry)

    def update(
        self,
        kind: str,
        snippet_id: str,
        name: str,
        text: str,
        expected_rev: int | None = None,
    ) -> dict:
        """In-place edit. ``expected_rev`` is the rev the client last saw.

        Mismatch raises ``SnippetConflict`` with the current row (409 at the
        HTTP layer). Missing id raises ``KeyError``.
        """
        if kind not in SNIPPET_KINDS:
            raise ValueError(f"unknown snippet kind: {kind}")
        if not text.strip():
            raise ValueError("snippet text must not be empty")
        with self._lock:
            data = self._read_unlocked()
            rows = data[kind]
            idx = next((i for i, s in enumerate(rows) if s["id"] == snippet_id), -1)
            if idx < 0:
                raise KeyError(snippet_id)
            current = rows[idx]
            if expected_rev is not None and int(current.get("rev", 0)) != int(expected_rev):
                raise SnippetConflict(dict(current))
            updated = dict(current)
            updated["name"] = name.strip()[:80]
            updated["text"] = text.strip()
            updated["rev"] = int(current.get("rev", 0)) + 1
            rows[idx] = updated
            self._write_unlocked(data)
            return dict(updated)

    def delete(self, kind: str, snippet_id: str) -> bool:
        if kind not in SNIPPET_KINDS:
            raise ValueError(f"unknown snippet kind: {kind}")
        with self._lock:
            data = self._read_unlocked()
            before = len(data[kind])
            data[kind] = [s for s in data[kind] if s["id"] != snippet_id]
            if len(data[kind]) == before:
                return False
            self._write_unlocked(data)
            return True
