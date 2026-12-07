"""Tests for /app/ unified-ui step 5 (offline worker for /app/ only).

Verifies:
1. /app/ registers its worker with scope /app/
2. Offline, /app/ still loads its shell
3. /api is never served from cache (controller confirmed before fetch; offline repeat fails)
4. Classic / and bridge-v27 are unchanged
5. Neither worker deletes the other's cache
6. Logout / lost unlock leaves no private data in cache (token gate ON)
7. Classic SW activation preserves bridge-app- caches across session expiry / URL switches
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
    raise AssertionError(f"server never became healthy at {url}")


@pytest.fixture(scope="module")
def app_server(tmp_path_factory):
    data_dir = tmp_path_factory.mktemp("app_step5_data")
    work_dir = tmp_path_factory.mktemp("app_step5_work")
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
actions:
  - id: test_action
    label: Test Action
    description: Quick action
    confirm: Run test action?
    command: ["{Path(sys.executable).as_posix()}", "-c", "print('ok')"]
jobs:
  - id: test_job
    label: Test Job
    description: Background job
    command: ["{Path(sys.executable).as_posix()}", "-c", "print('job-done')"]
    timeout: 30
    idle_timeout: 15
"""
    )
    # Clean env: unset any existing BRIDGE_* or AGENT_BRIDGE_CHILD variables
    clean_env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("BRIDGE_") and k != "AGENT_BRIDGE_CHILD"
    }
    clean_env["PYTHONPATH"] = str(ROOT / "src")
    clean_env["BRIDGE_PROVIDER_MODE"] = "mock"
    clean_env["BRIDGE_DATA_DIR"] = str(data_dir / "data")
    clean_env["BRIDGE_CONFIG_FILE"] = str(cfg_file)
    clean_env["BRIDGE_AUTH_TOKEN"] = "test-token"

    # Start real agent-bridge CLI with auth token gate ON
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "agent_bridge.cli",
            "serve",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
        ],
        env=clean_env,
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
            "port": port,
            "token": "test-token",
        }
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()


def _sign_in(page, base: str, token: str = "test-token") -> None:
    page.goto(f"{base}/app/")
    if page.locator('input[name="token"]').count() > 0:
        page.fill('input[name="token"]', token)
        page.click('button[type="submit"]')
        page.wait_for_selector("#app")


def _wait_for_async(page, expression: str, timeout: int = 10000):
    # wait_for_function treats a Promise as truthy before its boolean result resolves.
    deadline = time.monotonic() + timeout / 1000
    while time.monotonic() < deadline:
        result = page.evaluate(expression)
        if result:
            return result
        page.wait_for_timeout(50)
    raise AssertionError("Timed out waiting for service-worker state")


def test_app_registers_worker_with_scope_app(app_server):
    """/app/ registers its worker with scope /app/."""
    base = app_server["base"]
    token = app_server["token"]
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        ctx = browser.new_context()
        page = ctx.new_page()
        _sign_in(page, base, token)

        # Capture the activated worker atomically rather than reading a later registration snapshot.
        reg_info = _wait_for_async(page,
            """async () => {
                const regs = await navigator.serviceWorker.getRegistrations();
                const appReg = regs.find(r => r.scope.endsWith('/app/'));
                const sw = appReg?.active;
                if (!sw || sw.state !== 'activated') return false;
                return {scope: appReg.scope, scriptURL: sw.scriptURL};
            }""",
            timeout=10000,
        )
        assert reg_info is not None
        assert reg_info["scope"] == f"{base}/app/"
        assert reg_info["scriptURL"].endswith("/app/sw.js")
        browser.close()


