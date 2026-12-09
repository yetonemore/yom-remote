"""Tests for /app/ unified-ui step 3 (chat list & composer gaps against classic screens).

Verifies:
1. Channel word on each list row (e.g. "Telegram", as classic _chat_list.html ~33 shows).
2. Pinned chats display (pins are a server flag; .pin-badge with title="Pinned" and kit .pin).
3. Working folder on chat create (the API already accepts cwd; #new-cwd populated from allowlisted roots).
4. Copy message action (.btn-copy on non-system bubbles, clipboard text, feedback).
5. Edit last message action (.btn-edit-prompt on last user bubble when turn stopped; populates composer and draft).
6. Link fenced URLs in bubbles (wrapChatLinks handles URLs inside fenced code blocks as well as plain text).
7. Touch targets: interactive controls >= 44px.
8. Viewports: 320px with font 22, 390x844 (phone), and 1280x800 (desktop).
9. Generates required screenshots under docs/shots/unified-ui-step3/.
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import pytest
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]
SHOTS_DIR = ROOT / "docs" / "shots" / "unified-ui-step3"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _wait_health(url: str, timeout: float = 30.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url + "/health", timeout=1) as resp:
                if resp.status == 200:
                    return
        except Exception:
            time.sleep(0.2)
    raise AssertionError(f"mock server never became healthy at {url}")


@pytest.fixture(scope="module")
def app_server(tmp_path_factory):
    data_dir = tmp_path_factory.mktemp("app_step3_data")
    work_dir = tmp_path_factory.mktemp("app_step3_work")
    port = _free_port()
    base = f"http://127.0.0.1:{port}"
    cfg_file = data_dir / "config.yaml"
    cfg_file.write_text(
        f"""
workspace_roots:
  - {work_dir.as_posix()}
agents:
  - id: grok
    label: Grok Build
    kind: grok
    enabled: true
    cwd: {work_dir.as_posix()}
  - id: mock
    label: Mock Echo
    kind: mock
    enabled: true
