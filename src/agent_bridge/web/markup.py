"""Server-side bubble markup — markdown-lite, stdlib only (BL-028, BL-041).

Coding agents reply with fenced code blocks and inline code; a raw
`white-space: pre-wrap` wall is unreadable on a phone. We render a tiny,
safe subset ourselves instead of adding a markdown dependency:

* everything is HTML-escaped first — no raw HTML ever passes through
* a message that is one whole JSON object/array -> pretty-printed <pre>
* ```fences``` -> <pre><code>…</code></pre>
* `inline code` -> <code>…</code>
* [text](https://…) -> <a> (http/https only, new tab)
* **bold** / *italic* / ~~strike~~ -> <strong> / <em> / <del>
* line-start `# heading` -> <strong class="md-h">, `- ` / `* ` -> • bullet

Anything else stays literal text (the container is white-space: pre-wrap,
so newlines survive without block restructuring).
"""

from __future__ import annotations

import json
import re
import time
from datetime import datetime, timezone
from html import escape

from markupsafe import Markup

_FENCE_RE = re.compile(r"```[^\S\n]*(\w*)[^\S\n]*\n(.*?)(?:```|\Z)", re.DOTALL)
_INLINE_CODE_RE = re.compile(r"`([^`\n]+)`")
_BOLD_RE = re.compile(r"\*\*([^*\n]+)\*\*")
# Applied after escaping, so hrefs may contain &amp; — valid in attributes.
_LINK_RE = re.compile(r"\[([^\]\n]+)\]\((https?://[^\s)]+)\)")
# http(s), www., and host/path (github.com/org/repo) — not bare filenames.
_BARE_URL_RE = re.compile(
    r"(https?://[^\s<]+"
    r"|www\.[^\s<]+"
    r"|(?:[A-Za-z0-9-]+\.)+[A-Za-z]{2,}/[^\s<]+)"
)
_DATE_RE = re.compile(
    r"\b(\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2})?(?:Z|[+-]\d{2}:?\d{2})?)?)\b"
)
_FILE_RE = re.compile(
    r"(?<![\w.:])("
    r"(?:~/|\.\.?/)[^\s<]+"
    r"|/[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)+"
    r"|(?:\.[A-Za-z0-9_-]+/)+[^\s<]+"
    r"|[A-Za-z]:\\[^\s<]+"
    r"|[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+){1,}"
    r"|[A-Za-z0-9_.-]+\.(?:md|ps1|py|json|ya?ml|html?|css|js|ts|tsx|sh|txt|log|toml|ini|xml|svg|png|jpe?g|webp|cfg|conf)"
    r")"
)
# Post-bold pass: lone stars only, never mid-word (snake_case*ptr etc.).
_ITALIC_RE = re.compile(r"(?<![*\w])\*([^*\n]+)\*(?!\*)")
_STRIKE_RE = re.compile(r"~~([^~\n]+)~~")
_HEADING_RE = re.compile(r"^#{1,6}[ \t]+(.+?)[ \t]*#*$", re.MULTILINE)
_BULLET_RE = re.compile(r"^([ \t]*)[-*][ \t]+", re.MULTILINE)
# BL-052 fix: render markdown tables (| col | col |\n|---|---|\n| val | val |)
_TABLE_RE = re.compile(
    r"^(\|.+\|)[ \t]*\n(\|[ \t]*[-:]+[-| :]*\|)[ \t]*\n((?:\|.+\|[ \t]*\n?)*)",
    re.MULTILINE,
)
# ACP used to join each tool-loop "GRK: …" line onto the previous sentence.
# Render-time unglue so already-saved bubbles become readable without a DB rewrite.
_GLUED_AGENT_RE = re.compile(
    r"(?<=\S)(?<![A-Za-z0-9])("
    r"GRK|CLD|GPT|CDX|AG|QDR|GOOSE|GSE|GS|GMN|VSC|QWN|QDT|AGR|AGY"
    r"):"
)


def unglue_agent_lines(text: str) -> str:
    """Insert a paragraph break before a glued agent prefix (``status.GRK:``)."""
    if not text or ":" not in text:
        return text
    return _GLUED_AGENT_RE.sub(r"\n\n\1:", text)


