"""YOMR GUI-recovery — Stop controlled-state layout proof (QDR).

Repro harness for the CDX-reviewed follow-up (commit 69f99d0). Verifies Stop
with a controlled ``can_stop=true`` state, preserving run-id/generation
fences, capturing active/armed/stopping/refused states and checking touch
targets. No live agent is needed — this is a layout/behaviour proof.

Everything exercised is REAL shipped code, not a copy:
  * ``_working.html`` is rendered by Jinja from this repo's templates with a
    controlled turn (capabilities.can_stop = True, run_id, generation).
  * the YOM design system kit (``static/app/schemes.css`` + ``yom-ds.css``)
    and ``style.css`` are read from this repo's static dir and embedded
    verbatim, in that order — style.css carries no colour of its own.
  * ``armStop`` / ``rearmStopBubble`` / ``showToast`` are sliced verbatim out
    of the shipped ``chat.html`` at run time (marker-based extraction), so
    the two-tap arm, fence query-string and refuse-rearm paths under test
    are the shipping implementations.
  * ``fetch`` is stubbed with a controllable deferred so the "Stopping..."
    state can be held, then resolved as REFUSED to prove fence re-arm.

Accepted Stop completion is proven against an isolated delayed fake runtime
(HOLD: prompt spawns a local sleep child registered via on_proc) so
ChatService /stop actually kills the turn. The poll is not rewritten in-page.

The live block also asserts that the served chat HTML carries the Add-dialog
accessible name and that the snippet panel sits inside form#composer.

The probe page HTML is generated into a TEMP file at run time and removed
afterwards — no generated output is committed. Run instructions: README.md.
"""
from __future__ import annotations

import json
import os
import re
import tempfile
from pathlib import Path
from urllib.parse import urlparse

import jinja2
from playwright.sync_api import sync_playwright

from br_common import (
    FORBIDDEN_PORTS,
    kit_css,
    launch_browser,
    log,
    make_checker,
    neutralize_sw,
    pick_port,
    repo_root,
    shot,
    shot_dir,
    start_isolated_server,
    stop_isolated_server,
    wait_health,
)

PREFIX = "stop-proof"
FAILURES: list[str] = []
check = make_checker(PREFIX, FAILURES)

TPL = repo_root() / "src" / "agent_bridge" / "web" / "templates"
STATIC = repo_root() / "src" / "agent_bridge" / "web" / "static"


def render_working(turn: dict) -> str:
    env = jinja2.Environment(loader=jinja2.FileSystemLoader(str(TPL)),
                             autoescape=True)
    env.filters["tojson"] = lambda v: json.dumps(v)
    env.globals["sparkle_variant"] = lambda: "ripple"
    return env.get_template("_working.html").render(
        turn=turn, turn_elapsed=12, turn_quiet=None)


def slice_shipped_js(chat_src: str) -> str:
    """Extract showToast + armStop/rearmStopBubble verbatim from chat.html."""
    toast_start = chat_src.index("var toastTimer = 0;")
    toast_end = chat_src.index("// Clear the composer ONLY")
    stop_start = chat_src.index("var stopArmed = false;")
    stop_end = chat_src.index("// Events panel: user-controlled")
    return (chat_src[toast_start:toast_end] + "\n"
            + chat_src[stop_start:stop_end])


def build_page_html() -> str:
    turn = {
        "run_id": "run-123",
        "generation": 7,
        "semantic_state": "running",
        "state_label": "Working",
        "elapsed_s": 12,
        "capabilities": {"can_stop": True, "can_btw": True},
        "surface": "codex-astra",
        "mode": "mock",
        "session_id": "proofsession1234",
        "tool_name": "shell",
        "tool_target": "pytest -q",
        "progress": "running focused tests",
        "events": [{"kind": "tool", "summary": "shell pytest -q"}],
        "tail": None,
    }
    working = render_working(turn)
    css = kit_css(STATIC)
    chat_src = (TPL / "chat.html").read_text(encoding="utf-8")
    shipped_js = slice_shipped_js(chat_src)
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Stop controlled proof</title>
<style>{css}</style>
</head>
<body class="chat-body">
<div id="messages" class="messages">
  <div id="turn-poll" class="turn-poll">{working}</div>
</div>
<div id="composer-toast" class="composer-toast" role="status" hidden></div>
<script>
  var CONV_ID = 'proof-conv';
  // Controllable fetch stub — records the POST URL, resolves on demand.
  var proofFetch = {{url: null, resolve: null}};
  window.fetch = function (url, opts) {{
    proofFetch.url = url;
    return new Promise(function (res) {{ proofFetch.resolve = res; }});
  }};
  {shipped_js}
