"""Tests for /app/ unified-ui step 2 (preferences, layout, drafts migration, other hosts).

Verifies:
1. Boot reading and application of bridge-hand, bridge-toolbar, and bridge-btw.
2. Handedness (left/right) moves primary controls (Send, menus) and persists.
3. Toolbar position (top, bottom, left, right) positions the bar and persists.
4. BTW queue (on/off) and can_btw capability are honoured by composer during active turns.
5. Settings sheet contains the 3 preferences and other-hosts list, keeping classic and /app/ in sync.
6. Draft migration: when yom-draft:{id} is absent, bridge-draft-{id} is read once and migrated, preserving empty drafts.
7. 44px touch targets across settings, toolbar, and controls.
8. Viewports: 320px with font 22, 390x844 (phone), and 1280x800 (desktop).
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import pytest
from playwright.sync_api import TimeoutError as PlaywrightTimeout
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]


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
    data_dir = tmp_path_factory.mktemp("app_step2_data")
    port = _free_port()
    base = f"http://127.0.0.1:{port}"
    cfg_file = data_dir / "config.yaml"
    cfg_file.write_text(
        """
agents:
  - id: grok
    label: Grok Build
    kind: grok
    enabled: true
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
        yield base
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except Exception:
            proc.kill()


def test_boot_prefs_applied_from_storage(app_server):
    """Checks that bridge-hand, bridge-toolbar, and bridge-btw are read on early boot."""
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        context = browser.new_context(viewport={"width": 390, "height": 844})
        page = context.new_page()

        # Seed localStorage before navigating
        page.goto(f"{app_server}/app/")
        page.wait_for_selector("#app")
        page.evaluate("""() => {
            localStorage.setItem('bridge-hand', 'left');
            localStorage.setItem('bridge-toolbar', 'bottom');
            localStorage.setItem('bridge-btw', '0');
        }""")

        # Reload and check datasets immediately set
        page.reload()
        page.wait_for_selector("#app")

        hand = page.evaluate("() => document.documentElement.dataset.hand")
        toolbar = page.evaluate("() => document.documentElement.dataset.toolbar")
        btw = page.evaluate("() => document.documentElement.dataset.btw")

        assert hand == "left"
        assert toolbar == "bottom"
        assert btw == "off"

        browser.close()


def test_hand_preference_and_layout(app_server):
    """Checks that left hand mode flips controls to the left and persists."""
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        context = browser.new_context(viewport={"width": 390, "height": 844})
        page = context.new_page()
        page.goto(f"{app_server}/app/")
        page.wait_for_selector("#app")

        # Open settings sheet
        page.click("#btn-settings")
        page.wait_for_selector("#dlg-settings[open]")

        # Pick Left-handed
        page.click('input[name="hand"][value="left"]')
        time.sleep(0.2)

        # Check document dataset and localStorage
        assert page.evaluate("() => document.documentElement.dataset.hand") == "left"
        assert page.evaluate("() => localStorage.getItem('bridge-hand')") == "left"

        # Check sheet-actions primary button is at the left
        actions_dir = page.evaluate(
            "() => window.getComputedStyle(document.querySelector('.sheet-actions')).justifyContent"
        )
        assert actions_dir in {"flex-start", "flow-start"}

        # Close settings
        page.click('#dlg-settings button[type="submit"]')
        page.wait_for_selector("#dlg-settings", state="hidden")

        # Open a chat
        page.click("#btn-new")
        page.wait_for_selector("#dlg-new[open]")
        page.click('#dlg-new button[value="ok"]')
        page.wait_for_selector('.app[data-view="chat"]')
        time.sleep(0.3)

        # Verify bar is row-reversed (menu on left, back on right)
        bar_dir = page.evaluate(
            "() => window.getComputedStyle(document.querySelector('.pane-chat .bar')).flexDirection"
        )
        assert bar_dir == "row-reverse"

        # Verify composer is row-reversed
        comp_dir = page.evaluate(
            "() => window.getComputedStyle(document.querySelector('.composer-row')).flexDirection"
        )
        assert comp_dir == "row-reverse"

        # Switch back to right hand mode and verify
        page.click("#btn-back")
        page.wait_for_selector('.app[data-view="list"]')
        page.click("#btn-settings")
        page.wait_for_selector("#dlg-settings[open]")
        page.click('input[name="hand"][value="right"]')
        time.sleep(0.2)
        assert page.evaluate("() => document.documentElement.dataset.hand") == "right"
        assert page.evaluate("() => localStorage.getItem('bridge-hand')") == "right"

        browser.close()