def render_bubble(text: str) -> Markup:
    """Escape + render the markdown-lite subset. Returns markupsafe.Markup."""
    text = unglue_agent_lines(text)
    pretty = _whole_json(text)
    if pretty is not None:
        return Markup(_code_block(escape(pretty), "json", copy_source=pretty))
    parts: list[str] = []
    pos = 0
    for m in _FENCE_RE.finditer(text):
        parts.append(_inline(text[pos:m.start()]))
        lang = escape(m.group(1))
        raw = m.group(2)
        # One trailing line break is the closing-fence convention; extra
        # payload newlines stay so copy is exact. Honour CRLF from HTTP
        # loopback / Windows composers.
        if raw.endswith("\r\n"):
            raw = raw[:-2]
        elif raw.endswith("\n"):
            raw = raw[:-1]
        parts.append(_code_block(escape(raw), lang, copy_source=raw))
        pos = m.end()
    parts.append(_inline(text[pos:]))
    return Markup(_tighten_block_gaps("".join(parts)))


# bubble-content is white-space: pre-wrap, so a markdown blank line (\n\n)
# next to a block box paints as two or three empty lines. One blank line
# before the box and a single break after it match a normal paragraph gap.
_BLOCK_UNIT_RE = re.compile(
    r'<div class="code-block"[^>]*>.*?</div>'
    + "\x00"
    + r"PRE\d+"
    + "\x00"
    + r"</div>"
    + r'|<div class="md-table-wrap"><table class="md-table">.*?</table></div>',
    re.DOTALL,
)


def _tighten_block_gaps(html: str) -> str:
    """Collapse pre-wrap blank lines that sit against a code block or table."""
    pres: list[str] = []

    def _stash_pre(m: re.Match) -> str:
        pres.append(m.group(0))
        return f"\x00PRE{len(pres) - 1}\x00"

    html = re.sub(r"<pre\b[^>]*>.*?</pre>", _stash_pre, html, flags=re.DOTALL)
    matches = list(_BLOCK_UNIT_RE.finditer(html))
    if matches:
        out: list[str] = []
        pos = 0
        for m in matches:
            chunk = html[pos:m.start()].strip(" \t\n")
            if chunk:
                if out:
                    out.append("\n")
                out.append(chunk)
                out.append("\n\n")
            # Two blocks back to back: their own margins are the gap. Any
            # newline between them paints as extra empty lines under pre-wrap.
            out.append(m.group(0))
            pos = m.end()
        tail = html[pos:].strip(" \t\n")
        if tail:
            out.append("\n")
            out.append(tail)
        html = "".join(out)
    for i, pre in enumerate(pres):
        html = html.replace(f"\x00PRE{i}\x00", pre)
    return html


def _code_block(
    escaped_code: str, lang: str = "", *, copy_source: str | None = None
) -> str:
    """Fenced/JSON block with an accessible per-block copy control (BL-170).

    Visual wrap is CSS-only. Clipboard uses ``data-copy-source`` (JSON) so
    trailing newlines and indentation match the original payload.
    """
    cls = f' class="lang-{lang}"' if lang else ""
    source = copy_source if copy_source is not None else escaped_code
    attr = escape(json.dumps(source), quote=True)
    lang_html = (
        f'<span class="code-block-lang">{lang}</span>' if lang else "<span></span>"
    )
    return (
        f'<div class="code-block" data-copy-source="{attr}">'
        '<div class="code-block-bar">'
        f"{lang_html}"
        '<button type="button" class="btn-copy-block" title="Copy this block" '
        'aria-label="Copy code block" onclick="copyCodeBlock(this)">'
        '<svg class="icon" width="16" height="16" aria-hidden="true">'
        '<use href="#icon-clipboard"/></svg></button>'
        "</div>"
        f"<pre><code{cls}>{_BARE_URL_RE.sub(_wrap_bare_url, escaped_code)}</code></pre>"
        "</div>"
    )