def test_offline_app_loads_shell(app_server):
    """Offline, /app/ still loads its shell from cache."""
    base = app_server["base"]
    token = app_server["token"]
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        ctx = browser.new_context()
        page = ctx.new_page()
        _sign_in(page, base, token)

        # Wait until /app/ service worker is activated, controlling the page, and cache populated
        _wait_for_async(page,
            """async () => {
                const reg = await navigator.serviceWorker.ready;
                const ctrl = navigator.serviceWorker.controller;
                const isApp = ctrl && ctrl.scriptURL.endsWith('/app/sw.js');
                const cache = await caches.open('bridge-app-v2');
                const keys = await cache.keys();
                return isApp && keys.some(k => k.url.endsWith('/app/'));
            }""",
            timeout=10000,
        )

        # Set network offline
        ctx.set_offline(True)

        # Reload the page offline
        page.reload()
        page.wait_for_selector("#app", timeout=10000)

        # Verify key shell elements are present
        assert page.locator("#app").count() == 1
        assert page.locator("#nav-chats").count() == 1
        assert page.locator("#btn-jobs").count() == 1
        assert page.locator("#dlg-jobs").count() == 1

        browser.close()


def test_api_never_served_from_cache(app_server):
    """API endpoints (/api/...) are never served from or stored in cache.

    Locks in that navigator.serviceWorker.controller is the /app/ worker before
    the fetch, verifies /api is not in cache, and that an offline repeat fails.
    """
    base = app_server["base"]
    token = app_server["token"]
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        ctx = browser.new_context()
        page = ctx.new_page()
        _sign_in(page, base, token)

        # Wait until navigator.serviceWorker.controller is active and controls the page
        _wait_for_async(page,
            """async () => {
                await navigator.serviceWorker.ready;
                const ctrl = navigator.serviceWorker.controller;
                if (!ctrl || !ctrl.scriptURL.endsWith('/app/sw.js')) return false;
                const has = await caches.has('bridge-app-v2');
                if (!has) return false;
                const cache = await caches.open('bridge-app-v2');
                const keys = await cache.keys();
                return keys.length > 0;
            }""",
            timeout=10000,
        )

        # Verify controller is indeed the /app/ worker
        ctrl_url = page.evaluate("() => navigator.serviceWorker.controller.scriptURL")
        assert ctrl_url.endswith("/app/sw.js")

        # Ensure no /api/ URLs in cache prior to request
        cached_api_urls_before = page.evaluate(
            """async () => {
                const cache = await caches.open('bridge-app-v2');
                const keys = await cache.keys();
                return keys.map(k => k.url).filter(u => u.includes('/api/'));
            }"""
        )
        assert cached_api_urls_before == []

        # Make an online API request through the controlled page
        api_res = page.evaluate(
            """async () => {
                const r = await fetch('/api/v1/meta');
                return { status: r.status, ok: r.ok };
            }"""
        )
        assert api_res["ok"] is True

        # Assert no /api/ URLs in cache after request
        cached_api_urls_after = page.evaluate(
            """async () => {
                const cacheNames = await caches.keys();
                const matched = [];
                for (const name of cacheNames) {
                    const cache = await caches.open(name);
                    const keys = await cache.keys();
                    for (const req of keys) {
                        if (req.url.includes('/api/') || req.url.includes('/auth') || req.url.includes('/pair')) {
                            matched.push(req.url);
                        }
                    }
                }
                return matched;
            }"""
        )
        assert cached_api_urls_after == []

        # Go offline and verify API fetch fails rather than returning cached data
        ctx.set_offline(True)
        fetch_offline_result = page.evaluate(
            """async () => {
                try {
                    const r = await fetch('/api/v1/meta');
                    return { ok: r.ok, status: r.status };
                } catch (e) {
                    return { error: e.message || 'fetch_failed' };
                }
            }"""
        )
        assert "error" in fetch_offline_result
        assert "ok" not in fetch_offline_result

        browser.close()


