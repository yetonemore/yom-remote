"""Tests for /app/ APK hooks (unified-ui step 1).

Verifies that the /app/ shell satisfies existing Android APK hooks:
1. label.attach-menu-item[for] linked to photo (image/*) and file inputs.
2. fillApkMachines feeding the #machine-pick control and calling YomrShell.switchMachine.
3. wrapChatLinks wrapping bubble URLs into a.chat-link, and calling YomrShell.openExternal on click.
4. .chat-title-surface element reflecting the active chat agent / surface.
5. Everything is a no-op in a plain browser where YomrShell is absent.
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
    data_dir = tmp_path_factory.mktemp("app_hooks_data")
    port = _free_port()
    base = f"http://127.0.0.1:{port}"
    env = {
        **os.environ,
        "PYTHONPATH": str(ROOT / "src"),
        "BRIDGE_PROVIDER_MODE": "mock",
        "BRIDGE_DATA_DIR": str(data_dir / "data"),
    }
    proc = subprocess.Popen(
        [sys.executable, str(ROOT / "scripts" / "ui-check" / "slow_mock_app.py"),
         "serve", "--host", "127.0.0.1", "--port", str(port)],
        env=env, cwd=str(data_dir),
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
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


def test_plain_browser_no_op_when_yomrshell_absent(app_server):
    """In a plain browser (YomrShell absent), APK hooks must be no-ops."""
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page()
        page.goto(f"{app_server}/app/")
        page.wait_for_selector("#app")

        # Verify YomrShell is absent
        assert page.evaluate("typeof YomrShell === 'undefined'")

        # Calling fillApkMachines directly returns false and does not touch machine control
        res = page.evaluate("window.fillApkMachines()")
        assert res is False
        assert page.is_visible("#machine-name")
        assert not page.is_visible("#machine-pick")

        # openChatLink returns false when YomrShell is absent
        open_res = page.evaluate("window.openChatLink('https://example.com/test')")
        assert open_res is False

        # .chat-title-surface element exists in DOM and is empty when no chat open
        surface_text = page.evaluate(
            "(function(){var e=document.querySelector('.chat-title-surface');return e?e.textContent.trim():'';})()"
        )
        assert surface_text == ""

        browser.close()


def test_attach_menu_labels_and_file_inputs(app_server):
    """Checks label.attach-menu-item[for] links to gallery-input and files-input."""
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page()
        page.goto(f"{app_server}/app/")
        page.wait_for_selector("#app")

        # Open the + menu dialog
        page.click("#btn-plus")
        page.wait_for_selector("#dlg-plus[open]")

        # 1. Check labels and attributes
        gallery_label = page.query_selector('label.attach-menu-item[for="gallery-input"]')
        assert gallery_label is not None
        assert gallery_label.inner_text().strip() in ("Gallery", "Photos", "Photo")

        files_label = page.query_selector('label.attach-menu-item[for="files-input"]')
        assert files_label is not None
        assert files_label.inner_text().strip() in ("Files", "Attach files")

        # 2. Check the input elements
        gallery_input = page.query_selector("#gallery-input")
        assert gallery_input is not None
        assert "image/*" in (gallery_input.get_attribute("accept") or "")

        files_input = page.query_selector("#files-input")
        assert files_input is not None
        assert ".txt" in (files_input.get_attribute("accept") or "")

        # 3. Simulate APK attachPickerJs injection and clicking the label
        page.evaluate("""() => {
            if (!window.__yomrAndroidPicker) {
                window.__yomrAndroidPicker = true;
                document.addEventListener('click', function(ev) {
                    var t = ev.target;
                    var label = t && t.closest ? t.closest('label.attach-menu-item[for]') : null;
                    if (!label) return;
                    var input = document.getElementById(label.getAttribute('for'));
                    if (!input || input.type !== 'file') return;
                    ev.preventDefault(); ev.stopPropagation();
                    window.__lastPickerClicked = input.id;
                    input.click();
                }, true);
            }
        }""")

        with page.expect_file_chooser() as fc_info:
            page.click('label.attach-menu-item[for="gallery-input"]')
        assert page.evaluate("window.__lastPickerClicked") == "gallery-input"
        assert fc_info.value is not None

        # 4. Check that feeding files closes dlg-plus and populates #attach-list
        fc_info.value.set_files([
            {"name": "test_photo.png", "mimeType": "image/png", "buffer": b"\x89PNG\r\n\x1a\n"}
        ])
        page.wait_for_selector("#attach-list .attach-chip")
        assert page.query_selector("#dlg-plus[open]") is None
        assert "test_photo.png" in page.inner_text("#attach-list")

        browser.close()


def test_apk_machines_switching_hook(app_server):
    """Checks fillApkMachines populates #machine-pick and calls YomrShell.switchMachine."""
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page()
        page.goto(f"{app_server}/app/")
        page.wait_for_selector("#app")

        # Inject fake YomrShell and __yomrMachines before or during page
        page.evaluate("""() => {
            window.__switchedMachine = null;
            window.YomrShell = {
                listMachines: function() {
                    return JSON.stringify([
                        {id: "mach-server", name: "Server", url: "http://127.0.0.1:8765", current: true, status: "online"},
                        {id: "mach-workstation", name: "Workstation", url: "http://127.0.0.1:8766", current: false, status: "online"},
                        {id: "mach-mac", name: "Mac", url: "http://127.0.0.1:8767", current: false, status: "offline"}
                    ]);
                },
                switchMachine: function(id) {
                    window.__switchedMachine = id;
                },
                openExternal: function(url) {
                    window.__openedExternal = url;
                }
            };
            window.__yomrMachines = JSON.parse(window.YomrShell.listMachines());
            window.fillApkMachines();
        }""")

        # Verify #machine-pick is now visible and #machine-name hidden
        assert page.is_visible("#machine-pick")
        assert not page.is_visible("#machine-name")

        # Options in machine-pick
        options = page.eval_on_selector_all("#machine-pick option", "opts => opts.map(o => ({val: o.value, text: o.textContent}))")
        assert len(options) == 3
        assert options[0]["val"] == "mach-server"
        assert options[0]["text"] == "Server"
        assert options[1]["val"] == "mach-workstation"
        assert options[1]["text"] == "Workstation"
        assert "mach-mac" in options[2]["val"]
        assert "offline" in options[2]["text"]

        # Current selection is Server
        assert page.input_value("#machine-pick") == "mach-server"

        # Change selection to Workstation and verify switchMachine was called
        page.select_option("#machine-pick", "mach-workstation")
        assert page.evaluate("window.__switchedMachine") == "mach-workstation"

        browser.close()