def _whole_json(text: str) -> str | None:
    """Pretty-print when the whole message is one JSON object/array (BL-041)."""
    stripped = text.strip()
    if stripped[:1] not in "{[" or len(stripped) < 3:
        return None
    try:
        data = json.loads(stripped)
    except ValueError:
        return None
    if not isinstance(data, (dict, list)):
        return None
    return json.dumps(data, indent=2, ensure_ascii=False)


def _wrap_bare_url_str(url: str) -> str:
    trail = ""
    while url and url[-1] in ".,;:)]":
        trail = url[-1] + trail
        url = url[:-1]
    if not url:
        return url
    href = url
    lower = href.lower()
    if lower.startswith("www."):
        href = "https://" + href
    elif not lower.startswith("http://") and not lower.startswith("https://"):
        href = "https://" + href
    return (
        f'<a class="chat-link" href="{href}" target="_blank" '
        f'rel="noopener noreferrer">{url}</a>{trail}'
    )


def _wrap_bare_url(m: re.Match) -> str:
    wrapped = _wrap_bare_url_str(m.group(1))
    return wrapped if wrapped else m.group(0)


def _inline(chunk: str) -> str:
    out = escape(chunk)
    # CLD audit §2.8: extract inline-code spans BEFORE other passes so that
    # link/bold/italic/strike regexes never scan inside <code>. Placeholder
    # tokens are unique enough to never collide with escaped content.
    code_spans: list[str] = []

    def _stash_code(m: re.Match) -> str:
        inner = m.group(1)
        if inner.startswith("http://") or inner.startswith("https://") or inner.startswith("www."):
            code_spans.append(_wrap_bare_url_str(inner))
        else:
            code_spans.append(f"<code>{inner}</code>")
        return f"\x00CODE{len(code_spans) - 1}\x00"

    out = _INLINE_CODE_RE.sub(_stash_code, out)
    # BL-052 fix: render tables before other inline passes
    out = _TABLE_RE.sub(_render_table, out)
    out = _LINK_RE.sub(
        r'<a class="chat-link" href="\2" target="_blank" rel="noopener noreferrer">\1</a>',
        out,
    )
    tagged: list[str] = []

    def _stash_tag(m: re.Match) -> str:
        tagged.append(m.group(0))
        return f"\x00TAG{len(tagged) - 1}\x00"

    out = re.sub(r"<a\b[^>]*>.*?</a>", _stash_tag, out)
    out = _BARE_URL_RE.sub(_wrap_bare_url, out)
    out = re.sub(r"<a\b[^>]*>.*?</a>", _stash_tag, out)
    out = _FILE_RE.sub(r'<span class="chat-file">\1</span>', out)
    out = _DATE_RE.sub(r'<span class="chat-date">\1</span>', out)
    for i, tag in enumerate(tagged):
        out = out.replace(f"\x00TAG{i}\x00", tag)
    out = _BOLD_RE.sub(r"<strong>\1</strong>", out)
    # Bullets before italics — a line-start `* item` is a list, not emphasis.
    out = _BULLET_RE.sub("\\1\u2022 ", out)
    out = _ITALIC_RE.sub(r"<em>\1</em>", out)
    out = _STRIKE_RE.sub(r"<del>\1</del>", out)
    out = _HEADING_RE.sub(r'<strong class="md-h">\1</strong>', out)
    # Restore code spans.
    for i, span in enumerate(code_spans):
        out = out.replace(f"\x00CODE{i}\x00", span)
    return out


def _render_table(m: re.Match) -> str:
    """Render a markdown table to HTML (BL-056: CSS classes, not inline styles)."""
    header_row = m.group(1)
    # separator_row = m.group(2)  # not used, just validates
    body_rows = m.group(3).strip().split("\n") if m.group(3).strip() else []

    def parse_row(line: str) -> list[str]:
        cells = [c.strip() for c in line.strip("|").split("|")]
        return cells

    headers = parse_row(header_row)
    html = '<div class="md-table-wrap"><table class="md-table">'
    html += "<thead><tr>"
    for h in headers:
        html += f'<th class="md-th">{h}</th>'
    html += "</tr></thead><tbody>"
    for row in body_rows:
        if not row.strip():
            continue
        cells = parse_row(row)
        html += "<tr>"
        for c in cells:
            html += f'<td class="md-td">{c}</td>'
        html += "</tr>"
    html += "</tbody></table></div>"
    return html


