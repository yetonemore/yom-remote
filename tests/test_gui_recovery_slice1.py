"""GUI-recovery slice 1 — focused regression guards (QDR @ Workstation).

Hermetic, browser-free assertions over the templates/CSS changed by the three
assigned repairs. Each guard pins a behaviour that the BEFORE screenshots
showed broken, so a future edit that re-breaks it fails fast in pytest:

  1. Snippet refresh/error handling — loadSnippets returns its promise and
     handles non-2xx; add uses an in-page <dialog>, never a blocking prompt().
  2. New-chat modal parity — the surface-filtered strip routes into the SAME
     modal as the + FAB (openNewChatFor), not a direct POST /new.
  3. Compact header / collapsed run card — verbose technical lines live behind
     the Events expand while the Stop fence + Events open-stamp tag survive,
     and the Events summary keeps its 44px tap-target minimum.

No network, no spawns, no API keys — pure file-content checks.
"""
from pathlib import Path

WEB = Path(__file__).resolve().parents[1] / "src" / "agent_bridge" / "web"
TPL = WEB / "templates"
CSS = WEB / "static" / "style.css"


def _read(p: Path) -> str:
    return p.read_text(encoding="utf-8")


def _render_working(turn: dict) -> str:
    """Render _working.html with a fabricated turn (controlled capability
    state) — the same mechanism used for the Stop layout proof. Needs the
    tojson filter the app registers; sparkle_variant is guarded in-template."""
    import json

    import jinja2

    env = jinja2.Environment(
        loader=jinja2.FileSystemLoader(str(TPL)), autoescape=True
    )
    env.filters["tojson"] = lambda v: json.dumps(v)
    return env.get_template("_working.html").render(
        turn=turn, turn_elapsed=3, turn_quiet=None
    )


# ---- Repair 1: snippet refresh / error handling -------------------------

def test_load_snippets_returns_promise_and_checks_status():
    chat = _read(TPL / "chat.html")
    # Must return the fetch chain so callers can .then(renderSnippets).
    assert "function loadSnippets() {" in chat
    assert "return fetch('/api/snippets')" in chat
    # Non-2xx must surface as an error, not a silent blank panel.
    assert "if (!r.ok)" in chat
    assert "snippetLoadError" in chat


def test_snippet_add_uses_in_page_dialog_not_prompt():
    chat = _read(TPL / "chat.html")
    assert 'id="snippet-add-modal"' in chat
    assert 'id="snippet-name-input"' in chat
    assert 'id="snippet-text-input"' in chat
    assert "function submitSnippet()" in chat
    # The old blocking prompt('...') call must be gone. Comments that merely
    # mention prompt() with empty parens are fine, so match a real call with
    # a string argument.
    assert "prompt('" not in chat
    assert 'prompt("' not in chat


# ---- Repair 2: new-chat modal parity ------------------------------------

def test_filtered_strip_opens_shared_modal_with_prefill():
    lst = _read(TPL / "_chat_list.html")
    idx = _read(TPL / "index.html")
    # Strip is a button calling the shared opener, not a POST /new form.
    assert "openNewChatFor(" in lst
    assert 'action="/new"' not in lst.split("new-chat-strip", 1)[1].split("{% endif %}", 1)[0]
    # The opener lives in index.html and prefills the surface picker.
    assert "function openNewChatFor(agentId)" in idx
    assert "openModal('new-chat-modal')" in idx
    assert "pickSurface(opt)" in idx


# ---- Repair 3: compact header / collapsed run card ----------------------

def test_run_card_keeps_stop_fence_and_events_stamp_tag():
    working = _read(TPL / "_working.html")
    # Stop stays capability-gated with its run_id/generation fence + arming.
    assert 'class="btn-stop-bubble"' in working
    assert "onclick=\"armStop(this)\"" in working
    assert 'data-generation="{{ gen }}"' in working
    assert 'data-run-id="{{ t.run_id' in working
    # The Events open-stamp opening tag must stay byte-identical (chat.html's
    # beforeSwap string-replace matches it verbatim).
    assert '<details class="turn-details" data-turn-events>' in working


def test_verbose_lines_moved_behind_events_expand():
    working = _read(TPL / "_working.html")
    body = working.split('class="turn-details-body"', 1)[1]
    # tool / progress / id lines now live inside the expand body.
    assert "turn-tool-line" in body
    assert "turn-progress-line" in body
    assert "turn-id-line" in body
    # The always-visible block keeps state + hard warnings only.
    visible = working.split('class="turn-poll-text"', 1)[1].split("</div>\n  {%- if can_stop", 1)[0]
    assert "turn-state-line" in visible
    assert "turn-tool-line" not in visible