def test_toolbar_positions(app_server):
    """Checks top, bottom, left, right toolbar positions and their persistence."""
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        context = browser.new_context(viewport={"width": 390, "height": 844})
        page = context.new_page()
        page.goto(f"{app_server}/app/")
        page.wait_for_selector("#app")

        # Default is top
        assert page.evaluate("() => document.documentElement.dataset.toolbar") == "top"

        # Test each position via settings
        for pos in ["bottom", "left", "right", "top"]:
            page.click("#btn-settings")
            page.wait_for_selector("#dlg-settings[open]")
            page.click(f'input[name="toolbar"][value="{pos}"]')
            time.sleep(0.2)
            assert page.evaluate("() => document.documentElement.dataset.toolbar") == pos
            assert page.evaluate("() => localStorage.getItem('bridge-toolbar')") == pos
            page.click('#dlg-settings button[type="submit"]')
            page.wait_for_selector("#dlg-settings", state="hidden")

        # Phone under 900px: test that toolbar left keeps inactive pane display:none in chat
        page.click("#btn-settings")
        page.wait_for_selector("#dlg-settings[open]")
        page.click('input[name="toolbar"][value="left"]')
        time.sleep(0.2)
        page.click('#dlg-settings button[type="submit"]')
        page.wait_for_selector("#dlg-settings", state="hidden")

        # Open chat view
        page.click("#btn-new")
        page.wait_for_selector("#dlg-new[open]")
        page.click('#dlg-new button[value="ok"]')
        page.wait_for_selector('.app[data-view="chat"]')
        time.sleep(0.3)

        # In chat view: list pane must be display: none, chat pane must be display: grid and full height
        list_disp = page.evaluate("() => window.getComputedStyle(document.querySelector('.pane-list')).display")
        chat_disp = page.evaluate("() => window.getComputedStyle(document.querySelector('.pane-chat')).display")
        chat_h = page.evaluate("() => document.querySelector('.pane-chat').getBoundingClientRect().height")
        assert list_disp == "none"
        assert chat_disp == "grid"
        assert chat_h >= 800

        # Return to list: chat pane must be display: none, list pane must be display: grid
        page.click("#btn-back")
        page.wait_for_selector('.app[data-view="list"]')
        time.sleep(0.3)
        list_disp = page.evaluate("() => window.getComputedStyle(document.querySelector('.pane-list')).display")
        chat_disp = page.evaluate("() => window.getComputedStyle(document.querySelector('.pane-chat')).display")
        assert list_disp == "grid"
        assert chat_disp == "none"

        # Restore toolbar to top
        page.click("#btn-settings")
        page.wait_for_selector("#dlg-settings[open]")
        page.click('input[name="toolbar"][value="top"]')
        time.sleep(0.2)
        page.click('#dlg-settings button[type="submit"]')
        page.wait_for_selector("#dlg-settings", state="hidden")

        browser.close()