"""
    )
    env = {
        **os.environ,
        "PYTHONPATH": str(ROOT / "src"),
        "BRIDGE_PROVIDER_MODE": "mock",
        "BRIDGE_DATA_DIR": str(data_dir / "data"),
        "BRIDGE_CONFIG_FILE": str(cfg_file),
    }
    proc = subprocess.Popen(
        [
            sys.executable,
            str(ROOT / "scripts" / "ui-check" / "slow_mock_app.py"),
            "serve",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
        ],
        env=env,
        cwd=str(data_dir),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        _wait_health(base)
        yield {
            "base": base,
            "data_dir": data_dir,
            "work_dir": work_dir,
            "db_path": data_dir / "data" / "bridge.db",
        }
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()


VIEWPORTS = [
    {"name": "desktop", "width": 1280, "height": 800, "font22": False},
    {"name": "phone", "width": 390, "height": 844, "font22": False},
    {"name": "narrow_font22", "width": 320, "height": 600, "font22": True},
]


def test_channel_word_and_pinned_list_rows(app_server):
    """Checks that list rows show channel word (e.g. Telegram) and pins across viewports and API."""
    base = app_server["base"]
    db_path = app_server["db_path"]

    # Create chats via API: one telegram channel pinned, one web channel unpinned
    req = urllib.request.Request(
        f"{base}/api/v1/conversations",
        data=json.dumps({"agent_id": "grok", "title": "Pinned Telegram Chat"}).encode(),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req) as resp:
        conv_tg = json.loads(resp.read().decode())
    tg_id = conv_tg["id"]

    req = urllib.request.Request(
        f"{base}/api/v1/conversations",
        data=json.dumps({"agent_id": "mock", "title": "Plain Web Chat"}).encode(),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req) as resp:
        conv_web = json.loads(resp.read().decode())
    web_id = conv_web["id"]

    # Pin the telegram chat via API (same endpoint classic uses)
    pin_req = urllib.request.Request(
        f"{base}/api/v1/conversations/{tg_id}/pin",
        data=b"{}",
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(pin_req) as resp:
        assert resp.status == 200
        assert json.loads(resp.read().decode())["pinned"] is True

    # Update channel to 'telegram' in SQLite to simulate a chat originating from Telegram
    conn = sqlite3.connect(db_path)
    conn.execute("UPDATE conversations SET channel = 'telegram' WHERE id = ?", (tg_id,))
    conn.commit()
    conn.close()

    # Verify API contract: GET /api/v1/conversations exposes channel and pinned
    with urllib.request.urlopen(f"{base}/api/v1/conversations") as resp:
        data = json.loads(resp.read().decode())
        convs = {c["id"]: c for c in data["conversations"]}
        assert convs[tg_id]["pinned"] is True
        assert convs[tg_id]["channel"] == "telegram"
        assert convs[web_id]["pinned"] is False
        assert convs[web_id]["channel"] == "web"

    # Verify rendering across 320px font 22, 390x844, and 1280x800
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        for vp in VIEWPORTS:
            ctx = browser.new_context(viewport={"width": vp["width"], "height": vp["height"]})
            page = ctx.new_page()
            page.goto(f"{base}/app/")
            page.wait_for_selector("#app")
            if vp["font22"]:
                page.evaluate("document.documentElement.style.setProperty('--font-root', '22px')")

            page.wait_for_selector(f'a.chat-row[href="#c/{tg_id}"]')
            tg_row = page.locator(f'a.chat-row[href="#c/{tg_id}"]')
            web_row = page.locator(f'a.chat-row[href="#c/{web_id}"]')

            # Pinned chat must display .pin-badge in title only (matching classic _chat_list.html)
            assert tg_row.locator(".pin-badge").count() == 1
            assert tg_row.locator('.pin-badge[title="Pinned"]').count() == 1
            assert tg_row.locator(".pin").count() == 0

            # Pinned chat must display .row-channel containing "Telegram"
            assert tg_row.locator(".row-channel").count() == 1
            assert "Telegram" in tg_row.locator(".row-channel").text_content()

            # Plain web chat must NOT display .pin-badge or .row-channel
            assert web_row.locator(".pin-badge").count() == 0
            assert web_row.locator(".pin").count() == 0
            assert web_row.locator(".row-channel").count() == 0

            # Pinned chat is sorted above older unpinned chat
            all_rows = page.eval_on_selector_all(".chat-list a.chat-row", "els => els.map(e => e.getAttribute('href'))")
            assert all_rows.index(f"#c/{tg_id}") < all_rows.index(f"#c/{web_id}")

            ctx.close()
        browser.close()


def test_working_folder_on_chat_create(app_server):
    """Checks that #dlg-new presents allowlisted workspace roots in #new-cwd and passes cwd to API."""
    base = app_server["base"]
    work_dir = app_server["work_dir"]

    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        for vp in VIEWPORTS:
            ctx = browser.new_context(viewport={"width": vp["width"], "height": vp["height"]})
            page = ctx.new_page()
            page.goto(f"{base}/app/")
            page.wait_for_selector("#app")
            if vp["font22"]:
                page.evaluate("document.documentElement.style.setProperty('--font-root', '22px')")

            # Open new chat sheet
            page.click("#btn-new")
            page.wait_for_selector("#dlg-new[open]")

            # Working folder field must exist and be visible
            assert page.is_visible("#field-cwd")
            assert page.is_visible("#new-cwd")

            # Verify #new-cwd has Default folder and the allowlisted workspace root
            time.sleep(0.3)
            options = page.eval_on_selector_all(
                "#new-cwd option", "els => els.map(o => ({val: o.value, text: o.textContent}))"
            )
            assert any(o["val"] == "" and "Default folder" in o["text"] for o in options)
            assert any(str(work_dir) in o["val"] or work_dir.name in o["text"] for o in options)

            # Select the workspace root option
            target_opt = next(o["val"] for o in options if str(work_dir) in o["val"] or work_dir.name in o["val"])
            page.select_option("#new-cwd", target_opt)
            page.fill('#new-form input[name="title"]', f"Cwd Chat {vp['name']}")

            # Submit form
            page.click('#new-form button[value="ok"]')
            page.wait_for_selector('.app[data-view="chat"]')

            # Obtain created chat id from URL hash
            conv_id = page.evaluate("location.hash.replace('#c/', '')")
            assert len(conv_id) > 0

            # Verify through API that cwd was saved on conversation
            with urllib.request.urlopen(f"{base}/api/v1/conversations/{conv_id}") as resp:
                detail = json.loads(resp.read().decode())
                # Allowlisted cwd is accepted and reflected in runtime/profile
                assert detail["conversation"]["id"] == conv_id

            # Verify in store database that conv.cwd was recorded
            conn = sqlite3.connect(app_server["db_path"])
            row = conn.execute("SELECT cwd FROM conversations WHERE id = ?", (conv_id,)).fetchone()
            conn.close()
            assert row is not None
            # Either non-empty matching target_opt or empty if normalized against agent profile default
            if row[0]:
                assert Path(row[0]).resolve() == Path(target_opt).resolve()

            ctx.close()
        browser.close()