def relative_time(iso: str) -> str:
    """'2026-07-29T03:29:02Z' -> 'just now' / '5m ago' / '3h ago' / '2d ago'."""
    if not iso:
        return ""
    try:
        then = datetime.strptime(iso[:19], "%Y-%m-%dT%H:%M:%S").replace(
            tzinfo=timezone.utc
        )
    except ValueError:
        return iso
    delta = (datetime.now(timezone.utc) - then).total_seconds()
    if delta < 0:
        delta = 0
    if delta < 60:
        return "just now"
    if delta < 3600:
        return f"{int(delta // 60)}m ago"
    if delta < 86400:
        return f"{int(delta // 3600)}h ago"
    if delta < 86400 * 7:
        return f"{int(delta // 86400)}d ago"
    return then.strftime("%d %b")


def _compact_tokens(n: int) -> str:
    """20324 -> '20.3k' — phone-friendly, no wall of digits."""
    if n >= 1000:
        value = f"{n / 1000:.1f}".rstrip("0").rstrip(".")
        return f"{value}k"
    return str(n)


def _short_model_name(mid: str) -> str:
    """Compact helper-suffix label. Primary ``model_id`` stays full (BL-099).

    ``claude-sonnet-5`` → ``sonnet-5``;
    ``claude-sonnet-4-20250514`` → ``sonnet-4``;
    ``claude-opus-5-5[1m]`` → ``opus-5-5``;
    ``grok-4.5`` stays ``grok-4.5``.
    """
    name = mid.strip()
    bracket = name.find("[")
    if bracket >= 0:
        name = name[:bracket]
    if len(name) > 9 and name[-9] == "-" and name[-8:].isdigit():
        name = name[:-9]
    if name.startswith("claude-"):
        name = name[7:]
    return name


def context_fill_view(data: dict) -> dict:
    """Context-fullness numbers behind the bubble's ``N% ctx`` / ``ctx n/a``.

    ``fill_pct`` is null when the window is unknown or the ratio would pass
    100%. ``over_capacity`` is that second case (BL-120): the UI prints
    ``ctx n/a`` and does not invent a rescaled percent.
    """
    used = (
        int(data.get("input_tokens") or 0)
        + int(data.get("cache_read_tokens") or 0)
        + int(data.get("cache_creation_tokens") or 0)
    )
    context = int(data.get("context_tokens") or 0)
    # Last model call of the turn = real context fill (see extract_usage).
    # Older rows lack it and keep the cumulative fallback below.
    fill = int(data.get("context_used_tokens") or 0)
    pct = None
    over = False
    if context > 0 and fill > 0:
        raw = round(100 * fill / context)
        if raw <= 100:
            pct = raw
        else:
            over = True
    elif context > 0 and used > 0:
        raw = round(100 * used / context)
        if raw <= 100:
            pct = raw
        else:
            over = True
    return {
        "context_used_tokens": fill,
        "context_tokens": context,
        "cumulative_tokens": used,
        "fill_pct": pct,
        "over_capacity": over,
    }