def test_btw_queue_honoured_by_composer(app_server):
    """Checks that BTW queue on/off setting and can_btw session capability control composer behavior during active turn."""
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        context = browser.new_context(viewport={"width": 390, "height": 844})
        page = context.new_page()
        page.goto(f"{app_server}/app/")
        page.wait_for_selector("#app")

        # 1. Test session with can_btw: true (agent "grok")
        page.click("#btn-new")
        page.wait_for_selector("#dlg-new[open]")
        page.click('#dlg-new button[value="ok"]')
        page.wait_for_selector('.app[data-view="chat"]')
        time.sleep(0.3)

        # Trigger a real turn using mock delay
        page.fill("#input", "First message starting turn")
        page.click("#btn-send")
        page.wait_for_selector("#turn-poll:not([hidden])", timeout=5000)

        # With BTW on and can_btw: true, composer offers queueing
        page.fill("#input", "Queued follow-up message")
        assert not page.is_disabled("#btn-send")
        assert page.get_attribute("#btn-send", "aria-label") == "Queue message (BTW)"

        # Sending the queued message posts btw: true
        with page.expect_request(
            lambda r: "/messages" in r.url and r.method == "POST"
        ) as req_info:
            page.click("#btn-send")
        req_body = req_info.value.post_data_json
        assert req_body.get("btw") is True
        assert req_body.get("text") == "Queued follow-up message"

        # Now turn BTW off via settings and verify send is disabled during the run.
        # Remember this chat: the list's first row is not a stable identity.
        conv_id = page.evaluate("() => location.hash.replace(/^#c\\//, '')")
        assert conv_id, "chat id missing before leaving the running chat"
        page.click("#btn-back")
        page.wait_for_selector('.app[data-view="list"]')
        page.click("#btn-settings")
        page.wait_for_selector("#dlg-settings[open]")
        page.click('input[name="btw"][value="off"]')
        time.sleep(0.2)
        assert page.evaluate("() => document.documentElement.dataset.btw") == "off"
        assert page.evaluate("() => localStorage.getItem('bridge-btw')") == "0"
        page.click('#dlg-settings button[type="submit"]')
        page.wait_for_selector("#dlg-settings", state="hidden")

        # Return to the running chat by its id
        page.click(f'a.chat-row[href="#c/{conv_id}"]')
        page.wait_for_selector('.app[data-view="chat"]')
        try:
            page.wait_for_selector("#turn-poll:not([hidden])", timeout=30000)
        except PlaywrightTimeout:
            detail = page.evaluate(
                """async (id) => {
                    const poll = document.querySelector('#turn-poll');
                    let serverRunning = null;
                    try {
                        const res = await fetch('/api/v1/conversations/' + encodeURIComponent(id));
                        if (res.ok) serverRunning = !!(await res.json()).running;
                    } catch (err) {
                        serverRunning = null;
                    }
                    return {
                        pollHidden: poll ? !!poll.hidden : null,
                        serverRunning,
                        turnAlreadyFinished: serverRunning === false,
                    };
                }""",
                conv_id,
            )
            raise AssertionError(
                f"#turn-poll was still hidden 30 s after reopening chat {conv_id}. "
                f"Turn already finished: {detail.get('turnAlreadyFinished')}. "
                f"Detail: {detail}"
            ) from None
        page.fill("#input", "Hello while BTW is off")
        assert page.is_disabled("#btn-send")
        assert page.get_attribute("#btn-send", "aria-label") == "Turn running"

        # 2. Test session with can_btw: false (agent "mock")
        # Turn BTW back on in settings
        page.click("#btn-back")
        page.wait_for_selector('.app[data-view="list"]')
        page.click("#btn-settings")
        page.wait_for_selector("#dlg-settings[open]")
        page.click('input[name="btw"][value="on"]')
        time.sleep(0.2)
        page.click('#dlg-settings button[type="submit"]')
        page.wait_for_selector("#dlg-settings", state="hidden")

        # Create chat with agent "mock" (can_btw is false)
        page.click("#btn-new")
        page.wait_for_selector("#dlg-new[open]")
        page.click('input[name="agent"][value="mock"]')
        page.click('#dlg-new button[value="ok"]')
        page.wait_for_selector('.app[data-view="chat"]')
        time.sleep(0.3)

        # Trigger a real turn on mock session
        page.fill("#input", "Start mock turn")
        page.click("#btn-send")
        page.wait_for_selector("#turn-poll:not([hidden])", timeout=5000)

        # Even with bridge-btw: on, mock session cannot queue: Send must be disabled
        page.fill("#input", "Attempt queue on mock")
        assert page.is_disabled("#btn-send")
        assert page.get_attribute("#btn-send", "aria-label") == "Turn running"
        title = page.get_attribute("#btn-send", "title") or ""
        assert "cannot queue" in title

        browser.close()