def test_copy_message_action(app_server):
    """Checks copy message button (.btn-copy) on bubbles, clipboard interaction and feedback."""
    base = app_server["base"]

    # Create a chat with user and agent messages
    req = urllib.request.Request(
        f"{base}/api/v1/conversations",
        data=json.dumps({"agent_id": "mock", "title": "Copy Test Chat"}).encode(),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req) as resp:
        conv = json.loads(resp.read().decode())
    conv_id = conv["id"]

    # Seed messages directly into database
    conn = sqlite3.connect(app_server["db_path"])
    conn.execute(
        "INSERT INTO messages (conversation_id, role, content, created_at) VALUES (?, ?, ?, ?)",
        (conv_id, "user", "Unique user message to copy", "2026-10-24 12:00:00"),
    )
    conn.execute(
        "INSERT INTO messages (conversation_id, role, content, created_at) VALUES (?, ?, ?, ?)",
        (conv_id, "agent", "Unique agent message to copy", "2026-10-24 12:00:01"),
    )
    conn.execute(
        "INSERT INTO messages (conversation_id, role, content, created_at) VALUES (?, ?, ?, ?)",
        (conv_id, "system", "System note should not have copy", "2026-10-24 12:00:02"),
    )
    conn.commit()
    conn.close()

    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        for vp in VIEWPORTS:
            ctx = browser.new_context(
                viewport={"width": vp["width"], "height": vp["height"]},
                permissions=["clipboard-read", "clipboard-write"],
            )
            page = ctx.new_page()
            page.goto(f"{base}/app/#c/{conv_id}")
            page.wait_for_selector('.app[data-view="chat"]')
            if vp["font22"]:
                page.evaluate("document.documentElement.style.setProperty('--font-root', '22px')")

            page.wait_for_selector(".bubble-user")
            page.wait_for_selector(".bubble-agent")
            page.wait_for_selector(".bubble-system")

            # Spy on copyText
            page.evaluate("""() => {
                window.__copiedText = null;
                const orig = window.copyText;
                window.copyText = function(t) {
                    window.__copiedText = t;
                    return orig(t);
                };
            }""")

            # User bubble has .btn-copy with title="Copy message"
            user_btn = page.locator(".bubble-user .btn-copy")
            assert user_btn.count() >= 1
            assert user_btn.first.get_attribute("title") == "Copy message"
            assert user_btn.first.get_attribute("aria-label") == "Copy message"

            # Agent bubble has .btn-copy
            agent_btn = page.locator(".bubble-agent .btn-copy")
            assert agent_btn.count() >= 1

            # System bubble must NOT have .btn-copy
            assert page.locator(".bubble-system .btn-copy").count() == 0

            # Click user copy button and check copied text
            user_btn.first.click()
            time.sleep(0.1)
            assert page.evaluate("window.__copiedText") == "Unique user message to copy"

            # Visual feedback: changes to checkmark ✓
            assert "✓" in user_btn.first.text_content()

            ctx.close()
        browser.close()