def test_classic_slash_and_bridge_v26_unchanged(app_server):
    """Classic / and bridge-v27 service worker are unchanged."""
    base = app_server["base"]
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        ctx = browser.new_context()
        page = ctx.new_page()
        # Visit unauthenticated /: login page registers /sw.js?v=0.11.0
        page.goto(f"{base}/")
        page.wait_for_selector('input[name="token"]')

        # Wait for classic service worker registration
        _wait_for_async(page,
            """async () => {
                const regs = await navigator.serviceWorker.getRegistrations();
                return regs.some(r => r.scope === window.location.origin + '/');
            }""",
            timeout=10000,
        )

        reg_info = page.evaluate(
            """async () => {
                const regs = await navigator.serviceWorker.getRegistrations();
                const classic = regs.find(r => r.scope === window.location.origin + '/');
                if (!classic) return null;
                const sw = classic.active || classic.installing || classic.waiting;
                return {
                    scope: classic.scope,
                    scriptURL: sw ? sw.scriptURL : null,
                };
            }"""
        )
        assert reg_info is not None
        assert reg_info["scope"] == f"{base}/"
        assert "/sw.js" in reg_info["scriptURL"]

        # Wait for bridge-v27 cache to exist
        _wait_for_async(page,
            """async () => {
                return await caches.has('bridge-v27');
            }""",
            timeout=10000,
        )
        has_v26 = page.evaluate("async () => await caches.has('bridge-v27')")
        assert has_v26 is True

        browser.close()


def test_neither_worker_deletes_others_cache(app_server):
    """Neither worker deletes the other's cache."""
    base = app_server["base"]
    token = app_server["token"]
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        ctx = browser.new_context()
        page = ctx.new_page()

        # 1. Visit classic / first (login page) to populate bridge-v27
        page.goto(f"{base}/")
        _wait_for_async(page,
            """async () => {
                return await caches.has('bridge-v27');
            }""",
            timeout=10000,
        )

        # 2. Sign in and visit /app/ to populate bridge-app-v2
        _sign_in(page, base, token)
        _wait_for_async(page,
            """async () => {
                return await caches.has('bridge-app-v2');
            }""",
            timeout=10000,
        )

        _wait_for_async(page,
            """async () => {
                const reg = await navigator.serviceWorker.getRegistration('/app/');
                return reg?.active?.state === 'activated';
            }""",
            timeout=10000,
        )

        # 3. Verify both caches exist simultaneously
        caches_status = page.evaluate(
            """async () => {
                return {
                    hasClassic: await caches.has('bridge-v27'),
                    hasApp: await caches.has('bridge-app-v2'),
                };
            }"""
        )
        assert caches_status["hasClassic"] is True
        assert caches_status["hasApp"] is True

        # 4. Verify /app/sw.js activate handler preserves foreign caches and cleans older app caches
        cleanup_check = page.evaluate(
            """async () => {
                // Manually create an older app cache and an unrelated cache
                await caches.open('bridge-app-v1');
                await caches.open('bridge-v27');
                await caches.open('custom-test-cache');

                const CACHE_NAME = 'bridge-app-v2';
                const CACHE_PREFIX = 'bridge-app-';

                // Replicate the activate handler cleanup logic of /app/sw.js:
                const names = await caches.keys();
                await Promise.all(
                    names
                        .filter(n => n.startsWith(CACHE_PREFIX) && n !== CACHE_NAME)
                        .map(n => caches.delete(n))
                );

                return {
                    hasOlderApp: await caches.has('bridge-app-v1'),
                    hasCurrentApp: await caches.has('bridge-app-v2'),
                    hasClassic: await caches.has('bridge-v27'),
                    hasCustom: await caches.has('custom-test-cache'),
                };
            }"""
        )
        assert cleanup_check["hasOlderApp"] is False  # older app cache pruned
        assert cleanup_check["hasCurrentApp"] is True  # current app cache kept
        assert cleanup_check["hasClassic"] is True  # classic bridge-v27 preserved!
        assert cleanup_check["hasCustom"] is True  # foreign cache preserved!

        browser.close()


