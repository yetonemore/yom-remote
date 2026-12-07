"""Bounded, rate-limited native stdout/stderr tail."""

from __future__ import annotations

import time
from collections import deque

from agent_bridge.runtime.sanitize import sanitize_native_text

DEFAULT_MAX_LINES = 40
DEFAULT_MAX_CHARS = 8000
# Coalesce bursts: keep at most this many accepted lines per window.
DEFAULT_RATE_LINES = 12
DEFAULT_RATE_WINDOW_S = 1.0


class BoundedNativeTail:
    """Server-sanitized diagnostic tail. Never a control-plane input."""

    def __init__(
        self,
        *,
        max_lines: int = DEFAULT_MAX_LINES,
        max_chars: int = DEFAULT_MAX_CHARS,
        max_line_len: int = 320,
        rate_lines: int = DEFAULT_RATE_LINES,
        rate_window_s: float = DEFAULT_RATE_WINDOW_S,
        extra_patterns: list[str] | None = None,
    ) -> None:
        self.max_lines = max_lines
        self.max_chars = max_chars
        self.max_line_len = max_line_len
        self.rate_lines = rate_lines
        self.rate_window_s = rate_window_s
        self.extra_patterns = extra_patterns
        self._lines: deque[str] = deque()
        self._chars = 0  # running total incl. per-line newline — O(1) trim
        self._dropped = 0
        self._window_start = 0.0
        self._window_count = 0
        self._coalesced = 0

    def append(self, text: str, stream: str = "stdout") -> str | None:
        """Accept a raw chunk. Returns the stored line, or None if dropped."""
        cleaned = sanitize_native_text(
            text, max_line=self.max_line_len, extra_patterns=self.extra_patterns
        ).strip("\n")
        if not cleaned.strip():
            return None
        prefix = "err " if stream == "stderr" else ""
        # Multi-line chunks become individual lines.
        kept: str | None = None
        for raw_line in cleaned.split("\n"):
            line = (prefix + raw_line).rstrip()
            if not line:
                continue
            if not self._admit():
                self._dropped += 1
                self._coalesced += 1
                continue
            self._lines.append(line)
            self._chars += len(line) + 1
            kept = line
            self._trim()
        return kept

    def _admit(self) -> bool:
        now = time.monotonic()
        if now - self._window_start >= self.rate_window_s:
            self._window_start = now
            self._window_count = 0
        if self._window_count >= self.rate_lines:
            return False
        self._window_count += 1
        return True

    def _trim(self) -> None:
        while len(self._lines) > self.max_lines:
            self._chars -= len(self._lines.popleft()) + 1
            self._dropped += 1
        while self._chars > self.max_chars and self._lines:
            self._chars -= len(self._lines.popleft()) + 1
            self._dropped += 1

    def lines(self) -> list[str]:
        return list(self._lines)

    def text(self) -> str:
        return "\n".join(self._lines)

    @property
    def dropped(self) -> int:
        return self._dropped

    def as_dict(self) -> dict:
        return {
            "lines": self.lines(),
            "dropped": self._dropped,
            "truncated": self._dropped > 0,
        }
