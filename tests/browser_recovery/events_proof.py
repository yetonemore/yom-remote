"""BL-153 Events panel scroll proof — fake events, no real provider.

Renders shipped ``_working.html`` + the kit CSS + ``style.css`` and slices the Events
scroll helpers from ``chat.html``. Poll swaps are simulated in-page so
Events-internal scroll can be proven without a live CLI.
"""
from __future__ import annotations

import json
import tempfile
from pathlib import Path

import jinja2
from playwright.sync_api import sync_playwright

from br_common import kit_css, log, make_checker, shot, shot_dir

PREFIX = "events-proof"
FAILURES: list[str] = []
check = make_checker(PREFIX, FAILURES)

TPL = Path(__file__).resolve().parents[2] / "src" / "agent_bridge" / "web" / "templates"
STATIC = TPL.parent / "static"


def render_working(
    n_events: int, *, last_seq: int | None = None, run_id: str = "run-events"
) -> str:
    env = jinja2.Environment(loader=jinja2.FileSystemLoader(str(TPL)), autoescape=True)
    env.filters["tojson"] = lambda v: json.dumps(v)
    env.globals["sparkle_variant"] = lambda: "ripple"
    events = [
        {"kind": "tool", "summary": f"step {i:02d} fake-event-fixture"}
        for i in range(n_events)
    ]
    turn = {
        "run_id": run_id,
        "generation": 1,
        "semantic_state": "running",
        "state_label": "Working",
        "elapsed_s": 8,
        "capabilities": {"can_stop": True, "can_btw": True},
        "surface": "grok",
        "mode": "mock",
        "session_id": "eventsession",
        "tool_name": "shell",
        "tool_target": "pytest -q",
        "progress": f"{n_events} events",
        "events": events,
        "last_seq": n_events if last_seq is None else last_seq,
        "tail": None,
    }
    return env.get_template("_working.html").render(
        turn=turn, turn_elapsed=8, turn_quiet=None
    )


def poll_wrap(inner: str) -> str:
    return f'<div id="turn-poll" class="turn-poll">{inner}</div>'


def slice_events_js(chat_src: str) -> str:
    start = chat_src.index("// Events panel: user-controlled")
    end = chat_src.index("function scrollBottom()")
    return chat_src[start:end]


def build_page_html() -> str:
    # Production active polls expose a fixed 12-row window. The sequence
    # changes even when the DOM count remains 12 as older rows roll out.
    inner = render_working(12, last_seq=12)
    css = kit_css(STATIC)
    chat_src = (TPL / "chat.html").read_text(encoding="utf-8")
    events_js = slice_events_js(chat_src)
    later = poll_wrap(render_working(12, last_seq=24))
    new_run = poll_wrap(render_working(12, last_seq=2, run_id="run-events-next"))
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Events scroll proof</title>
<style>{css}
#messages {{ height: 360px; overflow: auto; }}
.transcript-filler {{ height: 720px; }}
.turn-details-body {{ max-height: 180px !important; }}
</style>
</head>
<body class="chat-body">
<div id="messages" class="messages">
  <div class="transcript-filler">transcript filler — not Events</div>
  {poll_wrap(inner)}
</div>
<button id="jump-latest" class="jump-latest" type="button" hidden>new messages</button>
<script>
  var msgs = document.getElementById('messages');
  function scrollBottom() {{ msgs.scrollTop = msgs.scrollHeight; }}
  function showJump(show) {{
    document.getElementById('jump-latest').hidden = !show;
  }}
  {events_js}
  window.__laterPoll = {json.dumps(later)};
  window.__newRunPoll = {json.dumps(new_run)};
  window.fakePollSwap = function (html) {{
    rememberEventsOpen();
    eventsIgnoreToggle = true;
    if (eventsOpen && html.indexOf('data-turn-events') !== -1) {{
      html = html.replace(
        '<details class="turn-details" data-turn-events>',
        '<details class="turn-details" data-turn-events open>'
      );
    }}
    document.getElementById('turn-poll').outerHTML = html;
    restoreEventsOpen();
    eventsIgnoreToggle = false;
  }};
