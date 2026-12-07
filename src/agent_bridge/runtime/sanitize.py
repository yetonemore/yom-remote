"""Server-side native-output sanitation (never client-only)."""

from __future__ import annotations

import re

# CSI / OSC / charset / private-mode sequences. Applied before persistence.
_ANSI_RE = re.compile(
    r"\x1b(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\))"
)
_OSC_BEL_RE = re.compile(r"\x1b\][\s\S]*?(?:\x07|\x1b\\)")
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

# Obvious tokens / secrets. Conservative; configured extras may be appended.
# Value-only redaction: the key name survives so logs stay readable
# (``token=[redacted]``, not ``[redacted]``), and no trailing word is eaten.
_SECRET_RES = (
    re.compile(
        r"(?i)\b(api[_-]?key|token|secret|password|passwd|authorization)"
        r"(\s*[:=]\s*)\S+"
    ),
    re.compile(r"(?i)\b(bearer\s+)[A-Za-z0-9._\-+/=]{8,}"),
    re.compile(r"\b(?:sk-|rk-|xai-|ghp_|github_pat_|xox[baprs]-)[A-Za-z0-9_\-]{8,}"),
    # JWT-shaped tokens: three base64url segments separated by dots.
    re.compile(r"\beyJ[A-Za-z0-9_\-]{6,}\.[A-Za-z0-9_\-]{6,}\.[A-Za-z0-9_\-+/=]{4,}"),
    re.compile(r"\b[A-Za-z0-9._%+\-]{1,40}@[A-Za-z0-9.\-]{2,}\.[A-Za-z]{2,}\b"),
)


def _sub_credentials(text: str) -> str:
    # Bearer tokens first — otherwise the generic key=value form redacts the
    # word "Bearer" as the value and leaves the real token behind.
    text = _SECRET_RES[1].sub(r"\1[redacted]", text)
    # Key/value forms keep "key=" and redact only the value.
    text = _SECRET_RES[0].sub(r"\1\2[redacted]", text)
    for rx in _SECRET_RES[2:]:
        text = rx.sub("[redacted]", text)
    return text

_DEFAULT_MAX_LINE = 320


def strip_ansi(text: str) -> str:
    if not text:
        return ""
    text = _OSC_BEL_RE.sub("", text)
    text = _ANSI_RE.sub("", text)
    return text


def normalize_tui(text: str) -> str:
    """Collapse CR / backspace redraws into a last-writer-wins line."""
    if not text:
        return ""
    # CR often used to rewrite a status line — keep the last segment.
    if "\r" in text:
        text = text.replace("\r\n", "\n")
        parts = text.split("\r")
        rebuilt: list[str] = []
        for part in parts:
            if "\n" in part:
                head, *rest = part.split("\n")
                if rebuilt:
                    rebuilt[-1] = head
                else:
                    rebuilt.append(head)
                rebuilt.extend(rest)
            else:
                if rebuilt:
                    rebuilt[-1] = part
                else:
                    rebuilt.append(part)
        text = "\n".join(rebuilt)
    # Backspace: drop previous visible char.
    if "\b" in text:
        out: list[str] = []
        for ch in text:
            if ch == "\b":
                if out:
                    out.pop()
            else:
                out.append(ch)
        text = "".join(out)
    return text


def redact_credentials(text: str, extra_patterns: list[str] | None = None) -> str:
    if not text:
        return ""
    redacted = _sub_credentials(text)
    for raw in extra_patterns or ():
        try:
            redacted = re.compile(raw).sub("[redacted]", redacted)
        except re.error:
            continue
    return redacted


def sanitize_line(
    text: str,
    *,
    max_len: int = 240,
    extra_patterns: list[str] | None = None,
) -> str:
    """One concise, secret-free line for persisted summaries/targets (C7).

    Collapses whitespace, strips ANSI/control noise, redacts secrets and caps
    the length — adapter payloads never carry raw commands/headers further
    than this.
    """
    if not text:
        return ""
    cleaned = _CONTROL_RE.sub("", strip_ansi(str(text)))
    cleaned = " ".join(cleaned.split())
    cleaned = redact_credentials(cleaned, extra_patterns)
    if len(cleaned) > max_len:
        cleaned = cleaned[: max_len - 1] + "…"
    return cleaned


def sanitize_native_text(
    text: str,
    *,
    max_line: int = _DEFAULT_MAX_LINE,
    extra_patterns: list[str] | None = None,
) -> str:
    """Strip ANSI/TUI noise, redact secrets, cap line length.

    CR is a first-class line terminator here (C6): carriage-return-only
    progress streams become visible lines instead of one ever-growing buffer.
    """
    text = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    cleaned = redact_credentials(
        _CONTROL_RE.sub("", normalize_tui(strip_ansi(text))),
        extra_patterns,
    )
    # Preserve newlines; cap each visual line.
    lines = cleaned.replace("\r", "").split("\n")
    capped = []
    for line in lines:
        if len(line) > max_line:
            capped.append(line[: max_line - 1] + "…")
        else:
            capped.append(line)
    return "\n".join(capped)