def test_draft_migration_from_classic(app_server):
    """Checks that when yom-draft:{id} is absent (getItem returns null), bridge-draft-{id} is read once and migrated, but an empty saved app draft ("") is kept."""
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        context = browser.new_context(viewport={"width": 390, "height": 844})
        page = context.new_page()
        page.goto(f"{app_server}/app/")
        page.wait_for_selector("#app")

        # Create a new chat to obtain its id
        page.click("#btn-new")
        page.wait_for_selector("#dlg-new[open]")
        page.click('#dlg-new button[value="ok"]')
        page.wait_for_selector('.app[data-view="chat"]')
        time.sleep(0.3)

        # Get conversation id from URL hash or DOM
        conv_id = page.evaluate("() => location.hash.replace(/^#c\\//, '')")
        assert len(conv_id) > 0

        # Close chat to go back to list
        page.click("#btn-back")
        page.wait_for_selector('.app[data-view="list"]')

        # 1. Key absent (null): classic draft is migrated
        page.evaluate(f"""() => {{
            localStorage.setItem('bridge-draft-{conv_id}', 'Migrated classic draft message');
            for (let i = 0; i < localStorage.length; i++) {{
                const k = localStorage.key(i);
                if (k && k.includes('{conv_id}') && k.startsWith('yom-draft')) {{
                    localStorage.removeItem(k);
                }}
            }}
        }}""")

        # Reopen the chat
        page.click(f'a.chat-row[href="#c/{conv_id}"]')
        page.wait_for_selector('.app[data-view="chat"]')
        time.sleep(0.3)

        # Verify input was restored from classic draft
        restored = page.input_value("#input")
        assert restored == "Migrated classic draft message"

        # Verify yom-draft key now contains the migrated value
        yom_val = page.evaluate(f"""() => {{
            for (let i = 0; i < localStorage.length; i++) {{
                const k = localStorage.key(i);
                if (k && k.includes('{conv_id}') && k.startsWith('yom-draft')) {{
                    return localStorage.getItem(k);
                }}
            }}
            return null;
        }}""")
        assert yom_val == "Migrated classic draft message"

        # 2. Empty saved draft (""): classic draft MUST NOT overwrite it
        page.click("#btn-back")
        page.wait_for_selector('.app[data-view="list"]')
        page.evaluate(f"""() => {{
            localStorage.setItem('bridge-draft-{conv_id}', 'SHOULD NOT REPLACE EMPTY');
            for (let i = 0; i < localStorage.length; i++) {{
                const k = localStorage.key(i);
                if (k && k.includes('{conv_id}') && k.startsWith('yom-draft')) {{
                    localStorage.setItem(k, '');
                }}
            }}
        }}""")
        page.click(f'a.chat-row[href="#c/{conv_id}"]')
        page.wait_for_selector('.app[data-view="chat"]')
        time.sleep(0.3)
        assert page.input_value("#input") == ""

        # 3. Non-empty existing app draft: kept
        page.click("#btn-back")
        page.wait_for_selector('.app[data-view="list"]')
        page.evaluate(f"""() => {{
            localStorage.setItem('bridge-draft-{conv_id}', 'OLD classic draft');
            for (let i = 0; i < localStorage.length; i++) {{
                const k = localStorage.key(i);
                if (k && k.includes('{conv_id}') && k.startsWith('yom-draft')) {{
                    localStorage.setItem(k, 'KEEP existing app draft');
                }}
            }}
        }}""")
        page.click(f'a.chat-row[href="#c/{conv_id}"]')
        page.wait_for_selector('.app[data-view="chat"]')
        time.sleep(0.3)
        assert page.input_value("#input") == "KEEP existing app draft"

        browser.close()


def test_other_hosts_display_and_manage(app_server):
    """Checks that saved other-bridge hosts list is rendered and manageable in settings."""
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        context = browser.new_context(viewport={"width": 390, "height": 844})
        page = context.new_page()
        page.goto(f"{app_server}/app/")
        page.wait_for_selector("#app")

        # Seed other hosts in localStorage, including an invalid data: URL to test safe URL handling
        page.evaluate("""() => {
            const list = [
                { label: 'Workstation Workstation', url: 'https://workstation.example.net:8765' },
                { label: 'Office Mac', url: 'http://127.0.1.50:8765' },
                { label: 'Malicious Data', url: 'data:text/html,evil' }
            ];
            localStorage.setItem('bridge-other-hosts', JSON.stringify(list));
        }""")

        # Open settings
        page.click("#btn-settings")
        page.wait_for_selector("#dlg-settings[open]")

        # Check other hosts list contains the seeded items
        labels = page.eval_on_selector_all(
            "#other-hosts-list .other-bridge-link", "els => els.map(a => a.textContent)"
        )
        assert "Workstation Workstation" in labels
        assert "Office Mac" in labels
        assert "Malicious Data" in labels

        # Ensure safe URL enforcement: data: URL must NOT have an href attribute
        data_link = page.locator("#other-hosts-list .other-bridge-link", has_text="Malicious Data")
        assert not data_link.get_attribute("href")

        # Verify Hand hint text does not claim Stop moves to thumb (AB-D40)
        hand_hint = page.locator("#dlg-settings .field:has(input[name='hand']) .hint").text_content()
        assert "Moves Send and menus to that thumb." in hand_hint
        assert "Stop" not in hand_hint

        # Verify test fixture theme "every-variant" is excluded from user theme picker
        assert page.locator('#theme-grid label[data-theme="every-variant"]').count() == 0
        assert page.locator('#theme-grid label[data-theme="classic"]').count() == 1

        # Remove one host
        page.click('#other-hosts-list li:first-child .btn-remove-host')
        time.sleep(0.2)
        remaining = page.eval_on_selector_all(
            "#other-hosts-list .other-bridge-link", "els => els.map(a => a.textContent)"
        )
        assert len(remaining) == 2
        assert "Office Mac" in remaining
        assert "Malicious Data" in remaining
        assert "Workstation Workstation" not in remaining

        # Add a new host via form
        page.fill("#other-host-label", "Server Primary")
        page.fill("#other-host-url", "https://server.example.com:8765")
        page.click("#btn-add-host")
        time.sleep(0.2)

        updated_labels = page.eval_on_selector_all(
            "#other-hosts-list .other-bridge-link", "els => els.map(a => a.textContent)"
        )
        assert "Server Primary" in updated_labels

        browser.close()