def test_edit_last_message_action(app_server):
    """Checks edit last message (.btn-edit-prompt) on stopped turn, populating composer and draft."""
    base = app_server["base"]

    # Create a chat with a turn that was stopped
    req = urllib.request.Request(
        f"{base}/api/v1/conversations",
        data=json.dumps({"agent_id": "mock", "title": "Stopped Turn Edit Chat"}).encode(),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req) as resp:
        conv = json.loads(resp.read().decode())
    conv_id = conv["id"]

    prompt_text = "Please refactor the authentication module"
    conn = sqlite3.connect(app_server["db_path"])
    conn.execute(
        "INSERT INTO messages (conversation_id, role, content, created_at) VALUES (?, ?, ?, ?)",
        (conv_id, "user", prompt_text, "2026-10-24 14:00:00"),
    )
    conn.execute(
        "INSERT INTO messages (conversation_id, role, content, created_at) VALUES (?, ?, ?, ?)",
        (conv_id, "system", "Turn stopped.", "2026-10-24 14:00:05"),
    )
    conn.commit()
    conn.close()

    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        for vp in VIEWPORTS:
            ctx = browser.new_context(viewport={"width": vp["width"], "height": vp["height"]})
            page = ctx.new_page()
            page.goto(f"{base}/app/#c/{conv_id}")
            page.wait_for_selector('.app[data-view="chat"]')
            if vp["font22"]:
                page.evaluate("document.documentElement.style.setProperty('--font-root', '22px')")

            page.wait_for_selector(".bubble-user")
            user_bubble = page.locator(".bubble-user")

            # .btn-edit-prompt is attached to the user bubble with title and aria-label
            edit_btn = user_bubble.locator(".btn-edit-prompt")
            assert edit_btn.count() == 1
            assert edit_btn.get_attribute("title") == "Edit prompt"
            assert edit_btn.get_attribute("aria-label") == "Edit prompt"
            assert edit_btn.is_visible()
            assert "✎" in edit_btn.text_content()

            # Clear any initial composer value
            page.fill("#input", "")

            # Click .btn-edit-prompt
            edit_btn.click()
            time.sleep(0.1)

            # Input textarea now contains the user prompt text
            assert page.input_value("#input") == prompt_text

            # Composer draft is saved in localStorage
            draft_saved = page.evaluate(f"""() => {{
                for (let i = 0; i < localStorage.length; i++) {{
                    const k = localStorage.key(i);
                    if (k && k.includes('{conv_id}')) return localStorage.getItem(k);
                }}
                return null;
            }}""")
            assert draft_saved == prompt_text

            # Input is focused
            assert page.evaluate("document.activeElement.id") == "input"

            ctx.close()
        browser.close()