def usage_meta(usage_json: str) -> str:
    """BL-068: short token-usage suffix for the bubble meta line.

    Headline metric is CONTEXT FULLNESS (per the BL-068 consult): raw input
    tokens are dominated by cache reads and mislead on a phone screen.
    Only CLI-reported numbers render — an estimate is never shown without
    its `~`, and today estimates are not produced at all.

    BL-099: model_id (from modelUsage keys) is shown as a dimmed prefix
    when present — e.g. ``grok-4.5 · 34% ctx · 1.2k out``.

    D10: helper_models render as a further-dimmed `` +sonnet-5`` suffix on
    the primary id (primary stays the full stored model_id).
    """
    if not usage_json:
        return ""
    try:
        data = json.loads(usage_json)
    except ValueError:
        return ""
    if not isinstance(data, dict) or data.get("usage_source") != "cli":
        return ""
    # Same numbers GET /api/v1/conversations/{id}/runtime reports.
    numbers = context_fill_view(data)
    used = numbers["cumulative_tokens"]
    context = numbers["context_tokens"]
    fill = numbers["context_used_tokens"]
    out = int(data.get("output_tokens") or 0)
    parts: list[str] = []
    has_html = False
    # BL-099: model id prefix when captured — e.g. "claude-sonnet-4-20250514".
    mid = data.get("model_id")
    if isinstance(mid, str) and mid:
        label = mid
        helpers = data.get("helper_models")
        if isinstance(helpers, list):
            bits: list[str] = []
            for helper in helpers:
                if not (isinstance(helper, str) and helper.strip()):
                    continue
                short = _short_model_name(helper)
                if short and short != _short_model_name(mid):
                    bits.append(short)
            if bits:
                suffix = "".join(
                    f' <span class="bubble-usage-helper">+{escape(h)}</span>'
                    for h in bits
                )
                label = escape(mid) + suffix
                has_html = True
        parts.append(label)
    if context > 0 and fill > 0:
        pct = numbers["fill_pct"]
        parts.append(f"{pct}% ctx" if pct is not None else "ctx n/a")
    elif context > 0 and used > 0:
        # BL-120: the CLI's token counters are cumulative for the SESSION,
        # while contextWindow is a per-turn capacity — so this ratio walks
        # past 100% on any long conversation (188%, 172% and a 2156% were
        # all observed on real turns). We cannot honestly rescale it here,
        # and BL-068/AB-D37 is explicit that a guess is worse than nothing:
        # print n/a rather than a confident falsehood. Never silence.
        pct = numbers["fill_pct"]
        parts.append(f"{pct}% ctx" if pct is not None else "ctx n/a")
    if out > 0:
        parts.append(f"{_compact_tokens(out)} out")
    text = " · ".join(parts)
    return Markup(text) if has_html else text


# BL-125: these share one line with the elapsed counter and the Stop button
# inside the working bubble, so length is a hard constraint, not a style
# preference — keep every entry under ~22 characters or the bubble wraps and
# Stop drops to a second row. Register is Gibson by way of Banks: the Sprawl's
# hardware, the Culture's manners. Ironic, never twee.
# BL-131: the operator likes most of the lab candidates, so the indicator cycles
# them within a single turn instead of picking one forever. No JS and no
# state needed: _working.html is re-rendered by the 2 s poll, so choosing a
# variant per render IS the animation schedule — exactly how working_line()
# already works.
SPARKLE_VARIANTS = [
    "ripple", "conic", "orbit", "comet", "arc",
    "starburst", "gyro", "lattice", "baseline", "dual",
    "expand", "phase", "ticks", "target", "twin",
    "wave", "bloom", "spiral", "helix", "nova",
]

# Stride 3 against 20 variants: gcd(3, 20) == 1, so the walk visits every
# variant before repeating any, and never shows the same one twice in a row
# (a plain random.choice would sometimes repeat and read as "frozen").
_SPARKLE_STRIDE = 3


def sparkle_variant(tick: int | None = None) -> str:
    """Which sparkle to paint this poll tick (BL-131).

    Deterministic per ~2 s tick so it is testable and so two clients polling
    the same turn stay visually in step.
    """
    if tick is None:
        tick = int(time.monotonic() // 2)
    return SPARKLE_VARIANTS[(tick * _SPARKLE_STRIDE) % len(SPARKLE_VARIANTS)]


WORKING_LINES = [
    "Jacking in…",
    "Melting ICE…",
    "Waking Wintermute…",
    "Somewhere in Chiba…",
    "Infinite Fun Space…",
    "Consulting the Mind…",
    "Gravitas shortfall…",
    "Special Circumstances…",
    "An Outside Context…",
    "Sublimed, back soon…",
    "Displacing…",
    "Effector warming…",
    "Cutting the noise…",
    "Yet another moment…",
]


def working_line(tick: int | None = None) -> str:
    """Rotating quip for the 'working' indicator. Deterministic per ~2s tick
    so each poll swap advances to the next line."""
    if tick is None:
        tick = int(time.monotonic() // 2)
    return WORKING_LINES[tick % len(WORKING_LINES)]
