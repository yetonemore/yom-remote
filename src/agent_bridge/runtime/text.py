"""Visible-reply joining: keep token chunks glued, split tool/prefix utterances.

Port of the shipped BL-150 ACP join rules so headless stream-json and warm
ACP share one implementation. True token fragments stay concatenated.
"""

from __future__ import annotations


def looks_like_agent_prefix(text: str) -> bool:
    """True when a chunk starts a new visible agent line (``GRK:`` / ``CDX:``)."""
    i = 0
    n = len(text)
    while i < 5 and i < n and text[i].isascii() and text[i].isalpha() and text[i].isupper():
        i += 1
    return 2 <= i <= 5 and i < n and text[i] == ":"


def needs_reply_gap(previous: str, incoming: str, break_pending: bool) -> bool:
    """Paragraph-break between tool-separated utterances or glued prefixes."""
    if not previous or not incoming:
        return False
    if previous.endswith("\n\n"):
        return False
    if break_pending:
        return True
    return (not previous.endswith("\n")) and looks_like_agent_prefix(incoming)


def append_visible_text(
    parts: list[str], incoming: str, break_pending: bool = False
) -> str:
    """Append ``incoming`` with a paragraph gap when needed.

    Returns the fragment that should be SSE-streamed (gap + text).
    """
    if not incoming:
        return ""
    gap = ""
    if parts and needs_reply_gap(parts[-1], incoming, break_pending):
        prev = parts[-1]
        gap = "\n\n" if not prev.endswith("\n") else (
            "" if prev.endswith("\n\n") else "\n"
        )
        if gap:
            parts.append(gap)
    parts.append(incoming)
    return gap + incoming
