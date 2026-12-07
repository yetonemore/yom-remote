"""Hermetic guards for the 2026-09-15 compare-repair slice (GRK).

Covers BL-155/169 toolbar placement, monitor idle/active/offline, BL-170
wrapping + per-block copy, BL-164 edit UI hooks, and truthful empty
Maintenance — without touching live servers or spawning CLIs.
"""
from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from agent_bridge.models import ActionDef
from agent_bridge.web.app import create_app
from agent_bridge.web.markup import render_bubble

WEB = Path(__file__).resolve().parents[1] / "src" / "agent_bridge" / "web"
TPL = WEB / "templates"
CSS = WEB / "static" / "style.css"
TOKEN = "test-token"


def _read(p: Path) -> str:
    return p.read_text(encoding="utf-8")


def _client(config) -> TestClient:
    return TestClient(create_app(config))


# ---- BL-155 / BL-169 toolbar ------------------------------------------------

def test_toolbar_pref_applied_before_paint():
    base = _read(TPL / "base.html")
    assert "bridge-toolbar" in base
    assert "dataset.toolbar" in base
    assert "function setToolbar(pos)" in base


def test_chat_actions_use_icons_not_text_rows():
    chat = _read(TPL / "chat.html")
    listing = _read(TPL / "_chat_list.html")
    for page in (chat, listing):
        assert 'href="#icon-archive"' in page
        assert 'href="#icon-trash"' in page
        assert 'aria-label="Archive"' in page or 'aria-label="Unarchive"' in page
        assert 'aria-label="Delete chat"' in page
        assert "Delete chat&#8230;" not in page
        assert "Yes, archive" in page or "Unarchive" in page
    assert 'href="#icon-export"' in chat
    export_icon = _read(TPL / "base.html").split('id="icon-export"', 1)[1].split("</symbol>", 1)[0]
    assert "L8 10" in export_icon or "8 10l" in export_icon or "8 10" in export_icon
    assert "l3-3 3 3" not in export_icon
    settings = _read(TPL / "index.html")
    machine_at = settings.find("settings-machine-label")
    tools_at = settings.find("_session_tools.html")
    assert machine_at != -1 and tools_at != -1 and tools_at > machine_at
    assert "confirm-row-warn" in settings
    assert "btn-chip-warn" in settings
    header = _read(TPL / "_header_tools.html")
    assert 'href="#icon-dots"' in header
    assert 'href="#icon-settings"' in header
    assert "location.reload" not in header
    session = _read(TPL / "_session_tools.html")
    assert 'href="#icon-refresh"' in session
    assert 'href="#icon-machines"' in session
    machines_at = settings.find('id="home-machines"')
    surfaces_at = settings.find('class="machine-surfaces"')
    assert machines_at != -1 and surfaces_at != -1 and machines_at < surfaces_at
    assert "home-machine-caret" in settings
    assert "▾" in settings
    assert "home-machine-caret" in chat
    assert "▾" in chat
    assert "openModal('machines-modal')" in settings
    assert "function fillApkMachines()" in _read(TPL / "base.html")
    assert "function fillHomeMachineRow" in _read(TPL / "base.html")
    assert "function makeMachineChip" in _read(TPL / "base.html")
    assert "YomrShell.switchMachine" in _read(TPL / "base.html")
    assert "function openChatLink" in _read(TPL / "base.html")
    assert "YomrShell.openExternal" in _read(TPL / "base.html")
    assert 'id="apk-machine-list" class="home-machines"' in _read(TPL / "_machines_modal.html")
    assert "Applies to the chat list and the conversation" in _read(TPL / "_prefs.html")
    working = _read(TPL / "_working.html")
    assert "trn {{ gen }}" in working
    assert "gen {{ gen }}" not in working
    css = _read(CSS)
    assert ".home-machine-caret" in css
    assert "--ctrl-w:" in css
    assert "--ctrl-h:" in css
    # The palettes moved to the design system kit (DESIGN-YOM-DESIGN-SYSTEM
    # step 5): style.css consumes the tokens, static/app/schemes.css owns them.
    # File references keep their tinted chip but their glyphs are text
    # colour now: --file as text reads 2.6:1 in solarized.
    assert ".chat-file {\n  color: var(--text);" in css
    assert "background: color-mix(in srgb, var(--file) 16%, transparent);" in css
    assert "color: var(--link)" in css
    assert "--file:" not in css and "--link:" not in css and "--date:" not in css
    schemes = _read(WEB / "static" / "app" / "schemes.css")
    dark = schemes.split('[data-scheme="dark"] {', 1)[1].split("}", 1)[0]
    assert "--link: var(--accent)" not in dark
    assert "--date: var(--orange)" not in dark
    assert "--link: #5ec8ff" in dark
    assert "--date: #d4a0ff" in dark
    assert "--file: #e6c07b" in dark
    brand = _read(TPL / "index.html")
    assert "server {{ build_sha }}" in brand
    assert "Android wrapper" in _read(TPL / "base.html")