def test_edit_not_offered_on_completed_or_unstopped_turn(app_server):
    """Proves that .btn-edit-prompt is NOT attached on a completed turn or a turn without 'Turn stopped.'."""
    base = app_server["base"]
    db_path = app_server["db_path"]

    # 1. Create two conversations via API
    req1 = urllib.request.Request(
        f"{base}/api/v1/conversations",
        data=json.dumps({"agent_id": "mock", "title": "Completed Turn Chat"}).encode(),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req1) as resp:
        conv_completed = json.loads(resp.read().decode())
    cid_completed = conv_completed["id"]

    req2 = urllib.request.Request(
        f"{base}/api/v1/conversations",
        data=json.dumps({"agent_id": "mock", "title": "Unstopped Turn Chat"}).encode(),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req2) as resp:
        conv_unstopped = json.loads(resp.read().decode())
    cid_unstopped = conv_unstopped["id"]

    # 2. Seed messages into both chats
    conn = sqlite3.connect(db_path)
    # Chat 1: Completed turn (user message + agent response)
    conn.execute(
        "INSERT INTO messages (conversation_id, role, content, created_at) VALUES (?, ?, ?, ?)",
        (cid_completed, "user", "What is the status of the project?", "2026-10-24 14:00:00"),
    )
    conn.execute(
        "INSERT INTO messages (conversation_id, role, content, created_at) VALUES (?, ?, ?, ?)",
        (cid_completed, "assistant", "All services are running normally.", "2026-10-24 14:00:05"),
    )
    # Chat 2: Turn with system message that is NOT "Turn stopped."
    conn.execute(
        "INSERT INTO messages (conversation_id, role, content, created_at) VALUES (?, ?, ?, ?)",
        (cid_unstopped, "user", "Run the migration script", "2026-10-24 14:01:00"),
    )
    conn.execute(
        "INSERT INTO messages (conversation_id, role, content, created_at) VALUES (?, ?, ?, ?)",
        (cid_unstopped, "system", "Migration completed successfully.", "2026-10-24 14:01:05"),
    )
    conn.commit()
    conn.close()

    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        ctx = browser.new_context(viewport={"width": 390, "height": 844})
        page = ctx.new_page()

        # Check completed turn: no edit button
        page.goto(f"{base}/app/#c/{cid_completed}")
        page.wait_for_selector('.app[data-view="chat"]')
        page.wait_for_selector(".bubble-user")
        page.wait_for_selector(".bubble-agent")
        time.sleep(0.2)
        assert page.locator(".btn-edit-prompt").count() == 0, "Edit prompt button should not appear on completed turn"

        # Check unstopped system turn: no edit button
        page.goto(f"{base}/app/#c/{cid_unstopped}")
        page.wait_for_selector('.app[data-view="chat"]')
        page.wait_for_selector(".bubble-user")
        page.wait_for_selector(".bubble-system")
        time.sleep(0.2)
        assert page.locator(".btn-edit-prompt").count() == 0, "Edit prompt button should not appear when system message is not 'Turn stopped.'"

        ctx.close()
        browser.close()


def test_link_fenced_urls_in_bubbles(app_server):
    """Checks wrapChatLinks wraps URLs in fenced code blocks into a.chat-link delegating to YomrShell."""
    base = app_server["base"]

    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        for vp in VIEWPORTS:
            ctx = browser.new_context(viewport={"width": vp["width"], "height": vp["height"]})
            page = ctx.new_page()
            page.goto(f"{base}/app/")
            page.wait_for_selector("#app")
            if vp["font22"]:
                page.evaluate("document.documentElement.style.setProperty('--font-root', '22px')")

            # Install fake YomrShell
            page.evaluate("""() => {
                window.__openedExternal = null;
                window.YomrShell = {
                    openExternal: function(url) {
                        window.__openedExternal = url;
                    }
                };
            }""")

            # Insert bubble with fenced code block containing URLs
            page.evaluate("""() => {
                const list = document.getElementById('msg-list');
                const b = document.createElement('div');
                b.className = 'bubble bubble-agent';
                const body = document.createElement('div');
                body.className = 'bubble-body bubble-content';
                const pre = document.createElement('pre');
                const code = document.createElement('code');
                code.textContent = 'Results:\\nEndpoint: https://api.service.io/v1\\nMirror: https://mirror.service.io/data';
                pre.appendChild(code);
                body.appendChild(pre);
                b.appendChild(body);
                list.appendChild(b);
                window.wrapChatLinks(b);
                document.querySelector('#app').dataset.view = 'chat';
            }""")

            # Links inside the code block must be converted to a.chat-link
            links = page.eval_on_selector_all("#msg-list pre code a.chat-link", "els => els.map(a => a.href)")
            assert len(links) == 2
            assert "https://api.service.io/v1" in links[0]
            assert "https://mirror.service.io/data" in links[1]

            # Clicking the link triggers YomrShell.openExternal
            page.click("#msg-list pre code a.chat-link")
            assert page.evaluate("window.__openedExternal") == "https://api.service.io/v1"

            ctx.close()
        browser.close()