def test_touch_targets_44px(app_server):
    """Checks that interactive touch targets in settings and toolbar are at least 44px."""
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        context = browser.new_context(viewport={"width": 390, "height": 844}, has_touch=True)
        page = context.new_page()
        page.goto(f"{app_server}/app/")
        page.wait_for_selector("#app")

        # Check bar buttons
        for sel in ["#btn-settings", "#btn-new"]:
            box = page.locator(sel).bounding_box()
            assert box is not None
            assert box["height"] >= 43.5, f"{sel} height < 44px"

        # Open settings
        page.click("#btn-settings")
        page.wait_for_selector("#dlg-settings[open]")

        # Check radio labels in Toolbar, Hand, BTW queue
        for name in ["toolbar", "hand", "btw"]:
            labels = page.locator(f'.seg label:has(input[name="{name}"])')
            count = labels.count()
            assert count > 0
            for i in range(count):
                box = labels.nth(i).bounding_box()
                assert box is not None
                assert box["height"] >= 43.5, f"{name} option {i} height < 44px"

        browser.close()


def test_narrow_phone_320px_font22(app_server):
    """Checks layout and preferences at 320px viewport with font size 22px."""
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        context = browser.new_context(viewport={"width": 320, "height": 568}, has_touch=True)
        page = context.new_page()
        page.goto(f"{app_server}/app/")
        page.wait_for_selector("#app")

        # Set font size 22px
        page.evaluate("() => { document.documentElement.style.fontSize = '22px'; }")

        # Open chat
        page.click("#btn-new")
        page.wait_for_selector("#dlg-new[open]")
        page.click('#dlg-new button[value="ok"]')
        page.wait_for_selector('.app[data-view="chat"]')
        time.sleep(0.3)

        # Check composer layout at 320px font 22 with right hand
        page.evaluate("() => { document.documentElement.dataset.hand = 'right'; }")
        time.sleep(0.2)
        send_box = page.locator("#btn-send").bounding_box()
        assert send_box is not None
        assert send_box["height"] >= 43.5

        # Check composer layout with left hand
        page.evaluate("() => { document.documentElement.dataset.hand = 'left'; }")
        time.sleep(0.2)
        send_box_left = page.locator("#btn-send").bounding_box()
        assert send_box_left is not None
        assert send_box_left["height"] >= 43.5

        # Check toolbar bottom
        page.evaluate("() => { document.documentElement.dataset.toolbar = 'bottom'; }")
        time.sleep(0.2)
        bar_box = page.locator(".pane-chat > .bar").bounding_box()
        comp_box = page.locator(".pane-chat > .composer").bounding_box()
        assert bar_box is not None and comp_box is not None
        assert bar_box["y"] >= comp_box["y"], "bar must be at bottom under composer"

        browser.close()


def test_desktop_1280x800(app_server):
    """Checks dual-pane layout at 1280x800 desktop viewport across toolbar modes."""
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        context = browser.new_context(viewport={"width": 1280, "height": 800})
        page = context.new_page()
        page.goto(f"{app_server}/app/")
        page.wait_for_selector("#app")

        # In 1280x800, both pane-list and pane-chat are displayed
        list_vis = page.is_visible(".pane-list")
        chat_vis = page.is_visible(".pane-chat")
        assert list_vis and chat_vis, "Both panes must be visible on 1280px desktop"

        # Check toolbar bottom in desktop view
        page.evaluate("() => { document.documentElement.dataset.toolbar = 'bottom'; }")
        time.sleep(0.2)
        list_bar_box = page.locator(".pane-list > .bar").bounding_box()
        chat_bar_box = page.locator(".pane-chat > .bar").bounding_box()
        assert list_bar_box is not None and chat_bar_box is not None
        assert list_bar_box["y"] > 500
        assert chat_bar_box["y"] > 500

        # Check toolbar left in desktop view
        page.evaluate("() => { document.documentElement.dataset.toolbar = 'left'; }")
        time.sleep(0.2)
        assert page.evaluate("() => document.documentElement.dataset.toolbar") == "left"

        browser.close()