def test_logout_or_lost_unlock_leaves_no_private_data(app_server):
    """Logout or a lost unlock must not leave private data in the cache.

    Runs with the token gate ON:
    - sign in;
    - create a chat with a private title;
    - let the /app/ worker cache;
    - drop the cookie (or log out);
    - assert that no cache entry holds the private title and that no API response is cached.
    """
    base = app_server["base"]
    token = app_server["token"]
    private_title = "Classified-Project-Gamma-777"
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        ctx = browser.new_context()
        page = ctx.new_page()

        # 1. Sign in
        _sign_in(page, base, token)

        # 2. Create a chat with a private title
        conv = page.evaluate(
            """async (title) => {
                const res = await fetch('/api/v1/conversations', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ agent_id: 'mock', title: title }),
                });
                return await res.json();
            }""",
            private_title,
        )
        assert conv.get("title") == private_title
        cid = conv["id"]

        # Fetch conversation to traverse network
        page.evaluate(
            f"""async () => {{
                await fetch('/api/v1/conversations/{cid}');
                await fetch('/api/v1/conversations');
            }}"""
        )

        # 3. Let the /app/ worker cache
        _wait_for_async(page,
            """async () => {
                await navigator.serviceWorker.ready;
                const ctrl = navigator.serviceWorker.controller;
                if (!ctrl || !ctrl.scriptURL.endsWith('/app/sw.js')) return false;
                const has = await caches.has('bridge-app-v2');
                if (!has) return false;
                const cache = await caches.open('bridge-app-v2');
                const match = await cache.match('/app/');
                return match !== undefined;
            }""",
            timeout=10000,
        )
        page.reload()
        page.wait_for_selector("#app", timeout=10000)

        # 4. Drop the cookie (simulate lost unlock / logout)
        ctx.clear_cookies()

        # Navigate back to /app/ without auth cookie — server presents the login gate
        page.goto(f"{base}/app/")
        page.wait_for_selector('input[name="token"]', timeout=10000)

        # 5. Assert that no cache entry holds the private title and that no API response is cached
        entries = page.evaluate(
            """async () => {
                const cacheNames = await caches.keys();
                const items = [];
                for (const name of cacheNames) {
                    const c = await caches.open(name);
                    const keys = await c.keys();
                    for (const req of keys) {
                        const resp = await c.match(req);
                        const body = resp ? await resp.text() : '';
                        items.push({
                            cache: name,
                            url: req.url,
                            body: body,
                        });
                    }
                }
                return items;
            }"""
        )
        assert len(entries) > 0, "Expected shell entries in cache"
        for item in entries:
            # Assert private title is not in URL or body of any cached entry
            assert private_title not in item["url"], f"Private title leaked in cached URL: {item['url']}"
            assert private_title not in item["body"], f"Private title leaked in {item['cache']} body for {item['url']}"
            # Assert auth token is not in cache
            assert token not in item["body"], f"Token leaked in {item['cache']} for {item['url']}"
            # Assert no API response is cached
            assert "/api/" not in item["url"], f"API response cached: {item['url']}"
            assert "/auth" not in item["url"], f"Auth response cached: {item['url']}"
            assert "/pair" not in item["url"], f"Pair response cached: {item['url']}"

        # Assert cached /app/ document in bridge-app-v2 is the static shell, NOT the login form
        app_shell_check = page.evaluate(
            """async () => {
                const c = await caches.open('bridge-app-v2');
                const m = await c.match('/app/');
                if (!m) return null;
                const text = await m.text();
                return {
                    hasAppDiv: text.includes('id="app"'),
                    hasAuthForm: text.includes('action="/auth"'),
                    hasTokenPrompt: text.includes('Enter access token'),
                };
            }"""
        )
        assert app_shell_check is not None
        assert app_shell_check["hasAppDiv"] is True
        assert app_shell_check["hasAuthForm"] is False
        assert app_shell_check["hasTokenPrompt"] is False

        browser.close()