def test_settings_icon_is_a_gear_not_a_sparkle():
    svg = _read(TPL / "base.html")
    block = svg.split('id="icon-settings"', 1)[1].split("</symbol>", 1)[0]
    assert "M8 1.5v2" not in block
    assert "circle cx=\"8\" cy=\"8\" r=\"2.15\"" in block or "r=\"2.15\"" in block


def test_settings_expose_four_toolbar_placements():
    prefs = _read(TPL / "_prefs.html")
    for pos in ("top", "bottom", "left", "right"):
        assert f'data-toolbar-pick="{pos}"' in prefs
        assert f"setToolbar('{pos}')" in prefs
        assert f'aria-label="Toolbar at the {pos}"' in prefs or f'aria-label="Toolbar on the {pos}"' in prefs
    assert ">Top<" not in prefs
    assert ">Bottom<" not in prefs
    assert "toolbar-chip-face" in prefs
    assert "Applies to the chat list and the conversation" in prefs
    assert "this browser/origin only" in prefs
    assert "setHand('left')" in prefs
    assert "setHand('right')" in prefs
    assert "settings-row-stack" in _read(TPL / "chat.html")
    css = _read(CSS)
    assert "max-width: 96%" in css
    assert 'html[data-hand="left"]' in css
    css = _read(CSS)
    assert ".toolbar-chip-face" in css
    assert "width: 18px" in css
    assert "height: 18px" in css


def test_css_implements_all_four_toolbar_positions():
    css = _read(CSS)
    assert 'html[data-toolbar="top"]' in css or "data-toolbar" in css
    assert 'html[data-toolbar="bottom"]' in css
    assert 'html[data-toolbar="left"]' in css
    assert 'html[data-toolbar="right"]' in css
    # Side rails must actually consume width on phone, not be ignored.
    assert "--toolbar-rail" in css
    assert 'html[data-toolbar="left"] body.chat-body' in css
    assert 'html[data-toolbar="right"] body.chat-body' in css
    # Composer stays its own grid area, not inside the rail.
    assert 'grid-area: composer' in css
    assert '"header composer"' in css
    # Chat + toolbar=bottom matches the chat-list window: toolbar last,
    # composer above it so the input stays usable.
    bottom_chat = css.split(
        'html[data-toolbar="bottom"] body.chat-body {', 1
    )[1].split("}", 1)[0]
    assert '"header"' in bottom_chat and '"main"' in bottom_chat and '"composer"' in bottom_chat
    assert bottom_chat.index('"main"') < bottom_chat.index('"composer"') < bottom_chat.index('"header"')
    assert "minmax(0, 1fr) auto auto" in bottom_chat
    # Side labels stay readable (not clip-rect hidden).
    side_label = css.split(
        'html[data-toolbar="left"] .toolbar-label,', 1
    )[1].split("html[data-toolbar=\"left\"] .chat-title,", 1)[0]
    assert "clip: rect(0, 0, 0, 0)" not in side_label
    assert "overflow-wrap: anywhere" in side_label
    # Home/files must scroll under a side rail at short phone heights.
    home_col = css.split(
        'html[data-toolbar="left"] body:not(.chat-body) .app-col,', 1
    )[1].split("}", 1)[0]
    assert "overflow-y: auto" in home_col


def test_home_and_chat_keep_machine_identity_without_online_decoration():
    home = _read(TPL / "index.html")
    chat = _read(TPL / "chat.html")
    assert "home-machine-name" in home
    assert "visually-hidden" in home
    assert 'id="home-machine-state-text">·' not in home
    assert "class=\"home-machine-state\"" not in home or "visually-hidden" in home
    # Version is in Settings brand, not also glued to the machine row.
    assert "{{ product_name }} {{ version }}" in home
    assert "server {{ build_sha }}" in home
    assert "{{ version }} · {{ build_sha }} · {{ machine.name }}" not in home
    assert "chat-title-machine" in chat
    assert "toolbar-label" in chat


def test_index_renders_toolbar_settings(config):
    with _client(config) as client:
        client.post("/auth", data={"token": TOKEN})
        page = client.get("/").text
        assert 'data-toolbar-pick="top"' in page
        assert 'data-toolbar-pick="left"' in page
        assert "home-machine-name" in page
        assert "class=\"home-machine-state visually-hidden\"" in page or \
            "home-machine-state visually-hidden" in page


# ---- Monitor states ---------------------------------------------------------