def test_events_summary_keeps_44px_tap_target():
    css = _read(CSS)
    block = css.split(".turn-details > summary {", 1)[1].split("}", 1)[0]
    # Track B web contract pins this as the tap-target minimum.
    assert "min-height: 44px" in block


# ---- Follow-up (CDX partial acceptance) ---------------------------------

def test_outside_tap_guard_ignores_clicks_inside_open_dialog():
    """Follow-up: Save/Cancel inside the Add dialog must not hide the panel.

    The dialog floats outside #snippet-panel in the DOM, so the document
    outside-tap listener has to exempt dialog clicks or the panel vanishes
    mid Add->Save flow (the live acceptance run proved this)."""
    chat = _read(TPL / "chat.html")
    start = chat.index("function closeAttachOnOutside")
    fn = chat[start:chat.index("var pendingAttach", start)]
    assert "closest('dialog')" in fn
    # the exempt path must re-arm, not drop the listener
    exempt = fn[:fn.index("var menuOpen")]
    assert "closeAttachOnOutside" in exempt and "setTimeout" in exempt


def test_snippet_panel_lives_inside_positioned_composer():
    chat = _read(TPL / "chat.html")
    # The panel must be a descendant of form#composer (position:relative) so
    # .attach-menu's bottom:calc(100%+8px) resolves against the composer, not
    # the viewport — the base defect that rendered the panel off-screen.
    form_block = chat.split('<form id="composer"', 1)[1].split("</form>", 1)[0]
    assert 'id="snippet-panel"' in form_block
    assert 'id="attach-menu"' in form_block


def test_load_failure_keeps_cache_and_offers_real_retry():
    chat = _read(TPL / "chat.html")
    assert "function retrySnippets()" in chat
    assert "retryBtn.onclick = retrySnippets" in chat
    assert "snippet-error-banner" in chat
    # The misleading "tap + to retry" wording must be gone; + is Add-only.
    assert "to retry or add" not in chat


def test_delete_surfaces_failure_and_keeps_row():
    chat = _read(TPL / "chat.html")
    assert "It is still here." in chat
    assert "Delete failed (" not in chat
    assert "Delete did not reach the bridge" in chat


def test_add_dialog_has_accessible_name():
    chat = _read(TPL / "chat.html")
    assert 'aria-labelledby="snippet-add-title"' in chat


def test_snippet_edit_reuses_dialog_and_put():
    """BL-164: edit is a first-class path, not delete+recreate."""
    chat = _read(TPL / "chat.html")
    assert "function editSnippet(s)" in chat
    assert "snippet-row-edit" in chat
    assert "'PUT'" in chat
    assert "delete+recreate" in chat


def test_stop_bubble_is_sized_like_send():
    # Owner 2026-10-02: Send (plain --ctrl-sized button, text glyph) renders
    # right everywhere incl. the APK; Stop follows it. No hit-area tricks.
    css = _read(CSS)
    stop = css.split(".btn-stop-bubble {", 1)[1].split("}", 1)[0]
    send = css.split(".btn-send {", 1)[1].split("}", 1)[0]
    assert "height: var(--ctrl-h)" in stop and "height: var(--ctrl-h)" in send
    assert "min-width: var(--ctrl-w)" in stop and "min-width: var(--ctrl-w)" in send
    assert "content-box" not in stop


def test_stop_bubble_renders_only_with_can_stop_and_keeps_fences():
    on = _render_working({
        "capabilities": {"can_stop": True},
        "run_id": "run-123",
        "generation": 7,
        "state_label": "Working",
        "semantic_state": "running",
    })
    assert "btn-stop-bubble" in on
    assert "&#9632;</button>" in on
    assert 'data-run-id="run-123"' in on
    assert 'data-generation="7"' in on
    assert "armStop(this)" in on
    off = _render_working({
        "capabilities": {"can_stop": False},
        "run_id": "run-123",
        "generation": 7,
    })
    assert "btn-stop-bubble" not in off


def test_stop_overrides_apk_injected_solid_red():
    # APK <= 0.3.15 injects `.btn-stop-bubble{background:var(--red)!important;
    # border:none!important;font-size:0!important}`. The page must win with a
    # higher-specificity !important so installed APKs show the outline.
    css = _read(CSS)
    rule = css.split("#turn-poll .btn-stop-bubble {", 1)[1].split("}", 1)[0]
    assert "background: transparent !important" in rule
    assert "border: 1px solid var(--red) !important" in rule
    assert "font-size: 1.3rem !important" in rule
    assert "width: auto !important" in rule
    states = css.split(
        "#turn-poll .btn-stop-bubble.stop-armed,\n"
        "#turn-poll .btn-stop-bubble.stop-requesting {", 1)[1].split("}", 1)[0]
    assert "!important" in states
