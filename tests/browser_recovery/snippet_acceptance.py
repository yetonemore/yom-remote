"""YomR GUI-recovery — snippet panel acceptance proof via NORMAL clicks (QDR).

Repro harness for the CDX-reviewed follow-up (commit 69f99d0). Proves with
ORDINARY Playwright clicks (full actionability + viewport checks — no force,
no direct JS-handler invocation):

  A. + -> Prompt bits -> Add -> Save -> list -> insert -> reload -> delete
  B. load-failure banner + real Retry (cached rows kept), DELETE network
     failure and DELETE non-2xx surfaced visibly with the row kept
  C. populated snippet list at narrow (320x568) and keyboard-like (390x520)
     viewports: list scrolls, Add stays reachable, last row clickable

Run against an ISOLATED mock bridge only (port 8765 is refused by
br_common). See README.md for the mock startup recipe and env vars.
"""
from __future__ import annotations

import json
import time

from playwright.sync_api import sync_playwright

from br_common import (in_viewport, log, make_checker, mock_base_url,
                       mock_token, shot, shot_dir)

PREFIX = "snippet-accept"
FAILURES: list[str] = []
check = make_checker(PREFIX, FAILURES)

STAMP = int(time.time())
NAME = f"Accept bit {STAMP}"
TEXT = f"Acceptance text {STAMP} inserted by a normal click."
CACHE_NAME = f"Fail cache {STAMP}"
SCROLL_NAMES = [f"Scroll bit {STAMP} {i:02d}" for i in range(12)]


def open_panel(page) -> None:
    page.click("button.btn-attach")            # normal click on +
    page.wait_for_timeout(250)
    page.click('#attach-menu button[onclick*="bits"]')   # normal click
    page.wait_for_timeout(400)


def purge_rows(page) -> None:
    """Setup only: clear pre-existing bits so list assertions are unambiguous."""
    for _ in range(40):
        if not page.query_selector_all("#snippet-list .snippet-row-del"):
            break
        page.click("#snippet-list .snippet-row-del", timeout=4000)
        page.wait_for_timeout(400)


def seed(page, base: str, kind: str, name: str, text: str) -> None:
    """Setup only: create a snippet server-side so failure/scroll scenarios
    start from a populated, cached list."""
    r = page.request.post(f"{base}/api/snippets",
                          data=json.dumps({"kind": kind, "name": name,
                                           "text": text}),
                          headers={"Content-Type": "application/json"})
    assert r.ok, f"seed failed: {r.status}"


def list_scrollable(page) -> bool:
    return page.evaluate(
        "() => { const l = document.getElementById('snippet-list');"
        " return l.scrollHeight > l.clientHeight + 4; }")