def test_monitor_idle_is_steady_green_not_grey_breathing():
    css = _read(CSS)
    online = css.split(".icon-machine-state.state-online .ms-screen {", 1)[1].split("}", 1)[0]
    assert "var(--green)" in online
    assert "animation: none" in online
    busy = css.split(".icon-machine-state.state-busy .ms-screen {", 1)[1].split("}", 1)[0]
    assert "screen-busy" in busy
    offline = css.split(".icon-machine-state.state-offline .ms-screen {", 1)[1].split("}", 1)[0]
    assert "fill: none" in offline
    reduced = css.split("@media (prefers-reduced-motion: reduce)", 1)[1]
    assert "state-busy" in reduced and "stroke-width: 2.6" in reduced
    assert "state-online" in reduced and "var(--green)" in reduced


def test_monitor_icon_has_accessible_name():
    icon = _read(TPL / "_monitor_icon.html")
    assert 'role="img"' in icon
    assert "aria-label" in icon
    assert "aria-hidden" not in icon
    base = _read(TPL / "base.html")
    assert "offline, reconnecting" in base


# ---- BL-170 wrapping + copy -------------------------------------------------

def test_pre_soft_wraps_and_does_not_scroll_the_page():
    css = _read(CSS)
    pre = css.split(".bubble-content pre {", 1)[1].split("}", 1)[0]
    assert "white-space: pre-wrap" in pre
    assert "overflow-wrap: anywhere" in pre
    assert "white-space: pre;" not in pre
    # Page-level overflow-x:hidden conceals clipped controls; wrap instead.
    assert "html { overflow-x: hidden; }" not in css


def test_fenced_block_has_accessible_copy_control():
    html = str(render_bubble(
        "```\nfeature/yomr-compare-grk-2026-09-15\nhttps://example.invalid/very/long/path\n```"
    ))
    assert 'class="code-block"' in html
    assert "data-copy-source=" in html
    assert 'aria-label="Copy code block"' in html
    assert "copyCodeBlock(this)" in html
    assert "<pre><code>" in html
    assert "feature/yomr-compare-grk-2026-09-15" in html


def test_fenced_copy_source_keeps_trailing_newlines():
    import json as json_lib
    from html import unescape

    html = str(render_bubble("```\nkeep-me\n\n\n```"))
    marker = 'data-copy-source="'
    assert marker in html
    raw_attr = html.split(marker, 1)[1].split('"', 1)[0]
    payload = json_lib.loads(unescape(raw_attr))
    assert payload.startswith("keep-me")
    assert payload.endswith("\n\n")


def test_copy_helpers_use_text_content_not_inner_text():
    base = _read(TPL / "base.html")
    chat = _read(TPL / "chat.html")
    assert "function copyCodeBlock(btn)" in base
    assert "function copyFallback(t)" in base
    assert "document.execCommand('copy')" in base
    assert "Copy failed" in base
    assert "data-copy-source" in base
    assert "clone.textContent" in chat
    assert "content.innerText" not in chat
    assert "announceCopy(false, btn)" in chat


# ---- BL-164 edit UI ---------------------------------------------------------

def test_snippet_row_has_edit_and_put():
    chat = _read(TPL / "chat.html")
    assert "function editSnippet(s)" in chat
    assert "snippet-row-edit" in chat
    assert "method: editing ? 'PUT' : 'POST'" in chat
    assert "snippet was updated elsewhere" in chat or "changed on the bridge" in chat


def test_snippet_panel_still_inside_composer():
    chat = _read(TPL / "chat.html")
    form_block = chat.split('<form id="composer"', 1)[1].split("</form>", 1)[0]
    assert 'id="snippet-panel"' in form_block
    assert "prompt('" not in chat
    assert 'prompt("' not in chat


# ---- Maintenance empty vs configured ----------------------------------------

def test_settings_explains_empty_maintenance(config):
    with _client(config) as client:
        client.post("/auth", data={"token": TOKEN})
        page = client.get("/").text
        assert "Maintenance" in page
        assert 'id="maintenance-empty"' in page
        assert "No maintenance actions are available" in page
        assert "config.yaml" not in page.split("<script>", 1)[0]
        assert "restart endpoint" not in page.split("<script>", 1)[0]
        markup = page.split("<script>", 1)[0]
        assert 'class="action-row"' not in markup
        assert 'data-action-run="' not in markup


def test_settings_renders_fake_action_confirm_only(config):
    """Configured-action UI is verified with a fake action — never a restart."""
    config.actions = [
        ActionDef(
            id="fake-echo",
            label="Fake echo",
            command=["python", "-c", "print('no')"],
            description="Test-only action",
            confirm_text="Run the fake echo?",
            category="test",
        )
    ]
    with _client(config) as client:
        client.post("/auth", data={"token": TOKEN})
        page = client.get("/").text
        assert "Maintenance" in page
        assert 'id="maintenance-empty"' not in page
        assert 'data-action-run="fake-echo"' in page
        assert "Run the fake echo?" in page
        assert 'id="action-confirm-fake-echo"' in page
        assert "armAction(" in page
        listed = client.get("/api/actions").json()
        assert listed[0]["id"] == "fake-echo"
        assert listed[0]["confirm_token"]
        # Do not POST /run here — that would execute the argv. Confirm
        # token presence is enough to prove the arming path is wired.