def test_wrap_chat_links_and_open_external(app_server):
    """Checks wrapChatLinks wraps URLs in bubble text and delegates to YomrShell.openExternal."""
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page()
        page.goto(f"{app_server}/app/")
        page.wait_for_selector("#app")

        # Install fake YomrShell
        page.evaluate("""() => {
            window.__openedExternal = null;
            window.YomrShell = {
                openExternal: function(url) {
                    window.__openedExternal = url;
                }
            };
        }""")

        # Add a test bubble with raw text and code URLs
        page.evaluate("""() => {
            const list = document.getElementById('msg-list');
            const b = document.createElement('div');
            b.className = 'bubble bubble-agent';
            const body = document.createElement('div');
            body.className = 'bubble-body bubble-content';
            const p = document.createElement('p');
            p.textContent = 'Here is a link: https://google.com/search and inline code `https://github.com`!';
            body.appendChild(p);
            b.appendChild(body);
            list.appendChild(b);
            window.wrapChatLinks(b);
        }""")

        # Verify chat-links created
        links = page.eval_on_selector_all("#msg-list a.chat-link", "els => els.map(a => a.href)")
        assert len(links) == 2
        assert "https://google.com/search" in links[0]
        assert "https://github.com" in links[1]

        # Click the link and check YomrShell.openExternal was called
        page.click("#msg-list a.chat-link")
        opened = page.evaluate("window.__openedExternal")
        assert opened == "https://google.com/search"

        browser.close()


def test_chat_title_surface_hook(app_server):
    """Checks that .chat-title-surface exists and updates when a chat is opened."""
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        # Phone viewport so back button is visible and pane-chat toggles
        page = browser.new_page(viewport={"width": 390, "height": 844})
        page.goto(f"{app_server}/app/")
        page.wait_for_selector("#app")

        # Before opening a chat, .chat-title-surface is empty
        surface_empty = page.evaluate(
            "(function(){var e=document.querySelector('.chat-title-surface');return e?e.textContent.trim():'';})()"
        )
        assert surface_empty == ""

        # Create a new chat
        page.click("#btn-new")
        page.wait_for_selector("#dlg-new[open]")
        page.click('#dlg-new button[value="ok"]')

        # Wait for chat pane to be visible
        page.wait_for_selector('.app[data-view="chat"]')
        time.sleep(0.5)

        # Check .chat-title-surface now reflects the agent surface
        surface_title = page.evaluate(
            "(function(){var e=document.querySelector('.chat-title-surface');return e?e.textContent.trim():'';})()"
        )
        assert len(surface_title) > 0
        assert any(k in surface_title for k in ("Grok", "Claude", "grok", "mock"))

        # Back to list
        page.click("#btn-back")
        page.wait_for_selector('.app[data-view="list"]')

        # .chat-title-surface is empty again
        surface_closed = page.evaluate(
            "(function(){var e=document.querySelector('.chat-title-surface');return e?e.textContent.trim():'';})()"
        )
        assert surface_closed == ""

        browser.close()