</script>
</body></html>"""


def bubble_metrics(page) -> dict | None:
    return page.evaluate("""() => {
        const b = document.querySelector('#turn-poll .btn-stop-bubble');
        if (!b) return null;
        const r = b.getBoundingClientRect();
        const cs = getComputedStyle(b);
        return {w: r.width, h: r.height, text: b.textContent.trim(),
                disabled: b.disabled, armed: b.classList.contains('stop-armed'),
                gen: b.getAttribute('data-generation'),
                rid: b.getAttribute('data-run-id'),
                minH: cs.minHeight, minW: cs.minWidth};
    }""")


def resolve_fetch(page, payload: dict) -> None:
    page.evaluate(
        "p => proofFetch.resolve(new Response(JSON.stringify(p),"
        " {status: 200, headers: {'Content-Type': 'application/json'}}))",
        payload)


def main() -> int:
    out = shot_dir("stop")
    log(PREFIX, f"screenshots -> {out}")

    # Probe page is generated at runtime into a temp file, never committed.
    tmp = tempfile.NamedTemporaryFile("w", suffix=".html", delete=False,
                                      encoding="utf-8")
    tmp.write(build_page_html())
    tmp.close()
    html_path = Path(tmp.name)

    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True, channel="msedge")
            ctx = browser.new_context(viewport={"width": 390, "height": 844},
                                      device_scale_factor=2, is_mobile=True,
                                      has_touch=True)
            page = ctx.new_page()
            page.set_default_timeout(8000)
            page.goto(html_path.as_uri(), wait_until="networkidle")

            # --- State 1: ACTIVE (red-outline square, AB-D40) ---
            m = bubble_metrics(page)
            check(m is not None, "stop bubble rendered with can_stop=true")
            check(m and m["text"] == "■",
                  f"active state is the square glyph (got {m and m['text']!r})")
            check(m and m["rid"] == "run-123" and m["gen"] == "7",
                  "fences present on button (run-123 / gen 7)")
            check(m and m["h"] <= 32 and m["w"] <= 32,
                  f"resting Stop stays the red-outline slot, not Send-sized "
                  f"(got {m and round(m['w'])}x{m and round(m['h'])})")
            shot(page, out, "30-stop-active-phone", PREFIX)

            # --- State 2: ARMED (first tap -> 'Stop turn?') ---
            page.click("#turn-poll .btn-stop-bubble")   # normal click, tap 1
            page.wait_for_timeout(200)
            m = bubble_metrics(page)
            check(m and m["text"] == "Stop turn?" and m["armed"],
                  "first tap arms: red 'Stop turn?'")
            check(m and m["h"] <= 32 and m["w"] > 32,
                  f"armed label grows the red-outline control "
                  f"(got {m and round(m['w'])}x{m and round(m['h'])})")
            shot(page, out, "31-stop-armed-phone", PREFIX)

            # --- State 3: STOPPING (second tap -> POST, held pending) ---
            page.click("#turn-poll .btn-stop-bubble")   # normal click, tap 2
            page.wait_for_timeout(200)
            m = bubble_metrics(page)
            check(m and m["text"] == "Stopping\u2026" and m["disabled"],
                  "second tap shows disabled 'Stopping...'")
            url = page.evaluate("proofFetch.url")
            check(url and "/c/proof-conv/stop" in url
                  and "generation=7" in url and "run_id=run-123" in url,
                  f"POST carries both fences ({url})")
            check(m and m["h"] <= 32,
                  f"stopping stays the red-outline row (h={m and round(m['h'])})")
            shot(page, out, "32-stop-stopping-phone", PREFIX)

            # --- State 4: REFUSED fence -> re-arm with reason ---
            resolve_fetch(page, {"accepted": False, "reason": "stale fence",
                                 "generation": 9, "run_id": "run-456"})
            page.wait_for_timeout(300)
            m = bubble_metrics(page)
            check(m and not m["disabled"] and m["text"] == "■" and not m["armed"],
                  "refused stop returns to the square (never stays greyed on a no-op)")
            check(m and m["gen"] == "9" and m["rid"] == "run-456",
                  "refusal refreshes fences to current run")
            toast = page.text_content("#composer-toast") or ""
            check("stale fence" in toast,
                  f"refusal reason surfaced in toast ({toast!r})")
            shot(page, out, "33-stop-refused-rearm-phone", PREFIX)

            # Reload for cancel + accepted-completed (same shipped armStop).
            page.goto(html_path.as_uri(), wait_until="networkidle")
            page.click("#turn-poll .btn-stop-bubble")
            page.wait_for_timeout(200)
            page.wait_for_timeout(3200)
            m = bubble_metrics(page)
            check(m and m["text"] == "■" and not m["armed"],
                  "armed Stop disarms after 3s")
            shot(page, out, "34-stop-cancel-phone", PREFIX)

            page.click("#turn-poll .btn-stop-bubble")
            page.wait_for_timeout(150)
            page.click("#turn-poll .btn-stop-bubble")
            page.wait_for_timeout(150)
            m = bubble_metrics(page)
            check(m and m["text"] == "Stopping\u2026" and m["disabled"],
                  "confirm tap enters Stopping")
            ctx.close()
            browser.close()
    finally:
        html_path.unlink(missing_ok=True)
        log(PREFIX, "temp probe page removed")

    # Live completion: delayed fake runtime + ChatService /stop, not a
    # poll-removal stand-in. Isolated loopback only.
    token = os.environ.get("YOMR_MOCK_TOKEN", "compare-repair-token").strip()
    port = pick_port()
    if port in FORBIDDEN_PORTS:
        raise SystemExit(f"refusing forbidden port {port}")
    data_dir = Path(tempfile.mkdtemp(prefix="yomr-stop-"))
    base = f"http://127.0.0.1:{port}"
    log(PREFIX, f"isolated delayed mock {base}")
    proc = start_isolated_server(port, data_dir, token)
    try:
        wait_health(base)
        with sync_playwright() as pw:
            browser = launch_browser(pw)
            ctx = browser.new_context(
                viewport={"width": 390, "height": 844},
                device_scale_factor=2, is_mobile=True, has_touch=True,
            )
            neutralize_sw(ctx)
            page = ctx.new_page()
            page.set_default_timeout(12000)
            page.goto(f"{base}/?token={token}", wait_until="domcontentloaded")
            r = page.request.post(f"{base}/new", form={"agent_id": "grok"})
            html = page.request.get(r.url).text()
            check('aria-labelledby="snippet-add-title"' in html,
                  "served dialog carries aria-labelledby")
            check('aria-modal="true"' in html, "served dialog carries aria-modal")
            check(re.search(r'<h2 id="snippet-add-title">', html) is not None,
                  "labelled-by target #snippet-add-title exists")
            check('id="snippet-panel"' in html
                  and html.index('id="snippet-panel"') < html.index("</form>"),
                  "served snippet panel is inside form#composer")
            conv_url = r.url
            if urlparse(conv_url).port in FORBIDDEN_PORTS:
                raise SystemExit("refusing live/preview redirect")
            page.goto(conv_url, wait_until="domcontentloaded")
            page.wait_for_timeout(300)
            stop_bodies: list[dict] = []

            def _on_response(resp) -> None:
                if "/stop" in resp.url and resp.request.method == "POST":
                    try:
                        stop_bodies.append(resp.json())
                    except Exception:
                        pass

            page.on("response", _on_response)
            page.fill("#composer-text", "HOLD: stay-running")
            page.click("#send-btn")
            page.wait_for_selector("#turn-poll .btn-stop-bubble", timeout=8000)
            live = bubble_metrics(page)
            check(live is not None, "live delayed turn renders Stop")
            check(live and live["text"] == "■",
                  f"live active state is the square glyph (got {live and live['text']!r})")
            check(live and live["h"] <= 32 and live["w"] <= 32,
                  f"live Stop stays the red-outline slot ({live})")
            shot(page, out, "36-stop-live-active-phone", PREFIX)

            page.click("#turn-poll .btn-stop-bubble")
            page.wait_for_timeout(150)
            page.click("#turn-poll .btn-stop-bubble")
            page.wait_for_timeout(150)
            stopping = bubble_metrics(page)
            check(stopping and stopping["text"] == "Stopping\u2026"
                  and stopping["disabled"],
                  "live confirm tap enters Stopping via service POST")
            shot(page, out, "37-stop-live-stopping-phone", PREFIX)
            page.wait_for_selector("#turn-poll", state="detached", timeout=12000)
            check(page.query_selector("#turn-poll") is None,
                  "accepted Stop completes — poll is gone (service, not stand-in)")
            check(page.query_selector(".btn-stop-bubble") is None,
                  "Stop control is gone after service completion")
            note = page.text_content("#messages") or ""
            check("Turn stopped." in note, "completed state is the service note")
            check(stop_bodies and stop_bodies[-1].get("accepted") is True,
                  f"POST /stop accepted through service ({stop_bodies!r})")
            conv_id = urlparse(conv_url).path.rstrip("/").split("/")[-1]
            turn = page.request.get(f"{base}/c/{conv_id}/turn").json()
            check(turn.get("state") == "idle",
                  f"turn API is idle after stop ({turn.get('state')!r})")
            run = page.request.get(
                f"{base}/api/v1/conversations/{conv_id}/run"
            ).json()
            state = ((run.get("run") or {}).get("semantic_state") or "")
            check(state == "cancelled",
                  f"durable run is cancelled ({state!r})")
            shot(page, out, "35-stop-completed-phone", PREFIX)
            ctx.close()
            browser.close()
    finally:
        stop_isolated_server(proc)

    if FAILURES:
        log(PREFIX, f"STOP PROOF FAILED: {FAILURES}")
        return 1
    log(PREFIX, "STOP PROOF PASSED: active/armed/stopping/refused states, "
                "3s disarm, red-outline slot, live delayed stop through service")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
