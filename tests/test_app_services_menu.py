"""CR50: Services menu in the shared app, fed by the Gateway's meta.services.

The Gateway serves GET /yomg/v1/meta with `services` = Fleet (/app/),
Status (/), then one row per registered suite service
({id, name, href, icon, available}). When running under the Gateway
(`data-yomg="1"`), the shared app renders every service except the current app
itself in a Services entry. Nothing here names a service: a row appears
because the Gateway sent it.

A real bridge cannot answer /yomg/v1/meta (the Gateway does) and a real
Gateway is out of scope for this repo, so the tests run the real /app/
markup, JS and CSS in Chromium and answer the Gateway endpoints from the page
(page.route) — the exact request shape the app sees under the Gateway.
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

pytest.importorskip("playwright.sync_api")
from playwright.sync_api import sync_playwright  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "src" / "agent_bridge" / "web" / "static" / "app"

FLEET = {"id": "fleet", "name": "Fleet", "href": "/app/", "icon": "machines", "available": True}
STATUS = {"id": "status", "name": "Status", "href": "/", "icon": "status", "available": True}
CONFERENCE = {"id": "conference", "name": "Conference", "href": "/s/conference/", "icon": "door", "available": True}
ROOM = {"id": "control-room", "name": "Control Room", "href": "/s/control-room/", "icon": "control", "available": True}
OFFLINE = {"id": "tasks", "name": "Task Tracker", "href": "/s/tasks/", "icon": "tasks", "available": False}
DYNAMIC = {"id": "notebooks", "name": "Notebooks", "href": "/s/notebooks/", "icon": "unknown-token", "available": True}

PHONE_UA = (
    "Mozilla/5.0 (Linux; Android 14; Pixel 7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/125.0 Mobile Safari/537.36"
)

META_STUBS = {
    "zero": [],
    "self_only": [FLEET],
    "one": [FLEET, CONFERENCE],
    "three": [FLEET, STATUS, CONFERENCE, ROOM],
    "unavailable": [FLEET, STATUS, CONFERENCE, ROOM, OFFLINE],
}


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
    raise AssertionError(f"server never became healthy at {url}")


@pytest.fixture(scope="module")
def app_server(tmp_path_factory):
    data_dir = tmp_path_factory.mktemp("services_data")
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
        except subprocess.TimeoutExpired:
            proc.kill()


def _gateway_meta(services):
    return {"instance": "server", "capabilities": [], "services": services}


def _route_gateway(page, base, services):
    """Answer the Gateway endpoints the app calls in YOMG mode."""
    page.route(
        f"{base}/yomg/v1/meta",
        lambda r: r.fulfill(
            status=200, content_type="application/json", body=json.dumps(_gateway_meta(services)),
        ),
    )
    page.route(
        f"{base}/phone/v1/machines",
        lambda r: r.fulfill(status=200, content_type="application/json", body=json.dumps({"machines": []})),
    )
    page.route(
        f"{base}/yomg/v1/prefs/appearance",
        lambda r: r.fulfill(status=200, content_type="application/json",
                            body=json.dumps({"updated": None, "default": {}, "machines": {}})),
    )


def _open_gateway_page(browser, base, services, phone=False, width=390, height=844):
    """The real /app/ page answered as the Gateway would: index.html with
    data-yomg="1" (what the Gateway's shared_ui.py does), meta.services from
    the stub, empty machines list."""
    if phone:
        ctx = browser.new_context(
            viewport={"width": width, "height": height}, has_touch=True,
            user_agent=PHONE_UA, is_mobile=True,
        )
    else:
        ctx = browser.new_context(viewport={"width": width, "height": height})
    page = ctx.new_page()

    def handle_index(route):
        resp = route.fetch()
        html = resp.text().replace('<html lang="en" ', '<html lang="en" data-yomg="1" ', 1)
        route.fulfill(
            status=200, body=html,
            headers={**resp.headers, "content-type": "text/html; charset=utf-8"},
        )

    page.route(f"{base}/app/", handle_index)
    _route_gateway(page, base, services)
    page.goto(f"{base}/app/")
    page.wait_for_selector("#app")
    return ctx, page


def _wait_services_entry(page, total=None):
    page.wait_for_function(
        """([want]) => {
            const n = document.getElementById('nav-services');
            const b = document.getElementById('btn-services');
            const rows = document.querySelectorAll('#services-list .services-row').length;
            const ok = want === null ? rows > 0 : rows === want;
            return !!n && !n.hidden && !!b && !b.hidden && ok;
        }""",
        arg=[total],
        timeout=10000,
    )


def _show_variant_nav(page, variant="bottom-tabs"):
    """Classic's nav slot is top-bar: .nav is hidden and the list's own
    toolbar is the navigation. Bottom tabs and side rail are layout variants."""
    page.evaluate("(v) => { document.documentElement.dataset.vNav = v; }", variant)
    page.wait_for_function("() => getComputedStyle(document.querySelector('.nav')).display !== 'none'")


# ---------------------------------------------------------------------------


def test_markup_has_one_hidden_services_entry():
    html = (APP / "index.html").read_text(encoding="utf-8")
    assert html.count('id="nav-services"') == 1
    assert html.count('id="btn-services"') == 1
    assert html.count('id="dlg-services"') == 1
    assert html.count('id="services-list"') == 1
    assert '<ul class="services-list" id="services-list" aria-labelledby="services-title"></ul>' in html
    dlg_tag = html.split('id="dlg-services"', 1)[1].split(">", 1)[0]
    assert 'closedby="any"' in dlg_tag
    assert 'aria-labelledby="services-title"' in dlg_tag
    dlg_block = html.split('id="dlg-services"', 1)[1].split("</dialog>", 1)[0]
    assert "gateway" not in dlg_block.lower()
    for entry in ("nav-services", "btn-services"):
        tag = html.split(f'id="{entry}"', 1)[1].split(">", 1)[0]
        assert "hidden" in tag, f"{entry} must start hidden"
        assert 'aria-haspopup="dialog"' in tag


def test_zero_and_self_only_services_hide_entry(app_server):
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        for key in ("zero", "self_only"):
            ctx, page = _open_gateway_page(browser, app_server, META_STUBS[key])
            try:
                page.wait_for_timeout(800)
                assert page.evaluate("document.documentElement.dataset.yomg") == "1"
                assert page.locator("#nav-services").is_hidden(), key
                assert page.locator("#btn-services").is_hidden(), key
                assert page.evaluate("document.querySelectorAll('#services-list .services-row').length") == 0
            finally:
                ctx.close()
        browser.close()


def test_one_service_opens_in_same_webview(app_server):
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        ctx, page = _open_gateway_page(browser, app_server, META_STUBS["one"])
        try:
            _wait_services_entry(page, total=1)
            page.click("#btn-services")
            page.wait_for_selector("#dlg-services[open]")
            rows = page.locator("#services-list .services-row")
            assert rows.count() == 1
            assert rows.nth(0).locator(".action-label").inner_text() == "Conference"
            assert rows.nth(0).get_attribute("href") == "/s/conference/"
            assert rows.nth(0).get_attribute("target") is None
            page.route(
                f"{app_server}/s/conference/",
                lambda r: r.fulfill(status=200, content_type="text/html", body="<h1>Conference</h1>"),
            )
            rows.nth(0).click()
            page.wait_for_url(f"{app_server}/s/conference/")
            assert page.locator("h1").inner_text() == "Conference"
        finally:
            ctx.close()
            browser.close()


def test_three_services_in_gateway_order_and_generic_new_service(app_server):
    services = [*META_STUBS["three"], DYNAMIC, {"id": "bad", "name": "Bad", "href": "javascript:alert(1)"}]
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        ctx, page = _open_gateway_page(browser, app_server, services)
        try:
            # Fleet (/app/) is excluded as current app; javascript: href is dropped.
            _wait_services_entry(page, total=4)
            page.click("#btn-services")
            page.wait_for_selector("#dlg-services[open]")
            rows = page.locator("#services-list .services-row")
            assert rows.count() == 4
            assert [rows.nth(i).locator(".action-label").inner_text() for i in range(4)] == [
                "Status", "Conference", "Control Room", "Notebooks",
            ]
            assert [rows.nth(i).get_attribute("href") for i in range(4)] == [
                "/", "/s/conference/", "/s/control-room/", "/s/notebooks/",
            ]
            # Same origin, so the YOMG WebView keeps the navigation in place.
            assert page.evaluate(
                "() => new URL(document.querySelector('[data-service-id=\"conference\"]').href,"
                " location.href).origin === location.origin"
            )
        finally:
            ctx.close()
            browser.close()


def test_unavailable_service_greyed_with_offline_note(app_server):
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        ctx, page = _open_gateway_page(browser, app_server, META_STUBS["unavailable"])
        try:
            # Fleet excluded -> 4 rows rendered: Status, Conference, Control Room, Task Tracker.
            _wait_services_entry(page, total=4)
            page.click("#btn-services")
            page.wait_for_selector("#dlg-services[open]")
            rows = page.locator("#services-list .services-row")
            assert rows.count() == 4
            off = rows.nth(3)
            assert off.get_attribute("data-service-id") == "tasks"
            assert off.get_attribute("role") == "link"
            assert off.get_attribute("href") is None
            assert off.get_attribute("aria-disabled") == "true"
            assert off.evaluate("(el) => el.tabIndex >= 0")
            assert "offline" in off.locator(".services-offline").inner_text().lower()
            assert page.evaluate(
                "([a, b]) => getComputedStyle(a).color !== getComputedStyle(b).color",
                [off.element_handle(), rows.nth(0).element_handle()],
            ), "unavailable row should use the dimmed ink"
            # Neither tap nor Enter on an unavailable row navigates.
            before = page.evaluate("location.href")
            off.click(force=True)
            off.focus()
            page.keyboard.press("Enter")
            page.wait_for_timeout(200)
            assert page.evaluate("location.href") == before
            # The available neighbours are normal, focusable links.
            first = rows.nth(0)
            assert first.get_attribute("aria-disabled") is None
            assert first.evaluate("(el) => el.tabIndex >= 0")
        finally:
            ctx.close()
            browser.close()


def test_services_44px_targets_and_themes_on_phone(app_server):
    """Phone first: 44 px targets under a coarse pointer, no overflow in light/dark/YOM themes."""
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        ctx, page = _open_gateway_page(browser, app_server, META_STUBS["unavailable"], phone=True, width=320, height=640)
        try:
            assert page.evaluate("matchMedia('(pointer: coarse)').matches")
            _wait_services_entry(page, total=4)
            assert page.locator("#btn-services").bounding_box()["height"] >= 44
            for theme_mode in ("classic-dark", "classic-light", "every-variant"):
                if theme_mode == "classic-dark":
                    page.evaluate("() => { document.documentElement.dataset.scheme = 'dark'; }")
                elif theme_mode == "classic-light":
                    page.evaluate("() => { document.documentElement.dataset.scheme = 'light'; }")
                else:
                    page.evaluate(
                        """() => {
                            localStorage.setItem('yom-appearance', JSON.stringify({
                                default: { theme: 'every-variant', scheme: 'dracula', font: 22, density: 'comfortable' },
                                machines: {}
                            }));
                        }"""
                    )
                    page.reload()
                    page.wait_for_selector("#app")
                    _wait_services_entry(page, total=4)
                    page.wait_for_function("() => document.documentElement.dataset.uiTheme === 'every-variant'")

                assert page.evaluate("document.documentElement.scrollWidth <= document.documentElement.clientWidth"), theme_mode
                if page.locator("#nav-services").is_visible():
                    assert page.locator("#nav-services").bounding_box()["height"] >= 44, theme_mode
                    opener = "#nav-services"
                else:
                    opener = "#btn-services"
                page.click(opener)
                page.wait_for_selector("#dlg-services[open]")
                heights = page.evaluate(
                    "[...document.querySelectorAll('#services-list .services-row')]"
                    ".map((r) => r.getBoundingClientRect().height)"
                )
                assert len(heights) == 4 and all(h >= 44 for h in heights), (theme_mode, heights)
                close_box = page.locator("#dlg-services button[value='cancel']").bounding_box()
                assert close_box["height"] >= 44
                assert close_box["y"] + close_box["height"] <= 640
                assert page.evaluate("document.documentElement.scrollWidth <= document.documentElement.clientWidth"), theme_mode
                page.keyboard.press("Escape")
                page.wait_for_selector("#dlg-services", state="hidden")
        finally:
            ctx.close()
            browser.close()


def test_services_entry_in_nav_and_keyboard_light_dismiss(app_server):
    """The nav slot: Services entry in bottom-tabs and side-rail, keyboard Enter/Escape and backdrop dismiss."""
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        ctx, page = _open_gateway_page(browser, app_server, META_STUBS["three"])
        try:
            _wait_services_entry(page, total=3)
            for nav_variant in ("bottom-tabs", "side-rail"):
                _show_variant_nav(page, nav_variant)
                entry = page.locator("#nav-services")
                assert entry.is_visible()
                assert entry.locator(".nav-label").inner_text() == "Services"
                assert entry.locator(".nav-glyph-text").inner_text().strip() != ""
                assert entry.get_attribute("aria-haspopup") == "dialog"
            _show_variant_nav(page, "bottom-tabs")
            page.focus("#nav-services")
            page.keyboard.press("Enter")
            page.wait_for_selector("#dlg-services[open]")
            assert page.locator("#services-list .services-row").count() == 3
            page.keyboard.press("Escape")
            page.wait_for_selector("#dlg-services", state="hidden")
            assert page.evaluate("document.activeElement && document.activeElement.id") == "nav-services"
            # Backdrop tap (closedby="any") dismisses the sheet too.
            page.click("#nav-services")
            page.wait_for_selector("#dlg-services[open]")
            page.mouse.click(5, 5)
            page.wait_for_selector("#dlg-services", state="hidden")
        finally:
            ctx.close()
            browser.close()


def test_services_glyph_is_real_text(app_server):
    """Rule 11: each row's glyph is real text, not a painted box."""
    services = [FLEET, STATUS, CONFERENCE, DYNAMIC]
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        ctx, page = _open_gateway_page(browser, app_server, services)
        try:
            _wait_services_entry(page, total=3)
            page.click("#btn-services")
            page.wait_for_selector("#dlg-services[open]")
            glyphs = page.locator("#services-list .services-row .services-glyph-text")
            assert glyphs.count() == 3
            assert [glyphs.nth(i).inner_text() for i in range(3)] == ["◎", "◉", "◆"]
            for i in range(3):
                assert glyphs.nth(i).evaluate(
                    "(el) => el.textContent.length > 0 && el.offsetWidth > 0"
                    " && getComputedStyle(el).fontSize !== '0px'"
                )
            assert page.locator("#nav-services use").get_attribute("href").endswith("#nav-list")
        finally:
            ctx.close()
            browser.close()


def test_direct_machine_view_shows_nothing_new(app_server):
    """No data-yomg="1" (direct on a bridge): no Services entry, no Gateway
    meta call, empty sheet."""
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        ctx = browser.new_context(viewport={"width": 390, "height": 844})
        page = ctx.new_page()
        meta_calls = []
        page.on("request", lambda r: meta_calls.append(r.url) if "/yomg/v1/" in r.url else None)
        try:
            page.goto(f"{app_server}/app/")
            page.wait_for_selector("#app")
            page.wait_for_timeout(800)
            assert page.evaluate("document.documentElement.dataset.yomg") is None
            assert page.locator("#nav-services").is_hidden()
            assert page.locator("#btn-services").is_hidden()
            assert page.evaluate("document.querySelectorAll('#services-list .services-row').length") == 0
            assert meta_calls == []
        finally:
            ctx.close()
            browser.close()