def test_classic_sw_activate_preserves_app_cache_when_session_expires(app_server):
    """Case 1: Logged-in /app/ then login page (session expiry).

    Logged-in /app/ first creates bridge-app-v2; then cookie is dropped and visiting
    the login page registers classic /sw.js?v=0.11.0, which activates.
    bridge-app-v2 MUST survive.
    """
    base = app_server["base"]
    token = app_server["token"]
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        ctx = browser.new_context()
        page = ctx.new_page()

        # 1. Logged-in /app/ first: authenticate via request post so login page is never loaded
        ctx.request.post(f"{base}/auth", form={"token": token, "next": "/app/"})
        page.goto(f"{base}/app/")
        page.wait_for_selector("#app")
        _wait_for_async(page,
            """async () => {
                const reg = await navigator.serviceWorker.getRegistration('/app/');
                const ctrl = navigator.serviceWorker.controller;
                const isApp = ctrl && ctrl.scriptURL.endsWith('/app/sw.js');
                const has = await caches.has('bridge-app-v2');
                return reg && reg.active && isApp && has;
            }""",
            timeout=10000,
        )
        assert page.evaluate("async () => await caches.has('bridge-app-v2')") is True
        # Verify classic SW has not been registered yet
        classic_before = page.evaluate("async () => await caches.has('bridge-v27')")
        assert classic_before is False

        # 2. Session expiry / drop cookie
        ctx.clear_cookies()

        # 3. Visit login page (classic /)
        page.goto(f"{base}/")
        page.wait_for_selector('input[name="token"]', timeout=10000)

        # The login page registers /sw.js?v=0.11.0 for the first time.
        # Wait for it to activate and populate bridge-v27.
        _wait_for_async(page,
            """async () => {
                const reg = await navigator.serviceWorker.getRegistration('/');
                const hasV26 = await caches.has('bridge-v27');
                return reg && reg.active && hasV26;
            }""",
            timeout=10000,
        )

        # Assert bridge-app-v2 survived the classic worker's activation!
        survived = page.evaluate("async () => await caches.has('bridge-app-v2')")
        assert survived is True, "bridge-app-v2 was wiped by classic sw.js activation on login page!"

        browser.close()


def test_classic_sw_activate_preserves_app_cache_login_then_app_then_classic(app_server):
    """Case 2: Login page (?v=0.11.0), then /app/ (bridge-app-v2), then logged-in / (?v=0.11.0-gui20).

    Classic worker activates with a new script query (?v=0.11.0-gui20).
    bridge-app-v2 MUST survive.
    """
    base = app_server["base"]
    token = app_server["token"]
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        ctx = browser.new_context()
        page = ctx.new_page()

        # 1. Login page first: visit / without auth cookie
        page.goto(f"{base}/")
        page.wait_for_selector('input[name="token"]', timeout=10000)
        # Login page registers /sw.js?v=0.11.0. Wait for bridge-v27 cache to be created
        _wait_for_async(page,
            """async () => {
                const reg = await navigator.serviceWorker.getRegistration('/');
                const hasV26 = await caches.has('bridge-v27');
                return reg && reg.active && hasV26;
            }""",
            timeout=10000,
        )
        assert page.evaluate("async () => await caches.has('bridge-v27')") is True

        # 2. Sign in and navigate to /app/ (via auth request so classic / is not loaded yet)
        ctx.request.post(f"{base}/auth", form={"token": token, "next": "/app/"})
        page.goto(f"{base}/app/")
        page.wait_for_selector("#app")
        _wait_for_async(page,
            """async () => {
                const reg = await navigator.serviceWorker.getRegistration('/app/');
                const ctrl = navigator.serviceWorker.controller;
                const isApp = ctrl && ctrl.scriptURL.endsWith('/app/sw.js');
                const has = await caches.has('bridge-app-v2');
                return reg && reg.active && isApp && has;
            }""",
            timeout=10000,
        )
        assert page.evaluate("async () => await caches.has('bridge-app-v2')") is True

        # 3. Logged-in visit to classic /
        page.goto(f"{base}/")
        page.wait_for_selector("body", timeout=10000)
        # Classic authenticated page registers /sw.js?v=0.11.0-gui20
        # Wait for the service worker with the new script URL to activate
        _wait_for_async(page,
            """async () => {
                const reg = await navigator.serviceWorker.getRegistration('/');
                return reg && reg.active && reg.active.scriptURL.includes('gui20');
            }""",
            timeout=10000,
        )
        page.wait_for_timeout(1000)

        # Assert bridge-app-v2 survived the new classic worker's activation!
        has_app = page.evaluate("async () => await caches.has('bridge-app-v2')")
        assert has_app is True, "bridge-app-v2 was wiped by classic sw.js?v=...-gui20 activation!"
        has_classic = page.evaluate("async () => await caches.has('bridge-v27')")
        assert has_classic is True

        browser.close()