</script>
</body></html>"""


def metrics(page) -> dict:
    return page.evaluate(
        """() => {
          const d = document.querySelector('#turn-poll details.turn-details');
          const body = d && d.querySelector('.turn-details-body');
          const jump = d && d.querySelector('.events-jump');
          const msgs = document.getElementById('messages');
          if (!d || !body) return null;
          return {
            open: !!d.open,
            bodyTop: body.scrollTop,
            bodyMax: body.scrollHeight - body.clientHeight,
            nearBottom: (body.scrollHeight - body.scrollTop - body.clientHeight) < 48,
            jumpHidden: !jump || jump.hidden,
            jumpText: jump ? (jump.textContent || '').trim() : '',
            n: body.querySelectorAll('.turn-events > li').length,
            msgsTop: msgs.scrollTop,
            follow: window.eventsFollow,
            unseen: window.eventsUnseen
          };
        }"""
    )


def main() -> int:
    out = shot_dir("events")
    log(PREFIX, f"screenshots -> {out}")
    tmp = tempfile.NamedTemporaryFile("w", suffix=".html", delete=False, encoding="utf-8")
    tmp.write(build_page_html())
    tmp.close()
    html_path = Path(tmp.name)
    try:
        with sync_playwright() as pw:
            try:
                browser = pw.chromium.launch(headless=True, channel="msedge")
            except Exception:
                browser = pw.chromium.launch(headless=True)
            ctx = browser.new_context(
                viewport={"width": 390, "height": 844},
                device_scale_factor=2,
                is_mobile=True,
                has_touch=True,
            )
            page = ctx.new_page()
            page.set_default_timeout(8000)
            page.goto(html_path.as_uri(), wait_until="networkidle")

            page.evaluate("() => { msgs.scrollTop = 40; }")
            trans_before = page.evaluate("() => msgs.scrollTop")

            page.click("#turn-poll details.turn-details > summary")
            page.wait_for_timeout(250)
            m = metrics(page)
            check(m is not None, "events panel metrics available")
            check(bool(m and m["open"]), "first expand opens the panel")
            check(bool(m and m["nearBottom"]), "first expand lands on latest events")
            check(bool(m and m["n"] == 12), f"fixed active window rendered (n={m and m['n']})")
            check(bool(m and m["jumpHidden"]), "no unseen chip on first open")
            shot(page, out, "events-open-latest-390", PREFIX)

            page.evaluate(
                """() => {
                  const body = document.querySelector('#turn-poll .turn-details-body');
                  body.scrollTop = 0;
                  body.dispatchEvent(new Event('scroll', {bubbles: true}));
                }"""
            )
            page.wait_for_timeout(150)
            m = metrics(page)
            check(bool(m and m["bodyTop"] < 40), "manual Events scroll left the bottom")
            check(bool(m and m["follow"] is False), "Events follow released")
            saved_top = m["bodyTop"] if m else 0
            shot(page, out, "events-manual-scroll-390", PREFIX)

            page.evaluate("html => fakePollSwap(html)", page.evaluate("() => window.__laterPoll"))
            page.wait_for_timeout(200)
            m = metrics(page)
            check(bool(m and m["open"]), "poll swap keeps Events open")
            check(bool(m and abs(m["bodyTop"] - saved_top) <= 2),
                  f"manual Events scroll survived poll swap ({m and m['bodyTop']} vs {saved_top})")
            check(bool(m and m["n"] == 12), "fixed window retained while newer events arrived")
            check(bool(m and not m["jumpHidden"]), "unseen-events chip after growth")
            check(m and ("↓" in (m["jumpText"] or "") or (m["jumpText"] or "").strip() == "\u2193"),
                  "unseen chip is a down arrow")
            check(abs((m["msgsTop"] if m else -1) - trans_before) <= 2,
                  "transcript scroll untouched by Events poll swap")
            shot(page, out, "events-unseen-after-swap-390", PREFIX)

            page.click("#turn-poll .events-jump")
            page.wait_for_timeout(200)
            m = metrics(page)
            check(bool(m and m["nearBottom"]), "jump-to-newest lands at bottom")
            check(bool(m and m["jumpHidden"]), "unseen chip hides after jump")
            shot(page, out, "events-jump-latest-390", PREFIX)

            page.evaluate("html => fakePollSwap(html)", page.evaluate("() => window.__laterPoll"))
            page.wait_for_timeout(200)
            m = metrics(page)
            check(bool(m and m["nearBottom"]), "near-bottom keeps following new events")
            check(bool(m and m["jumpHidden"]), "no unseen chip while following")
            shot(page, out, "events-follow-near-bottom-390", PREFIX)

            # A new run starts its sequence at a small value; the previous
            # run's high watermark must not mask its events.
            page.evaluate(
                """() => {
                  const body = document.querySelector('#turn-poll .turn-details-body');
                  body.scrollTop = 0;
                  body.dispatchEvent(new Event('scroll', {bubbles: true}));
                }"""
            )
            page.evaluate("html => fakePollSwap(html)", page.evaluate("() => window.__newRunPoll"))
            page.wait_for_timeout(200)
            m = metrics(page)
            check(bool(m and m["follow"] is False), "new-run manual scroll stays released")
            check(bool(m and not m["jumpHidden"]), "new run with low sequence shows unseen events")

            ctx.close()
            browser.close()
    finally:
        html_path.unlink(missing_ok=True)

    if FAILURES:
        log(PREFIX, f"{len(FAILURES)} FAIL")
        for item in FAILURES:
            log(PREFIX, "FAIL " + item)
        return 1
    log(PREFIX, "all checks PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