def main() -> int:
    base = mock_base_url()
    token = mock_token()
    out = shot_dir("snippet")
    log(PREFIX, f"screenshots -> {out}")

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True, channel="msedge")
        ctx = browser.new_context(viewport={"width": 390, "height": 844},
                                  device_scale_factor=2, is_mobile=True,
                                  has_touch=True)
        # Neutralize the PWA service worker for this harness: sw.js answers
        # fetches itself, and page.route() cannot intercept SW-handled
        # requests — injected load/delete faults would never reach the page.
        # Fresh context + stubbed register() means no SW ever takes control.
        ctx.add_init_script(
            "if (navigator.serviceWorker) {"
            "  navigator.serviceWorker.register = function () {"
            "    return Promise.resolve({installing: null, waiting: null,"
            "      active: null, unregister: function () {"
            "        return Promise.resolve(true); }});};}")
        page = ctx.new_page()
        page.set_default_timeout(8000)
        # Disable HTTP cache for this session: /api/snippets replies carry no
        # cache headers, so a heuristic cache hit would serve the second GET
        # from disk and BYPASS route interception — the injected load failure
        # would never reach the page.
        cdp = ctx.new_cdp_session(page)
        cdp.send("Network.setCacheDisabled", {"cacheDisabled": True})
        page.goto(f"{base}/?token={token}", wait_until="networkidle")
        r = page.request.post(f"{base}/new", form={"agent_id": "codex-astra"})
        page.goto(r.url, wait_until="networkidle")

        # ---- A. normal-click end-to-end flow ----
        open_panel(page)
        check(in_viewport(page, "#snippet-panel"), "snippet panel within viewport")
        check(in_viewport(page, "#snippet-panel button[title='Add']"),
              "Add button within viewport (normal-clickable)")
        purge_rows(page)
        shot(page, out, "20-snippet-panel-onscreen-phone", PREFIX)

        page.click("#snippet-panel button[title='Add']")   # no force
        page.wait_for_timeout(400)
        check(page.query_selector("#snippet-add-modal[open]") is not None,
              "add dialog opened by normal click")
        shot(page, out, "21-snippet-add-dialog-phone", PREFIX)

        page.fill("#snippet-name-input", NAME)
        page.fill("#snippet-text-input", TEXT)
        page.click("#snippet-add-save")
        page.wait_for_timeout(700)
        toast = page.text_content("#composer-toast") or ""
        check("Snippet saved." in toast, "save toast shown")
        rows = page.query_selector_all("#snippet-list .snippet-row-body")
        check(any(NAME in (r.text_content() or "") for r in rows),
              "new snippet present in list after save")
        check(page.query_selector("#snippet-panel[hidden]") is None,
              "panel still open after dialog Save (outside-tap guard)")
        shot(page, out, "22-snippet-saved-list-phone", PREFIX)

        page.click(f"#snippet-list .snippet-row-body:text-is('{NAME}')")
        page.wait_for_timeout(300)
        check(TEXT in (page.input_value("#composer-text") or ""),
              "snippet inserted into composer")
        shot(page, out, "23-snippet-inserted-composer-phone", PREFIX)

        page.reload(wait_until="networkidle")
        open_panel(page)
        rows = page.query_selector_all("#snippet-list .snippet-row-body")
        check(any(NAME in (r.text_content() or "") for r in rows),
              "snippet persists across reload")
        shot(page, out, "24-snippet-after-reload-phone", PREFIX)

        page.click(
            f"#snippet-list .snippet-row:has(.snippet-row-body:text-is('{NAME}'))"
            " .snippet-row-del")
        page.wait_for_timeout(700)
        toast = page.text_content("#composer-toast") or ""
        check("Snippet deleted." in toast, "delete toast shown")
        rows = page.query_selector_all("#snippet-list .snippet-row-body")
        check(not any(NAME in (r.text_content() or "") for r in rows),
              "snippet removed after delete")
        shot(page, out, "25-snippet-deleted-phone", PREFIX)

        # ---- B. load / delete failure handling (route-injected faults) ----
        seed(page, base, "bits", CACHE_NAME, "cached row kept on load failure")
        page.reload(wait_until="networkidle")   # populate the client cache
        page.route("**/api/snippets",
                   lambda route: route.abort()
                   if route.request.method == "GET" else route.continue_())
        open_panel(page)
        page.wait_for_timeout(400)
        check(page.query_selector("#snippet-list .snippet-error-banner[role='alert']")
              is not None, "load failure shows role=alert banner")
        check(page.query_selector("#snippet-list .snippet-retry-btn") is not None,
              "banner offers a real Retry button")
        rows = page.query_selector_all("#snippet-list .snippet-row-body")
        check(any(CACHE_NAME in (r.text_content() or "") for r in rows),
              "cached rows stay visible under the banner")
        shot(page, out, "40-load-failure-banner-phone", PREFIX)

        page.unroute("**/api/snippets")
        page.click("#snippet-list .snippet-retry-btn")   # normal click
        page.wait_for_timeout(700)
        toast = page.text_content("#composer-toast") or ""
        check("Snippets reloaded." in toast, "Retry reloads and toasts")
        check(page.query_selector("#snippet-list .snippet-error-banner") is None,
              "banner clears after successful Retry")
        shot(page, out, "41-retry-recovers-phone", PREFIX)

        page.route("**/api/snippets/**",
                   lambda route: route.abort()
                   if route.request.method == "DELETE" else route.continue_())
        page.click(f"#snippet-list .snippet-row:has(.snippet-row-body:text-is("
                   f"'{CACHE_NAME}')) .snippet-row-del")
        page.wait_for_timeout(500)
        toast = page.text_content("#composer-toast") or ""
        check("Delete did not reach the bridge" in toast,
              "network DELETE failure toasted")
        rows = page.query_selector_all("#snippet-list .snippet-row-body")
        check(any(CACHE_NAME in (r.text_content() or "") for r in rows),
              "row kept after network DELETE failure")
        shot(page, out, "42-delete-network-failure-phone", PREFIX)

        page.unroute("**/api/snippets/**")
        page.route("**/api/snippets/**",
                   lambda route: route.fulfill(status=500, content_type="application/json",
                                               body='{"error":"boom"}')
                   if route.request.method == "DELETE" else route.continue_())
        page.click(f"#snippet-list .snippet-row:has(.snippet-row-body:text-is("
                   f"'{CACHE_NAME}')) .snippet-row-del")
        page.wait_for_timeout(500)
        toast = page.text_content("#composer-toast") or ""
        check("It is still here." in toast and "500" not in toast and "boom" not in toast,
              "non-2xx DELETE failure toasted without a raw code")
        rows = page.query_selector_all("#snippet-list .snippet-row-body")
        check(any(CACHE_NAME in (r.text_content() or "") for r in rows),
              "row kept after non-2xx DELETE")
        shot(page, out, "43-delete-500-phone", PREFIX)
        page.unroute("**/api/snippets/**")
        purge_rows(page)

        # ---- C. populated list at narrow / keyboard viewports ----
        for i, nm in enumerate(SCROLL_NAMES):
            seed(page, base, "bits", nm, f"scroll scenario row {i}")
        page.reload(wait_until="networkidle")
        page.set_viewport_size({"width": 320, "height": 568})
        page.wait_for_timeout(300)
        open_panel(page)
        check(list_scrollable(page), "populated list scrolls at 320x568")
        check(in_viewport(page, "#snippet-panel button[title='Add']"),
              "Add reachable above the scrolling list at 320x568")
        shot(page, out, "50-populated-narrow320-phone", PREFIX)

        page.hover("#snippet-list")
        page.mouse.wheel(0, 600)          # normal wheel interaction
        page.wait_for_timeout(400)
        last = SCROLL_NAMES[-1]
        check(in_viewport(page, f"#snippet-list .snippet-row-body:text-is('{last}')"),
              "last row scrolled into view at 320x568")
        page.click(f"#snippet-list .snippet-row-body:text-is('{last}')")
        page.wait_for_timeout(300)
        check(f"scroll scenario row {len(SCROLL_NAMES) - 1}"
              in (page.input_value("#composer-text") or ""),
              "last row insertable by normal click after scrolling")
        shot(page, out, "51-populated-narrow-scrolled-phone", PREFIX)

        open_panel(page)
        page.hover("#snippet-list")
        page.mouse.wheel(0, 600)
        page.wait_for_timeout(400)
        page.click(f"#snippet-list .snippet-row:has(.snippet-row-body:text-is("
                   f"'{last}')) .snippet-row-del")
        page.wait_for_timeout(600)
        rows = page.query_selector_all("#snippet-list .snippet-row-body")
        check(not any(last in (r.text_content() or "") for r in rows),
              "scrolled-to row deletable by normal click")

        page.set_viewport_size({"width": 390, "height": 520})
        page.wait_for_timeout(300)
        if page.query_selector("#snippet-panel[hidden]") is not None:
            open_panel(page)
        check(in_viewport(page, "#snippet-panel button[title='Add']"),
              "Add reachable at keyboard-like 390x520")
        check(list_scrollable(page), "populated list scrolls at 390x520")
        shot(page, out, "52-populated-keyboard520-phone", PREFIX)
        purge_rows(page)

        ctx.close()
        browser.close()

    if FAILURES:
        log(PREFIX, f"ACCEPTANCE FAILED: {FAILURES}")
        return 1
    log(PREFIX, "ACCEPTANCE PASSED: normal-click flow, failure handling and "
                "populated narrow/keyboard scrolling verified")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
