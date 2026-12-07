"""Isolated browser evidence for the 2026-09-15 compare-repair follow-up.

Starts its own mock server on a free loopback port (never 8765 / 8770),
drives the real UI with Playwright, and writes screenshots. Not collected
by pytest (no test_ prefix).
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import urllib.error
import urllib.request
from pathlib import Path

from br_common import (
    FORBIDDEN_PORTS,
    in_viewport,
    launch_browser,
    log,
    make_checker,
    neutralize_sw,
    pick_port,
    shot,
    shot_dir,
    start_isolated_server,
    stop_isolated_server,
    wait_health,
)

PREFIX = "compare-repair"
FAILURES: list[str] = []
check = make_checker(PREFIX, FAILURES)
LONG_BLOCK = (
    "```\n"
    "For a developer on a laptop\n"
    "feature/long-branch-name-for-compare-regression\n"
    "C:\\work\\Projects\\"
    "sample-project\\scratch\\compare-regression-test\n"
    "https://example.invalid/very/long/unbroken/path/to/a/ref?branch="
    "feature/long-branch-name-for-compare-regression\n"
    "    indented line 1\n"
    "        indented line 2\n"
    "```\n"
)
TRAIL_BLOCK = "```\nkeep-copy\n\n\n```\n"


def repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def login(page, base: str, token: str) -> None:
    page.goto(f"{base}/?token={token}", wait_until="domcontentloaded")
    page.wait_for_timeout(400)


def open_settings(page) -> None:
    page.click("button[aria-label='Settings'], button[title='Settings']")
    page.wait_for_timeout(300)


def set_toolbar(page, pos: str) -> None:
    page.evaluate(
        """(pos) => {
          if (typeof setToolbar === 'function') setToolbar(pos);
          else document.documentElement.dataset.toolbar = pos;
        }""",
        pos,
    )
    page.wait_for_timeout(200)


def header_box(page):
    el = page.query_selector("header.app-header")
    return el.bounding_box() if el else None


def overflow_x(page) -> float:
    return page.evaluate(
        "() => document.documentElement.scrollWidth - document.documentElement.clientWidth"
    )


def visible_text(page, sel: str) -> dict:
    return page.evaluate(
        """(sel) => {
          const el = document.querySelector(sel);
          if (!el) return {ok: false, why: 'missing'};
          const r = el.getBoundingClientRect();
          const cs = getComputedStyle(el);
          const clip = cs.clip || '';
          const text = (el.textContent || '').trim();
          const hidden = cs.visibility === 'hidden' || cs.display === 'none'
            || Number(cs.opacity) === 0 || clip.indexOf('rect(0') !== -1;
          return {
            ok: text.length > 0 && r.width >= 8 && r.height >= 8 && !hidden,
            text, w: r.width, h: r.height, clip, fontSize: cs.fontSize
          };
        }""",
        sel,
    )


def monitor_metrics(page) -> dict:
    return page.evaluate(
        """() => {
          const el = document.querySelector('.icon-machine-state');
          const screen = el && el.querySelector('.ms-screen');
          if (!el || !screen) return null;
          const cs = getComputedStyle(screen);
          return {
            fill: cs.fill,
            fillOpacity: cs.fillOpacity,
            animation: cs.animationName,
            strokeWidth: cs.strokeWidth,
            label: el.getAttribute('aria-label') || '',
            state: [...el.classList].filter(c => c.startsWith('state-'))[0] || ''
          };
        }"""
    )


def main() -> int:
    from playwright.sync_api import sync_playwright

    token = os.environ.get("YOMR_MOCK_TOKEN", "compare-repair-token").strip()
    out = shot_dir("compare")
    log(PREFIX, f"screenshots -> {out}")
    port = pick_port()
    if port in FORBIDDEN_PORTS:
        raise SystemExit("refusing live/preview ports")
    data_dir = Path(tempfile.mkdtemp(prefix="yomr-compare-"))
    for i in range(1, 25):
        (data_dir / f"row-{i:02d}.txt").write_text(f"file {i}\n", encoding="utf-8")
    attach_path = data_dir / "attach-note.txt"
    attach_path.write_text("attachment survives toolbar\n", encoding="utf-8")
    readable = data_dir / "readable.txt"
    readable.write_text("compare-file-payload\nline-two\n", encoding="utf-8")
    base = f"http://127.0.0.1:{port}"
    log(PREFIX, f"isolated mock {base} data={data_dir}")
    proc = start_isolated_server(port, data_dir, token)
    try:
        wait_health(base)
        with sync_playwright() as pw:
            browser = launch_browser(pw)
            ctx = browser.new_context(
                viewport={"width": 390, "height": 844},
                device_scale_factor=2,
                is_mobile=True,
                has_touch=True,
            )
            neutralize_sw(ctx)
            page = ctx.new_page()
            page.set_default_timeout(10000)
            login(page, base, token)

            # Long home list for side-rail scrolling
            for _ in range(16):
                page.request.post(f"{base}/new", form={"agent_id": "grok"})
            page.goto(f"{base}/?token={token}", wait_until="domcontentloaded")
            page.wait_for_timeout(300)

            home_name = visible_text(page, ".home-machine-name")
            check(home_name.get("ok") and "Laptop-compare" in home_name.get("text", ""),
                  f"home shows machine name ({home_name})")
            check(page.query_selector(".home-machine-state.visually-hidden") is not None,
                  "online label is not a visible duplicate")
            open_settings(page)
            empty = page.text_content("#maintenance-empty") or ""
            check("No maintenance actions are available" in empty,
                  "Settings explains unavailable maintenance")
            check("config.yaml" not in empty and "endpoint" not in empty.lower(),
                  "maintenance copy is product-facing")
            check(page.query_selector("[data-action-run]") is None,
                  "no invented restart/action controls")
            check(page.query_selector("[data-toolbar-pick='left']") is not None,
                  "toolbar placement chips present")
            page.evaluate(
                "() => { const el = document.getElementById('maintenance-empty');"
                " if (el) el.scrollIntoView({block:'center'}); }"
            )
            page.wait_for_timeout(200)
            shot(page, out, "settings-empty-maintenance-390", PREFIX)
            page.keyboard.press("Escape")
            page.wait_for_timeout(200)

            # Home side rails at a short phone height
            page.set_viewport_size({"width": 390, "height": 520})
            for pos in ("left", "right"):
                set_toolbar(page, pos)
                ident = visible_text(page, ".home-machine-name")
                check(ident.get("ok") and "Laptop-compare" in ident.get("text", ""),
                      f"home machine identity visible at toolbar={pos}")
                scrolled = page.evaluate(
                    """() => {
                      const col = document.querySelector('.app-col');
                      if (!col) return false;
                      col.scrollTop = 0;
                      const can = col.scrollHeight > col.clientHeight + 8;
                      col.scrollTop = col.scrollHeight;
                      return can && col.scrollTop > 8;
                    }"""
                )
                check(bool(scrolled), f"home list scrolls under side rail {pos}")
                check(overflow_x(page) <= 2, f"home no overflow {pos}")
                shot(page, out, f"home-toolbar-{pos}-390x520", PREFIX)
            set_toolbar(page, "top")
            page.set_viewport_size({"width": 390, "height": 844})

            # Files browser scroll + identity
            page.goto(f"{base}/files?token={token}", wait_until="domcontentloaded")
            page.wait_for_timeout(400)
            page.set_viewport_size({"width": 390, "height": 520})
            for pos in ("left", "right", "top"):
                set_toolbar(page, pos)
                tag = visible_text(page, ".machine-tag, .toolbar-label")
                check(tag.get("ok") and "Laptop-compare" in tag.get("text", ""),
                      f"files machine identity visible at {pos}")
                if pos in ("left", "right"):
                    scrolled = page.evaluate(
                        """() => {
                          const col = document.querySelector('.app-col');
                          if (!col) return false;
                          col.scrollTop = 0;
                          const can = col.scrollHeight > col.clientHeight + 8;
                          col.scrollTop = col.scrollHeight;
                          return can && col.scrollTop > 8;
                        }"""
                    )
                    check(bool(scrolled), f"files list scrolls at {pos}")
                    check(page.query_selector(".file-row") is not None,
                          f"files list has rows at {pos}")
                shot(page, out, f"files-toolbar-{pos}-390x520", PREFIX)
            set_toolbar(page, "top")
            page.set_viewport_size({"width": 390, "height": 844})

            # File viewer: native dialog open / read / close
            page.goto(f"{base}/files?token={token}", wait_until="domcontentloaded")
            page.wait_for_timeout(300)
            dlg = page.query_selector("#file-viewer-modal")
            check(dlg is not None and dlg.evaluate("el => el.tagName") == "DIALOG",
                  "file viewer is a native dialog")
            check(page.get_attribute("#file-viewer-modal", "aria-modal") == "true",
                  "file viewer is aria-modal")
            check(page.get_attribute("#file-viewer-modal", "aria-labelledby")
                  == "file-viewer-title",
                  "file viewer is labelled by its title")
            check(page.query_selector("#file-viewer-modal[open]") is None,
                  "file viewer is closed on load")
            page.click(".file-row.file-file:has-text('readable.txt')")
            page.wait_for_selector("#file-viewer-modal[open]", timeout=5000)
            title = (page.text_content("#file-viewer-title") or "").strip()
            body = page.text_content("#file-viewer-content") or ""
            check(title == "readable.txt", f"viewer title is the file name ({title!r})")
            check("compare-file-payload" in body and "line-two" in body,
                  f"viewer shows file bytes ({body!r})")
            shot(page, out, "files-viewer-open-390", PREFIX)
            page.click("#file-viewer-modal .modal-head .btn-icon")
            page.wait_for_timeout(200)
            check(page.query_selector("#file-viewer-modal[open]") is None,
                  "close button closes the file viewer")
            check(page.query_selector(".file-row.file-file:has-text('readable.txt')")
                  is not None,
                  "file list remains after close")
            shot(page, out, "files-viewer-closed-390", PREFIX)
            page.click(".file-row.file-file:has-text('readable.txt')")
            page.wait_for_selector("#file-viewer-modal[open]", timeout=5000)
            page.keyboard.press("Escape")
            page.wait_for_timeout(200)
            check(page.query_selector("#file-viewer-modal[open]") is None,
                  "Escape closes the file viewer")
            trav = page.request.get(f"{base}/api/v1/files/0/read?path=../secret.txt")
            check(trav.status == 400, f"authenticated traversal is 400 ({trav.status})")
            denied = page.request.get(f"{base}/api/v1/files/0/read?path=.env")
            check(denied.status == 400, f"denylisted file is 400 ({denied.status})")
            try:
                urllib.request.urlopen(f"{base}/api/v1/files/0/read?path=readable.txt")
                check(False, "unauthenticated file read must not succeed")
            except urllib.error.HTTPError as exc:
                check(exc.code == 401, f"unauthenticated file read is 401 ({exc.code})")

            page.goto(f"{base}/?token={token}", wait_until="domcontentloaded")
            page.wait_for_timeout(300)

            # New chat still uses the shared modal
            page.click("button.fab-new-chat")
            page.wait_for_timeout(300)
            check(page.query_selector("#new-chat-modal[open]") is not None,
                  "new-chat modal opens")
            shot(page, out, "new-chat-modal-390", PREFIX)
            page.click("#new-chat-start-btn")
            page.wait_for_url("**/c/**", timeout=8000)

            check(page.query_selector("form#composer") is not None, "composer present")
            check(page.query_selector(".btn-send") is not None, "send control present")
            check(page.query_selector("header.app-header .btn-stop-bubble") is None,
                  "Stop stays off the toolbar")

            # Draft + attachment survive toolbar moves
            page.fill("#composer-text", "draft must survive toolbar moves")
            page.evaluate("() => { if (typeof saveDraft === 'function') saveDraft(); }")
            page.set_input_files("#files-input", str(attach_path))
            page.wait_for_timeout(300)
            check("attach-note.txt" in (page.text_content("#attach-list") or ""),
                  "attachment chip present before toolbar moves")
            for pos in ("top", "bottom", "left", "right"):
                set_toolbar(page, pos)
                box = header_box(page)
                check(box is not None, f"header visible at {pos}")
                if box:
                    vp = page.viewport_size
                    if pos == "top":
                        check(box["y"] < 80, "top toolbar near the top")
                    elif pos == "bottom":
                        composer = page.query_selector("form#composer")
                        cbox = composer.bounding_box() if composer else None
                        check(box["y"] < 80,
                              "chat header stays at the top when toolbar=bottom")
                        if cbox:
                            gap = cbox["y"] - (box["y"] + box["height"])
                            check(gap > 40,
                                  "bottom toolbar does not sit on the composer")
                    elif pos == "left":
                        check(box["x"] < 20, "left rail at left edge")
                        check(box["width"] < 90, "left rail is narrow")
                    elif pos == "right":
                        check(box["x"] + box["width"] > vp["width"] - 90,
                              "right rail at right edge")
                        check(box["width"] < 90, "right rail is narrow")
                draft = page.input_value("#composer-text")
                check(draft == "draft must survive toolbar moves",
                      f"draft kept after toolbar={pos}")
                check("attach-note.txt" in (page.text_content("#attach-list") or ""),
                      f"attachment kept after toolbar={pos}")
                machine = visible_text(page, ".chat-title-machine .toolbar-label")
                surface = visible_text(page, ".chat-title-surface")
                check(machine.get("ok") and "Laptop-compare" in machine.get("text", ""),
                      f"chat machine identity visible at {pos} ({machine})")
                check(surface.get("ok") and "Grok" in surface.get("text", ""),
                      f"chat surface identity visible at {pos} ({surface})")
                check(overflow_x(page) <= 1, f"no page overflow at {pos}")
                shot(page, out, f"chat-toolbar-{pos}-390", PREFIX)

            set_toolbar(page, "top")

            # Long wrap + copy payload exactness
            page.fill("#composer-text", LONG_BLOCK)
            page.click("#send-btn")
            page.wait_for_timeout(1200)
            check(page.query_selector(".code-block") is not None, "code block rendered")
            check(page.query_selector(".btn-copy-block") is not None,
                  "per-block copy control present")
            check(overflow_x(page) <= 1, "long refs do not overflow the page")
            wrap = page.evaluate(
                """() => {
                  const pre = document.querySelector('.bubble-content pre');
                  if (!pre) return false;
                  const cs = getComputedStyle(pre);
                  return cs.whiteSpace.includes('pre-wrap') && pre.scrollWidth <= pre.clientWidth + 2;
                }"""
            )
            check(bool(wrap), "pre is pre-wrap and within bubble width")
            shot(page, out, "wrap-long-block-390", PREFIX)

            page.fill("#composer-text", TRAIL_BLOCK)
            page.click("#send-btn")
            page.wait_for_timeout(1200)
            trail = page.evaluate(
                """() => {
                  const blocks = [...document.querySelectorAll('.code-block[data-copy-source]')];
                  const last = blocks[blocks.length - 1];
                  if (!last) return null;
                  try { return JSON.parse(last.getAttribute('data-copy-source')); }
                  catch (e) { return last.getAttribute('data-copy-source'); }
                }"""
            )
            check(isinstance(trail, str) and trail.replace("\r\n", "\n").replace("\r", "\n").startswith("keep-copy"),
                  f"copy source captured ({trail!r})")
            trail_norm = (trail or "").replace("\r\n", "\n").replace("\r", "\n")
            check(trail_norm.endswith("\n\n"),
                  f"copy source keeps extra trailing newlines ({trail!r})")

            # HTTP loopback clipboard: secure API reject → fallback
            page.evaluate(
                """() => {
                  window.__copyCalls = [];
                  if (navigator.clipboard) {
                    navigator.clipboard.writeText = (t) => {
                      window.__copyCalls.push({api: 'secure', t: t});
                      return Promise.reject(new Error('denied'));
                    };
                  }
                  document.execCommand = (cmd) => {
                    const ta = document.querySelector('textarea');
                    window.__copyCalls.push({
                      api: 'exec', cmd: cmd,
                      text: ta ? ta.value : ''
                    });
                    return true;
                  };
                }"""
            )
            page.click(".btn-copy-block")
            page.wait_for_timeout(400)
            copy_ok = page.evaluate(
                """() => {
                  const btn = document.querySelector('.btn-copy-block');
                  const calls = window.__copyCalls || [];
                  return {
                    label: (btn && btn.textContent) || '',
                    usedExec: calls.some(c => c.api === 'exec'),
                    usedSecure: calls.some(c => c.api === 'secure'),
                    status: (document.getElementById('copy-status') || {}).textContent || '',
                    statusHidden: !!(document.getElementById('copy-status') || {hidden: true}).hidden
                  };
                }"""
            )
            check(copy_ok.get("usedSecure") and copy_ok.get("usedExec"),
                  f"HTTP copy falls back after secure API reject ({copy_ok})")
            check(copy_ok.get("label") == "Copied",
                  "Copied only after fallback succeeds")
            shot(page, out, "copy-fallback-http-390", PREFIX)

            page.evaluate(
                """() => {
                  window.__copyCalls = [];
                  if (navigator.clipboard) {
                    navigator.clipboard.writeText = () => Promise.reject(new Error('denied'));
                  }
                  document.execCommand = () => false;
                }"""
            )
            page.click(".btn-copy-block")
            page.wait_for_timeout(400)
            copy_fail = page.evaluate(
                """() => {
                  const btn = document.querySelector('.btn-copy-block');
                  const status = document.getElementById('copy-status');
                  const r = status ? status.getBoundingClientRect() : {width:0,height:0};
                  return {
                    label: (btn && btn.textContent) || '',
                    status: (status && status.textContent) || '',
                    statusHidden: !!(status && status.hidden),
                    statusVisible: !!(status && !status.hidden && r.width > 8 && r.height > 8),
                    role: status ? status.getAttribute('role') : ''
                  };
                }"""
            )
            check(copy_fail.get("label") != "Copied",
                  "never shows Copied when copy failed")
            check(copy_fail.get("label") == "Copy failed",
                  f"button shows Copy failed ({copy_fail})")
            check(copy_fail.get("statusVisible") and copy_fail.get("status") == "Copy failed",
                  "visible accessible copy error")
            check(copy_fail.get("role") == "alert", "copy error is an alert")
            shot(page, out, "copy-failed-visible-390", PREFIX)

            # Retry last message (FAIL: patched runner)
            page.fill("#composer-text", "FAIL: boom")
            page.click("#send-btn")
            page.wait_for_selector("form.retry-row", timeout=8000)
            page.evaluate(
                "() => { const el = document.querySelector('form.retry-row');"
                " if (el) el.scrollIntoView({block:'center'}); }"
            )
            page.wait_for_timeout(200)
            check(page.query_selector("form.retry-row") is not None,
                  "failed turn offers Retry")
            check("Retry last message" in (page.text_content("form.retry-row") or ""),
                  "Retry control is labeled")
            shot(page, out, "retry-row-390", PREFIX)
            page.click("form.retry-row button[type='submit']")
            page.wait_for_timeout(1500)
            retry_body = page.text_content("#messages") or ""
            check(retry_body.count("mock failed") >= 2 or retry_body.count("FAIL: boom") >= 2,
                  "Retry resends the last prompt")

            # Snippet add + edit + insert + delete
            page.click("button.btn-attach")
            page.wait_for_timeout(200)
            page.click('#attach-menu button[onclick*="bits"]')
            page.wait_for_timeout(400)
            page.click("#snippet-panel button[title='Add']")
            page.fill("#snippet-name-input", "Compare bit")
            page.fill("#snippet-text-input", "insert-me")
            page.click("#snippet-add-save")
            page.wait_for_timeout(600)
            check(
                any("Compare bit" in (el.text_content() or "")
                    for el in page.query_selector_all(".snippet-row-body")),
                "snippet saved in list",
            )
            page.click(".snippet-row-edit")
            page.wait_for_timeout(300)
            page.fill("#snippet-text-input", "insert-me-edited")
            page.click("#snippet-add-save")
            page.wait_for_timeout(600)
            toast = page.text_content("#composer-toast") or ""
            check("updated" in toast.lower() or "saved" in toast.lower(),
                  "edit save toasted")
            shot(page, out, "snippet-edit-390", PREFIX)
            page.click(".snippet-row-body")
            check("insert-me-edited" in (page.input_value("#composer-text") or ""),
                  "edited snippet inserts")
            if page.query_selector("#snippet-panel[hidden]"):
                page.click("button.btn-attach")
                page.wait_for_timeout(200)
                page.click('#attach-menu button[onclick*="bits"]')
                page.wait_for_timeout(400)
            page.wait_for_selector("#snippet-list .snippet-row-del", timeout=5000)
            page.click("#snippet-list .snippet-row-del")
            page.wait_for_timeout(500)
            still = any("Compare bit" in (el.text_content() or "")
                        for el in page.query_selector_all(".snippet-row-body"))
            check(not still, "snippet deleted from list")

            # Monitor states
            page.evaluate("() => setMachineState('online')")
            idle = monitor_metrics(page)
            check(idle and idle["state"] == "state-online", "idle state class")
            check(idle and "none" in (idle["animation"] or "none"),
                  f"idle monitor is not animating ({idle})")
            check(idle and idle["fill"] not in ("none", "rgba(0, 0, 0, 0)"),
                  f"idle monitor has a fill ({idle})")
            check(idle and "online" in idle["label"].lower() and "Laptop-compare" in idle["label"],
                  f"idle accessible label ({idle and idle['label']})")
            shot(page, out, "monitor-idle-390", PREFIX)
            page.evaluate("() => setMachineState('busy')")
            busy = monitor_metrics(page)
            check(busy and busy["state"] == "state-busy", "active state class")
            check(busy and "screen-busy" in (busy["animation"] or ""),
                  f"active monitor animates ({busy})")
            check(busy and "active" in busy["label"].lower(),
                  f"active accessible label ({busy and busy['label']})")
            shot(page, out, "monitor-active-390", PREFIX)
            page.evaluate(
                """() => {
                  const b = document.getElementById('reconnect-banner');
                  if (b) b.hidden = false;
                  setMachineState('offline');
                }"""
            )
            off = monitor_metrics(page)
            check(off and off["state"] == "state-offline", "offline state class")
            check(off and (off["fill"] in ("none", "rgba(0, 0, 0, 0)") or
                           str(off.get("fillOpacity")) in ("0", "0.0")),
                  f"offline monitor has no fill ({off})")
            check(off and "offline" in off["label"].lower(),
                  f"offline accessible label ({off and off['label']})")
            shot(page, out, "monitor-offline-390", PREFIX)

            page.emulate_media(reduced_motion="reduce")
            page.evaluate("() => setMachineState('busy')")
            reduced = monitor_metrics(page)
            check(reduced and "none" in (reduced["animation"] or "none"),
                  f"reduced-motion busy is not a pulse ({reduced})")
            check(reduced and float(reduced.get("fillOpacity") or 0) >= 0.99,
                  f"reduced-motion busy is full fill ({reduced})")
            page.evaluate("() => setMachineState('online')")
            reduced_idle = monitor_metrics(page)
            check(reduced_idle and abs(float(reduced_idle.get("fillOpacity") or 0) - 0.75) < 0.05,
                  f"reduced-motion idle fill-opacity 0.75 ({reduced_idle})")
            page.emulate_media(reduced_motion="no-preference")
            page.evaluate(
                """() => {
                  const b = document.getElementById('reconnect-banner');
                  if (b) b.hidden = true;
                  setMachineState('online');
                }"""
            )

            # Keyboard-like short viewport
            page.set_viewport_size({"width": 390, "height": 520})
            page.wait_for_timeout(200)
            check(in_viewport(page, "form#composer"), "composer on screen at keyboard height")
            shot(page, out, "keyboard-390x520", PREFIX)

            # Other phone widths + desktop, all four positions
            for width, height, tag in (
                (320, 568, "320"),
                (412, 915, "412"),
                (1280, 800, "desktop"),
            ):
                page.set_viewport_size({"width": width, "height": height})
                for pos in ("top", "bottom", "left", "right"):
                    set_toolbar(page, pos)
                    ident = visible_text(page, ".chat-title-machine .toolbar-label")
                    check(ident.get("ok") and "Laptop-compare" in ident.get("text", ""),
                          f"machine identity {tag} {pos} ({ident})")
                    check(overflow_x(page) <= 2, f"no overflow {tag} {pos}")
                    shot(page, out, f"chat-toolbar-{pos}-{tag}", PREFIX)

            check(page.query_selector("#gallery-input") is not None, "gallery input preserved")
            check(page.query_selector("#files-input") is not None, "files input preserved")

            ctx.close()
            browser.close()
    finally:
        stop_isolated_server(proc)

    if FAILURES:
        log(PREFIX, f"{len(FAILURES)} FAIL")
        for item in FAILURES:
            log(PREFIX, "FAIL " + item)
        return 1
    log(PREFIX, "all checks PASS")
    log(PREFIX, f"shots in {out}")
    (out / "INDEX.txt").write_text(
        "\n".join(p.name for p in sorted(out.glob("*.png"))) + "\n",
        encoding="utf-8",
    )
    print(json.dumps({"shot_dir": str(out), "port": port, "failures": FAILURES}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