def test_file_viewer_is_native_accessible_dialog():
    files = _read(TPL / "files.html")
    base = _read(TPL / "base.html")
    css = _read(CSS)
    assert '<dialog id="file-viewer-modal"' in files
    assert 'aria-labelledby="file-viewer-title"' in files
    assert 'aria-modal="true"' in files
    assert "openModal('file-viewer-modal')" in files
    assert "this.closest('dialog').close()" in files
    assert 'id="file-viewer-modal" class="modal-backdrop"' not in files
    assert "closeModal('file-viewer-modal')" not in files
    assert "function openModal(id)" in base
    assert "el.showModal()" in base
    assert "typeof el.showModal" in base
    assert "function closeModal(id)" in base
    assert ".modal.modal-file" in css
    assert ".file-viewer-content" in css


def test_files_read_requires_auth_and_rejects_traversal(tmp_path, config):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "ok.txt").write_text("hello-file", encoding="utf-8")
    (workspace / ".env").write_text("SECRET=1", encoding="utf-8")
    config.workspace_roots = [str(workspace)]
    with _client(config) as client:
        anon = client.get("/api/v1/files/0/read", params={"path": "ok.txt"})
        assert anon.status_code == 401
        client.post("/auth", data={"token": TOKEN})
        ok = client.get("/api/v1/files/0/read", params={"path": "ok.txt"})
        assert ok.status_code == 200
        assert ok.json()["content"] == "hello-file"
        page = client.get("/files")
        assert page.status_code == 200
        assert '<dialog id="file-viewer-modal"' in page.text
        assert "ok.txt" in page.text
        trav = client.get(
            "/api/v1/files/0/read", params={"path": "../outside.txt"}
        )
        assert trav.status_code == 400
        denied = client.get("/api/v1/files/0/read", params={"path": ".env"})
        assert denied.status_code == 400
        listed = client.get("/files", params={"path": "../outside"})
        assert listed.status_code == 200
        body = listed.text.lower()
        assert "traversal" in body or "denied" in body
        assert "ok.txt" not in listed.text


def test_stop_bubble_is_compact_not_a_huge_square():
    # Stop is built like Send: a plain --ctrl-sized button whose glyph is
    # real text. Overlays/svg/negative margins rendered wrong in the APK.
    css = _read(CSS)
    assert ".btn-stop-bubble::before" not in css
    assert ".btn-stop-bubble::after" not in css
    assert ".stop-icon" not in css and ".stop-label" not in css
    block = css.split(".btn-stop-bubble {", 1)[1].split("}", 1)[0]
    assert "height: var(--ctrl-h)" in block
    assert "min-width: var(--ctrl-w)" in block
    assert "border: 1px solid var(--red)" in block
    assert "background: transparent" in block
    assert "color: var(--red)" in block
    assert "margin-left: auto" in block
    assert "margin: -" not in block
    assert "font-size: 0;" not in block
    states = ".btn-stop-bubble.stop-armed,\n.btn-stop-bubble.stop-requesting {"
    armed = css.split(states, 1)[1].split("}", 1)[0]
    assert "padding: 0 8px" in armed
    assert "color-mix(in srgb, var(--red) 16%, var(--surface))" in armed
    working = _read(TPL / "_working.html")
    assert "&#9632;</button>" in working
    assert "<svg" not in working.split("btn-stop-bubble", 1)[1].split("</button>", 1)[0]
    chat = _read(WEB / "templates" / "chat.html")
    assert chat.count("setStopState(btn, 'requesting')") == 2
    assert "tap Stop again" in chat
    helper = chat.split("function setStopState", 1)[1].split("function armStop", 1)[0]
    assert "btn.textContent = '\\u25A0'" in helper
    assert "btn.textContent = 'Stop turn?'" in helper
    assert "white-space: nowrap" in css.split(".btn-btw {", 1)[1].split("}", 1)[0]


def test_events_scroll_is_independent_of_transcript():
    chat = _read(TPL / "chat.html")
    working = _read(TPL / "_working.html")
    css = _read(CSS)
    assert "function jumpEventsLatest(btn)" in chat
    assert "var eventsFollow = true" in chat
    assert "class=\"events-jump\"" in working
    assert ".events-jump" in css
    # Transcript jump stays a different control.
    assert 'id="jump-latest"' in chat
    assert "function scrollBottom()" in chat
    assert "Transcript follow is independent of Events-internal scroll" in chat
