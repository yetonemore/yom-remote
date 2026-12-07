"""BL-087 action repetition detection for ACP tool events.

The breaker must identify an *action*, not merely a provider display title.
Real Grok sessions legitimately issue many consecutive ``read_file`` calls,
and progress for one long call can arrive as many ``tool_call_update`` events.

Only new tool-call events increment the action streak.  Updates are evidence:
duplicate updates are ignored, while previously unseen output for the current
action resets the no-progress streak.  Signatures are bounded hashes of
secret-redacted, normalized arguments so detector state cannot become a
secondary secret store.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import deque
from dataclasses import dataclass, field
from typing import Any

from agent_bridge.runtime.sanitize import sanitize_line

REPEAT_ACTION_STREAK = 6
REPETITION_ERROR = (
    "Agent stuck in a repetition loop — turn cancelled. "
    "Try again or start a new chat."
)

_TOOL_START = frozenset({"tool_call", "agent_tool_call"})
_TOOL_UPDATE = frozenset({"tool_call_update", "tool_call_delta_chunk"})
_COSMETIC_ARG_KEYS = frozenset(
    {
        "description", "display_name", "displayname", "label", "title",
        # Grok's web-search start carries only these, never the query.
        "backend", "variant",
    }
)
_SECRET_KEY_RE = re.compile(
    r"(?i)(?:api[_-]?key|authorization|bearer|password|passwd|secret|token)"
)
_SEEN_CALL_LIMIT = 128
_SEEN_PROGRESS_LIMIT = 128
_COLLECTION_LIMIT = 64
_STRING_LIMIT = 4096


class ActionRepetitionLoop(Exception):
    """A no-progress sequence repeated the same meaningful action."""


@dataclass
class ActionLoopDetector:
    """Bounded, progress-aware detector for normalized ACP tool actions."""

    repeat_streak: int = REPEAT_ACTION_STREAK
    _last_action: str = ""
    _action_streak: int = 0
    _seen_call_ids: set[str] = field(default_factory=set)
    _call_order: deque[str] = field(default_factory=deque)
    _call_actions: dict[str, str] = field(default_factory=dict)
    _seen_progress: set[str] = field(default_factory=set)
    _progress_order: deque[str] = field(default_factory=deque)

    def reset(self) -> None:
        self._last_action = ""
        self._action_streak = 0
        self._seen_call_ids.clear()
        self._call_order.clear()
        self._call_actions.clear()
        self._seen_progress.clear()
        self._progress_order.clear()

    def observe(self, update: dict[str, Any]) -> None:
        """Observe one ACP update, raising only on a genuine action streak."""
        if not isinstance(update, dict):
            return
        kind = str(update.get("sessionUpdate") or update.get("kind") or "")
        if kind in _TOOL_START:
            self._observe_start(update)
        elif kind in _TOOL_UPDATE:
            self._observe_update(update)

    def _observe_start(self, update: dict[str, Any]) -> None:
        call_id = _call_id(update)
        if call_id and call_id in self._seen_call_ids:
            # Provider replay/duplicate for one invocation, not a new action.
            self._observe_update(update)
            return

        action = action_signature(update)
        if not action:
            # A generic title without arguments is the old false-positive
            # heuristic.  Grok web-search starts land here too: the action
            # (query, url, or pattern) arrives on the tool_call_update.
            return

        if call_id:
            self._remember_call(call_id, action)
        self._count_action(action)

    def _count_action(self, action: str) -> None:
        if action == self._last_action:
            self._action_streak += 1
        else:
            self._last_action = action
            self._action_streak = 1
            self._seen_progress.clear()
            self._progress_order.clear()
        if self._action_streak >= self.repeat_streak:
            raise ActionRepetitionLoop(REPETITION_ERROR)

    def _observe_update(self, update: dict[str, Any]) -> None:
        call_id = _call_id(update)
        known = self._call_actions.get(call_id, "") if call_id else ""
        if not known:
            action = action_signature(update)
            if call_id and action:
                # The start had no identity. Count the revealed query once.
                # New sources still reset the streak below.
                self._remember_call(call_id, action)
                self._count_revealed(action, update)
                return
            if not action or action != self._last_action:
                return
            self._note_progress(update)
            return
        if known != self._last_action:
            return
        self._note_progress(update)

    def _count_revealed(self, action: str, update: dict[str, Any]) -> None:
        progress = progress_signature(update)
        if action != self._last_action:
            self._last_action = action
            self._action_streak = 1
            self._seen_progress.clear()
            self._progress_order.clear()
            if progress:
                self._remember_progress(progress)
            return
        if progress and progress not in self._seen_progress:
            self._remember_progress(progress)
            self._action_streak = 1
            return
        self._action_streak += 1
        if self._action_streak >= self.repeat_streak:
            raise ActionRepetitionLoop(REPETITION_ERROR)

    def _note_progress(self, update: dict[str, Any]) -> None:
        progress = progress_signature(update)
        if not progress or progress in self._seen_progress:
            return
        self._remember_progress(progress)
        # Previously unseen output/bytes/content is real advancement.  Keep a
        # conservative count of one current action, not a title-only streak.
        self._action_streak = 1

    def _remember_call(self, call_id: str, action: str) -> None:
        if call_id in self._seen_call_ids:
            return
        if len(self._call_order) >= _SEEN_CALL_LIMIT:
            old = self._call_order.popleft()
            self._seen_call_ids.discard(old)
            self._call_actions.pop(old, None)
        self._call_order.append(call_id)
        self._seen_call_ids.add(call_id)
        self._call_actions[call_id] = action

    def _remember_progress(self, progress: str) -> None:
        if len(self._progress_order) >= _SEEN_PROGRESS_LIMIT:
            old = self._progress_order.popleft()
            self._seen_progress.discard(old)
        self._progress_order.append(progress)
        self._seen_progress.add(progress)


def action_signature(update: dict[str, Any]) -> str:
    """Return ``tool + digest(normalized args/target)`` or ``""``.

    The digest prevents even redacted argument text from being copied into
    exception messages, logs, durable events, or UI payloads.
    """
    tool = _tool_name(update)
    body = _action_body(update)
    if not tool or body is None:
        return ""
    if _body_is_truncated(body):
        # Hermes ACP titles/targets often truncate at ~80 chars
        # (`…Projects\…`). Different files then hash as one
        # action and a real multi-file write is killed as a "loop".
        return ""
    encoded = json.dumps(body, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(encoded.encode("utf-8", errors="replace")).hexdigest()
    return f"{tool}:{digest[:24]}"


def progress_signature(update: dict[str, Any]) -> str:
    """Hash meaningful output evidence; status/title changes do not qualify."""
    evidence: dict[str, Any] = {}
    for key in ("content", "delta", "locations", "result"):
        value = update.get(key)
        if _has_evidence(value):
            evidence[key] = value

    raw = update.get("rawOutput") or update.get("raw_output")
    if isinstance(raw, dict):
        selected: dict[str, Any] = {}
        for key in (
            "output", "output_for_prompt", "stdout", "stderr", "result",
            "total_bytes", "exit_code", "signal", "timed_out", "truncated",
            # Grok puts the web-search query and sources here, not in rawInput.
            "action",
        ):
            value = raw.get(key)
            if _has_evidence(value):
                selected[key] = value
        if selected:
            evidence["raw_output"] = selected
    elif _has_evidence(raw):
        evidence["raw_output"] = raw

    if not evidence:
        return ""
    normalized = _normalize(evidence)
    encoded = json.dumps(normalized, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8", errors="replace")).hexdigest()[:24]


def _call_id(update: dict[str, Any]) -> str:
    return sanitize_line(
        str(update.get("toolCallId") or update.get("tool_call_id") or ""),
        max_len=128,
    )


def _tool_name(update: dict[str, Any]) -> str:
    meta = update.get("_meta")
    if isinstance(meta, dict):
        provider = meta.get("x.ai/tool")
        if isinstance(provider, dict) and provider.get("name"):
            return sanitize_line(str(provider["name"]), max_len=120).lower()
    for key in ("toolName", "tool_name", "name", "tool"):
        value = update.get(key)
        if value:
            return sanitize_line(str(value), max_len=120).lower()
    title = sanitize_line(str(update.get("title") or ""), max_len=240)
    if not title:
        return ""
    if ":" in title:
        title = title.split(":", 1)[0]
    elif "`" in title:
        title = title.split("`", 1)[0]
    return title.strip().lower()


def _action_body(update: dict[str, Any]) -> Any | None:
    for key in ("rawInput", "raw_input", "input", "args", "arguments", "parameters"):
        value = update.get(key)
        if _has_evidence(value):
            normalized = _normalize(value)
            if _has_evidence(normalized):
                return normalized

    revealed = _output_query(update)
    if revealed is not None:
        return revealed

    # Some ACP implementations put the meaningful target directly on the
    # event instead of in rawInput.
    direct: dict[str, Any] = {}
    for key in (
        "command", "path", "file_path", "target_file", "query", "pattern",
        "url", "target",
    ):
        value = update.get(key)
        if _has_evidence(value):
            direct[key] = value
    if direct:
        return _normalize(direct)

    # Last-resort only when the title itself visibly contains a *full* target.
    title = sanitize_line(str(update.get("title") or ""), max_len=4096)
    if ":" in title:
        target = title.split(":", 1)[1].strip()
        if target and not _looks_truncated(target):
            return {"target": target}
        return None
    if "`" in title:
        parts = title.split("`")
        if len(parts) >= 3 and parts[1].strip():
            return {"target": parts[1].strip()}
    return None


def _output_query(update: dict[str, Any]) -> Any | None:
    """Normalised ``rawOutput.action`` when the start carried no arguments.

    Grok completions put ``type`` plus ``query``, ``url``, and ``pattern``
    here, and ``open_page`` / ``find_in_page`` have no ``query``. Cosmetic
    keys are dropped by ``_normalize``. ``progress_signature`` hashes the
    same action, so a new url, pattern, or source list resets the streak.
    """
    raw = update.get("rawOutput") or update.get("raw_output")
    if not isinstance(raw, dict):
        return None
    action = raw.get("action")
    if not isinstance(action, dict):
        return None
    normalized = _normalize(action)
    if not _has_evidence(normalized):
        return None
    return normalized


def _normalize(value: Any, *, key: str = "") -> Any:
    if key and _SECRET_KEY_RE.search(key):
        return "[redacted]"
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        items = sorted(value.items(), key=lambda item: str(item[0]))
        for raw_key, child in items[:_COLLECTION_LIMIT]:
            name = sanitize_line(str(raw_key), max_len=120)
            if not name or name.lower() in _COSMETIC_ARG_KEYS:
                continue
            out[name] = _normalize(child, key=name)
        return out
    if isinstance(value, (list, tuple)):
        return [_normalize(item) for item in value[:_COLLECTION_LIMIT]]
    if isinstance(value, str):
        return sanitize_line(value, max_len=_STRING_LIMIT)
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return sanitize_line(str(value), max_len=_STRING_LIMIT)


def _looks_truncated(value: str) -> bool:
    text = (value or "").strip()
    return text.endswith("...") or text.endswith("…")


def _body_is_truncated(body: Any) -> bool:
    if isinstance(body, str):
        return _looks_truncated(body)
    if isinstance(body, dict):
        strings = [v for v in body.values() if isinstance(v, str) and v.strip()]
        return bool(strings) and all(_looks_truncated(v) for v in strings)
    return False


def _has_evidence(value: Any) -> bool:
    if value is None or value is False or value == 0 or value == "":
        return False
    if isinstance(value, (list, tuple, dict, set)):
        return bool(value)
    return True