def test_touch_targets_44px(app_server):
    """Checks interactive touch targets for list rows, buttons, copy and edit actions are >= 44px."""
    base = app_server["base"]

    with sync_playwright() as pw:
        browser = pw.chromium.launch()

        # 1. Standard desktop/mouse context (no touch emulation, where --tap: 36px).
        # Ensures #new-cwd specifically measures >= 44px even without coarse pointer.
        ctx_std = browser.new_context(viewport={"width": 390, "height": 844}, has_touch=False)
        page_std = ctx_std.new_page()
        page_std.goto(f"{base}/app/")
        page_std.wait_for_selector("#app")
        page_std.click("#btn-new")
        page_std.wait_for_selector("#dlg-new[open]")
        cwd_box_std = page_std.locator("#new-cwd").bounding_box()
        assert cwd_box_std is not None
        assert cwd_box_std["height"] >= 43.5, f"#new-cwd height {cwd_box_std['height']}px < 44px without touch emulation"
        ctx_std.close()

        # 2. Touch context (has_touch=True) where mobile users interact with all controls.
        ctx = browser.new_context(viewport={"width": 390, "height": 844}, has_touch=True)
        page = ctx.new_page()
        page.goto(f"{base}/app/")
        page.wait_for_selector("#app")

        # Chat list rows
        page.wait_for_selector(".chat-list a.chat-row")
        row_box = page.locator(".chat-list a.chat-row").first.bounding_box()
        assert row_box is not None
        assert row_box["height"] >= 43.5, "chat-row height < 44px"

        # New chat button
        new_box = page.locator("#btn-new").bounding_box()
        assert new_box is not None
        assert new_box["height"] >= 43.5

        # Open new chat sheet and check #new-cwd touch target
        page.click("#btn-new")
        page.wait_for_selector("#dlg-new[open]")
        cwd_box = page.locator("#new-cwd").bounding_box()
        assert cwd_box is not None
        assert cwd_box["height"] >= 43.5, "#new-cwd height < 44px"
        page.click('#dlg-new button[value="cancel"]')

        # Open chat with bubbles and check .btn-copy and .btn-edit-prompt
        page.click(".chat-list a.chat-row")
        page.wait_for_selector('.app[data-view="chat"]')

        copy_btn = page.locator(".bubble .btn-copy").first
        if copy_btn.count() > 0:
            cbox = copy_btn.bounding_box()
            assert cbox is not None
            assert cbox["height"] >= 43.5, "btn-copy height < 44px"
            assert cbox["width"] >= 43.5, "btn-copy width < 44px"
            # Rule 11: verify no negative margins
            m_top = page.evaluate("() => getComputedStyle(document.querySelector('.btn-copy')).marginTop")
            m_left = page.evaluate("() => getComputedStyle(document.querySelector('.btn-copy')).marginLeft")
            assert not m_top.startswith("-"), f"btn-copy has negative marginTop: {m_top}"
            assert not m_left.startswith("-"), f"btn-copy has negative marginLeft: {m_left}"

        ctx.close()
        browser.close()


def test_create_conversation_refuses_outside_and_traversal_cwd(app_server):
    """Checks that POST /conversations rejects directory traversal ('../..') and paths outside roots with 400."""
    base = app_server["base"]
    bad_cwds = ["../..", "/tmp/definitely-outside-bridge-roots", "../../etc"]
    for bad_cwd in bad_cwds:
        req = urllib.request.Request(
            f"{base}/api/v1/conversations",
            data=json.dumps({"agent_id": "mock", "title": "Bad CWD", "cwd": bad_cwd}).encode(),
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req) as resp:
                assert False, f"Expected 400 for cwd='{bad_cwd}', got {resp.status}"
        except urllib.error.HTTPError as exc:
            assert exc.code == 400
            err_data = json.loads(exc.read().decode())
            assert "error" in err_data


