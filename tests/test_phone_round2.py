"""Phone preview round 2 — stopped-turn width (R2-2).

Hermetic: CSS contract plus a Jinja render of _bubble.html. No server, no CLI.
"""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import jinja2

WEB = Path(__file__).resolve().parents[1] / "src" / "agent_bridge" / "web"
TPL = WEB / "templates"
CSS = WEB / "static" / "style.css"


def _read(p: Path) -> str:
    return p.read_text(encoding="utf-8")


def _render_bubble(*, role: str, content: str, run_id: str = "") -> str:
    env = jinja2.Environment(
        loader=jinja2.FileSystemLoader(str(TPL)), autoescape=True
    )
    env.filters["bubble"] = lambda text: text
    env.filters["reltime"] = lambda _ts: "just now"
    env.filters["usage_meta"] = lambda _raw: ""
    message = SimpleNamespace(
        id=1,
        conversation_id="c1",
        role=role,
        content=content,
        created_at="2026-10-01T00:00:00Z",
        usage_json="",
        run_id=run_id,
    )
    return env.get_template("_bubble.html").render(m=message)


def test_event_system_bubble_matches_turn_poll_width():
    """Collapsed "Turn stopped." must not shrink-wrap, and opening Events
    must not change the width. Short system notices without a run stay
    centered shrink-wraps. Agent bubbles are unchanged."""
    css = _read(CSS)
    poll = css.split(".turn-poll {", 1)[1].split("}", 1)[0]
    assert "width: 92%" in poll
    rule = css.split(".bubble-note.bubble-with-events,", 1)[1].split("}", 1)[0]
    assert ".bubble-system.bubble-with-events" in rule
    assert "width: 92%" in rule
    assert "max-width: 92%" in rule
    assert "align-self: flex-start" in rule
    note = css.split(".bubble-note {", 1)[1].split("}", 1)[0]
    assert "align-self: center" in note
    assert "\n  width:" not in note

    stopped = _render_bubble(
        role="system", content="Turn stopped.", run_id="run-stop"
    )
    assert "bubble-note" in stopped
    assert "bubble-with-events" in stopped
    assert "bubble-events" in stopped
    assert "Turn stopped." in stopped

    notice = _render_bubble(
        role="system", content="warm session unavailable — ran headless instead."
    )
    assert "bubble-note" in notice
    assert "bubble-with-events" not in notice
    assert "bubble-events" not in notice

    failed = _render_bubble(
        role="system", content="error: adapter failed", run_id="run-err"
    )
    assert "bubble-system" in failed
    assert "bubble-note" not in failed
    assert "bubble-with-events" in failed
    assert "bubble-events" in failed

    agent = _render_bubble(role="agent", content="done", run_id="run-agent")
    assert "bubble-agent" in agent
    assert "bubble-with-events" not in agent
    assert "bubble-events" in agent


def test_user_bubble_markdown_uses_contrast_tokens():
    """Accent-filled user bubbles must not inherit link/file colours onto
    surface chips. Agent bubbles keep the shared rules."""
    css = _read(CSS)
    assert ".bubble-user .code-block" in css
    assert ".bubble-user .bubble-content pre code" in css
    blocks = css.split(".bubble-user .bubble-content pre code {")
    assert len(blocks) >= 2
    assert any(
        "color: var(--text)" in part.split("}", 1)[0]
        and "background: none" in part.split("}", 1)[0]
        for part in blocks[1:]
    )
    assert ".bubble-user .chat-link" in css
    link = css.split(".bubble-user .chat-link {", 1)[1].split("}", 1)[0]
    assert "color: var(--on-accent) !important" in link
    assert "text-decoration: underline" in link
    th = css.split(".bubble-user .bubble-content .md-th {", 1)[1].split("}", 1)[0]
    assert "color: var(--text)" in th
    assert "background: var(--surface2)" in th
    inline = css.split(".bubble-user .bubble-content code {", 1)[1].split("}", 1)[0]
    assert "color: var(--on-accent)" in inline
    # Opaque token, not color-mix: Chromium reports colour-mix as color(srgb),
    # which the phone probe's rgb() parser treats as black.
    assert "background: var(--inline-code-bg)" in inline
    # The 14 palettes live in the kit now (DESIGN-YOM-DESIGN-SYSTEM step 5);
    # style.css consumes --inline-code-bg, it no longer defines it.
    schemes = _read(WEB / "static" / "app" / "schemes.css")
    assert schemes.count("--inline-code-bg:") == 14
    # Shared (agent) link colour stays the theme link token.
    shared = css.split(".chat-link {", 1)[1].split("}", 1)[0]
    assert "color: var(--link) !important" in shared
    assert "--on-accent" in css


def test_table_cells_wrap_on_words_and_scroll_inside_the_bubble():
    css = _read(CSS)
    cells = css.split(".bubble-content .md-th,\n.bubble-content .md-td {", 1)[1].split("}", 1)[0]
    assert "overflow-wrap: break-word" in cells
    assert "word-break: normal" in cells
    assert "overflow-wrap: anywhere" not in cells
    wrap = css.split(".bubble-content .md-table-wrap {", 1)[1].split("}", 1)[0]
    assert "overflow-x: auto" in wrap
    assert "max-width: 100%" in wrap
    table = css.split(".bubble-content .md-table {", 1)[1].split("}", 1)[0]
    assert "max-content" not in table  # cells must still wrap on words


def test_message_copy_hit_area_does_not_grow_the_meta_line():
    css = _read(CSS)
    rule = css.split(".btn-copy {", 1)[1].split("}", 1)[0]
    assert "min-width: 32px" in rule
    assert "min-height: 32px" in rule
    assert "margin: -10px -8px" in rule


def test_side_rail_chat_header_stacks_instead_of_overflowing():
    css = _read(CSS)
    for side in ("left", "right"):
        rule = css.split(
            f'html[data-toolbar="{side}"] body.chat-body .app-header {{', 1
        )[1].split("}", 1)[0]
        assert "display: flex" in rule
        assert "flex-direction: column" in rule
        assert "min-width: 0" in rule
        assert "max-width: 100%" in rule