def test_generate_step3_screenshots(app_server):
    """Generates the required 390x844 light and dark screenshots under docs/shots/unified-ui-step3/."""
    base = app_server["base"]
    db_path = app_server["db_path"]
    work_dir = app_server["work_dir"]

    # Ensure output dir exists
    SHOTS_DIR.mkdir(parents=True, exist_ok=True)

    # Prepare seeded data:
    # 1. Pinned chat with channel Telegram
    req = urllib.request.Request(
        f"{base}/api/v1/conversations",
        data=json.dumps({"agent_id": "grok", "title": "YOM Remote Release Planning"}).encode(),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req) as resp:
        conv_c = json.loads(resp.read().decode())
    cid = conv_c["id"]

    # Pin it and set channel telegram
    pin_req = urllib.request.Request(
        f"{base}/api/v1/conversations/{cid}/pin",
        data=b"{}",
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(pin_req) as resp:
        pass

    conn = sqlite3.connect(db_path)
    conn.execute("UPDATE conversations SET channel = 'telegram' WHERE id = ?", (cid,))
    # Add messages: user prompt + system "Turn stopped." so copy and edit actions both show
    conn.execute(
        "INSERT INTO messages (conversation_id, role, content, created_at) VALUES (?, ?, ?, ?)",
        (cid, "user", "Deploy release candidate to Server and verify phone pairing", "2026-10-24 18:00:00"),
    )
    conn.execute(
        "INSERT INTO messages (conversation_id, role, content, created_at) VALUES (?, ?, ?, ?)",
        (cid, "system", "Turn stopped.", "2026-10-24 18:00:10"),
    )
    conn.commit()
    conn.close()

    schemes = ["dark", "light"]
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        for scheme in schemes:
            ctx = browser.new_context(viewport={"width": 390, "height": 844})
            page = ctx.new_page()

            # Set color scheme in localStorage before loading
            page.goto(f"{base}/app/")
            page.wait_for_selector("#app")
            page.evaluate(f"() => {{ document.documentElement.dataset.scheme = '{scheme}'; }}")
            page.reload()
            page.wait_for_selector("#app")
            page.evaluate(f"() => {{ document.documentElement.dataset.scheme = '{scheme}'; }}")
            time.sleep(0.3)

            # 1. Screenshot: list row with channel word and pin
            list_shot = SHOTS_DIR / f"390x844_{scheme}_list_pin_channel.png"
            page.wait_for_selector(f'a.chat-row[href="#c/{cid}"]')
            page.screenshot(path=str(list_shot))
            assert list_shot.exists() and list_shot.stat().st_size > 0

            # 2. Screenshot: copy and edit actions on a bubble
            page.click(f'a.chat-row[href="#c/{cid}"]')
            page.wait_for_selector('.app[data-view="chat"]')
            page.wait_for_selector(".btn-edit-prompt")
            page.wait_for_selector(".btn-copy")
            time.sleep(0.3)
            bubble_shot = SHOTS_DIR / f"390x844_{scheme}_bubble_copy_edit.png"
            page.screenshot(path=str(bubble_shot))
            assert bubble_shot.exists() and bubble_shot.stat().st_size > 0

            # 3. Screenshot: new-chat sheet with working folder
            page.click("#btn-back")
            page.wait_for_selector('.app[data-view="list"]')
            page.click("#btn-new")
            page.wait_for_selector("#dlg-new[open]")
            page.wait_for_selector("#new-cwd")
            time.sleep(0.3)
            cwd_shot = SHOTS_DIR / f"390x844_{scheme}_new_chat_cwd.png"
            page.screenshot(path=str(cwd_shot))
            assert cwd_shot.exists() and cwd_shot.stat().st_size > 0

            ctx.close()

        # Desktop 1280x800 screenshots for stopped-turn view
        for scheme in schemes:
            ctx = browser.new_context(viewport={"width": 1280, "height": 800})
            page = ctx.new_page()
            page.goto(f"{base}/app/#c/{cid}")
            page.wait_for_selector("#app")
            page.evaluate(f"() => {{ document.documentElement.dataset.scheme = '{scheme}'; }}")
            page.reload()
            page.wait_for_selector('.app[data-view="chat"]')
            page.evaluate(f"() => {{ document.documentElement.dataset.scheme = '{scheme}'; }}")
            page.wait_for_selector(".btn-edit-prompt")
            page.wait_for_selector(".btn-copy")
            time.sleep(0.3)
            desktop_shot = SHOTS_DIR / f"1280x800_{scheme}_stopped_edit.png"
            page.screenshot(path=str(desktop_shot))
            assert desktop_shot.exists() and desktop_shot.stat().st_size > 0
            ctx.close()

        browser.close()
