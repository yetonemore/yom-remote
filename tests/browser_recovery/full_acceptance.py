"""Bounded Luna acceptance for durable chat/reconnect/session identity.

This is a manual browser harness.  It starts one temporary mock server whose
runner is a delayed in-process fake; it never invokes a provider or reads live
configuration/data.  Exit status is non-zero for any failed assertion.
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[2]
FORBIDDEN = {8765, 8770}
FAILURES: list[str] = []


def check(value: bool, label: str) -> None:
    print(("PASS " if value else "FAIL ") + label, flush=True)
    if not value:
        FAILURES.append(label)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = int(s.getsockname()[1])
    if port in FORBIDDEN:
        raise RuntimeError("selected forbidden port")
    return port


def server_script(path: Path, port: int, data_dir: Path, token: str) -> None:
    # The fake deliberately delays the first turn so reload/poll/reconnect
    # assertions observe a real running state without any CLI/provider.
    code = f'''import asyncio, sys
sys.path.insert(0, {str(ROOT / "src")!r})
from agent_bridge.config import BridgeConfig
from agent_bridge.models import AgentProfile, TurnResult
from agent_bridge.web.app import create_app

class DelayedFake:
    mock_mode = True
    count = 0
    in_flight = 0
    sessions = []
    async def run_turn(self, profile, prompt, agent_session_id="", **kw):
        DelayedFake.count += 1
        DelayedFake.in_flight += 1
        sid = agent_session_id or "fake-session-001"
        DelayedFake.sessions.append(sid)
        try:
            await asyncio.sleep(3.5 if prompt.startswith("failure probe") else 0.6)
            return TurnResult(ok=True, reply="LUNA-ACCEPTANCE-REPLY: " + prompt,
                               agent_session_id=sid)
        finally:
            DelayedFake.in_flight -= 1

cfg = BridgeConfig(provider_mode="mock", auth_token={token!r},
    host="127.0.0.1", port={port}, data_dir={str(data_dir)!r},
    machine_name="Luna-Server",
    workspace_roots=[{str(data_dir)!r}],
    agents=[AgentProfile(id="grok", label="Grok Build", kind="mock",
                         permission_mode="dontAsk", cwd={str(data_dir)!r})])
app = create_app(cfg)
app.state.service.runner = DelayedFake()
from fastapi.responses import JSONResponse
@app.get("/_acceptance/fake-state")
async def fake_state():
    return JSONResponse({{"calls": DelayedFake.count, "in_flight": DelayedFake.in_flight,
                         "sessions": list(DelayedFake.sessions)}})
import uvicorn
uvicorn.run(app, host="127.0.0.1", port={port}, log_level="warning")
'''
    path.write_text(code, encoding="utf-8")


def wait_health(base: str) -> None:
    import urllib.request
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(base + "/health", timeout=1) as r:
                if r.status == 200:
                    return
        except Exception:
            time.sleep(0.1)
    raise RuntimeError("isolated mock did not become healthy")


def visible_final_count(page) -> int:
    return page.locator(".bubble-agent").filter(has_text="LUNA-ACCEPTANCE-REPLY:").count()


def api_json(request, url: str, **kwargs) -> dict:
    response = request.get(url, **kwargs)
    check(response.ok, f"API GET {url.rsplit('/', 1)[-1]} succeeds")
    return response.json() if response.ok else {}


def reachable_last(page, selector: str) -> bool:
    return page.evaluate("""sel => {
      const rows = document.querySelectorAll(sel);
      if (!rows.length) return false;
      const e = rows[rows.length - 1];
      e.scrollIntoView({block: 'end', inline: 'nearest'});
      const r = e.getBoundingClientRect();
      return r.width > 0 && r.height > 0 && r.top >= 0 && r.bottom <= innerHeight;
    }""", selector)


def wait_idle(request, api_url: str, timeout: float = 12) -> dict:
    deadline = time.monotonic() + timeout
    latest = {}
    while time.monotonic() < deadline:
        response = request.get(api_url)
        if response.ok:
            latest = response.json()
            if not latest.get("running"):
                return latest
        time.sleep(0.15)
    return latest


def main() -> int:
    started = time.monotonic()
    hard_deadline = started + float(os.environ.get("YOMR_ACCEPT_DEADLINE_S", "240"))
    print("ACCEPTANCE START", flush=True)
    port = free_port()
    token = os.environ.get("YOMR_MOCK_TOKEN", "luna-acceptance-token")
    base = f"http://127.0.0.1:{port}"
    temp = Path(tempfile.mkdtemp(prefix="yomr-luna-accept-"))
    data_dir = temp / "data"
    data_dir.mkdir()
    (data_dir / "acceptance-fixture.txt").write_text("fixture\n", encoding="utf-8")
    runner = temp / "serve.py"
    server_script(runner, port, data_dir, token)
    py = os.environ.get("YOMR_SERVER_PYTHON", sys.executable)
    env = os.environ.copy()
    env["PYTHONPATH"] = str(ROOT / "src") + os.pathsep + env.get("PYTHONPATH", "")
    proc = subprocess.Popen([py, str(runner)], cwd=str(ROOT), env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        wait_health(base)
        with sync_playwright() as pw:
            browser_opts = {"headless": True}
            channel = os.environ.get("YOMR_BROWSER_CHANNEL")
            if not channel and sys.platform.startswith("win"):
                channel = "msedge"
            if channel:
                browser_opts["channel"] = channel
            browser = pw.chromium.launch(**browser_opts)
            ctx = browser.new_context(viewport={"width": 390, "height": 844},
                                      is_mobile=True, has_touch=True)
            # Avoid the service worker masking controlled route failures.
            ctx.add_init_script("if (navigator.serviceWorker) navigator.serviceWorker.register = () => Promise.resolve({});")
            page = ctx.new_page()
            page.set_default_timeout(8000)
            if time.monotonic() > hard_deadline:
                raise RuntimeError("acceptance deadline before first page")
            page.goto(f"{base}/?token={token}", wait_until="networkidle")
            print("ACCEPTANCE PHASE chat-open", flush=True)

            # BL-148: one send, one durable/visible final across running-page
            # reload and repeated polling.  This exercises the real route/UI.
            page.click("button.fab-new-chat")
            page.click("#new-chat-start-btn")
            page.wait_for_url("**/c/**")
            conv = page.url
            page.fill("#composer-text", "exactly once")
            page.click("#send-btn")
            page.wait_for_timeout(200)
            page.reload(wait_until="domcontentloaded")
            page.wait_for_timeout(1300)
            page.reload(wait_until="networkidle")
            count = visible_final_count(page)
            check(count == 1, f"BL-148 exactly one visible final after reload (count={count})")
            msgs = page.locator(".bubble-agent .bubble-content").filter(has_text="LUNA-ACCEPTANCE-REPLY:").all_text_contents()
            check(len(msgs) == 1 and "exactly once" in msgs[0], "BL-148 durable reply text appears once")

            # The same reply must remain an ordinary durable API row on
            # repeated reads, then a second identical turn must add exactly
            # one more row (with its own run/message identity).
            conv_id = conv.rstrip("/").rsplit("/", 1)[-1]
            api_base = base + "/api/v1/conversations/" + conv_id
            first = api_json(page.request, api_base)
            second = api_json(page.request, api_base)
            first_run = api_json(page.request, api_base + "/run")
            agent_rows = [m for m in first.get("messages", []) if m.get("role") == "agent"]
            check(len(agent_rows) == 1 and agent_rows[0]["content"] == msgs[0],
                  "BL-148 first final is one durable agent row")
            check(second.get("messages") == first.get("messages"),
                  "BL-148 repeated API poll is stable and does not replay")
            page.fill("#composer-text", "exactly once")
            page.click("#send-btn")
            page.wait_for_timeout(1300)
            repeated = api_json(page.request, api_base)
            second_run = api_json(page.request, api_base + "/run")
            repeated_rows = [m for m in repeated.get("messages", []) if m.get("role") == "agent"]
            check(len(repeated_rows) == 2 and repeated_rows[0]["content"] == repeated_rows[1]["content"],
                  "BL-148 two identical replies each persist as durable rows")
            check(len({m["id"] for m in repeated_rows}) == 2 and
                  first_run.get("run", {}).get("run_id") != second_run.get("run", {}).get("run_id"),
                  "BL-148 repeated replies have distinct durable message/run identities")
            page.reload(wait_until="networkidle")
            check(visible_final_count(page) == 2,
                  "BL-148 repeated reload renders both durable finals")
            print("ACCEPTANCE PHASE bl-148-done", flush=True)
            if time.monotonic() > hard_deadline:
                raise RuntimeError("acceptance deadline after BL-148")

            # BL-149: one failed poll while /health is healthy must not change
            # the monitor to offline.  Then restore normal polling and require
            # the healthy state to remain online.
            failed_polls = []
            def abort_inflight_turn(route):
                failed_polls.append(route.request.url)
                route.abort()
            # The browser's HTMX turn poll is the rendered /new route.
            page.route("**/new*", abort_inflight_turn)
            page.fill("#composer-text", "failure probe")
            page.click("#send-btn")
            poll_until = time.monotonic() + 3
            while time.monotonic() < poll_until and not failed_polls:
                page.wait_for_timeout(100)
            check(bool(failed_polls), "BL-149 controlled /new poll failure was exercised in flight")
            page.wait_for_timeout(400)
            label = page.locator(".icon-machine-state").first.get_attribute("aria-label") or ""
            check("offline" not in label.lower(), "BL-149 single poll failure does not claim machine offline")
            page.unroute("**/new*")
            wait_idle(page.request, api_base, timeout=12)
            page.wait_for_timeout(2300)
            label = page.locator(".icon-machine-state").first.get_attribute("aria-label") or ""
            check("online" in label.lower() or "active" in label.lower(), "BL-149 healthy poll recovers truthful online state")

            # Two consecutive in-flight poll failures must exercise the
            # reconnect path.  A 200 health response with degraded JSON is
            # deliberately supplied: HTTP reachability alone is not bridge
            # health, and must not trigger a reload loop or discard a draft.
            failed_polls.clear()
            def degraded_health(route):
                route.fulfill(status=200, content_type="application/json",
                               body='{"ok":false,"degraded":true}')
            page.route("**/new*", abort_inflight_turn)
            page.route("**/health", degraded_health)
            page.fill("#composer-text", "failure probe twice")
            page.click("#send-btn")
            # Wait until the accepted send clears the composer, then type a
            # new unsent draft. composerSent reset is not reconnect loss.
            page.wait_for_function(
                "() => (document.getElementById('composer-text')||{}).value === ''",
                timeout=5000,
            )
            page.fill("#composer-text", "draft survives reconnect")
            poll_until = time.monotonic() + 7
            while time.monotonic() < poll_until and len(failed_polls) < 2:
                page.wait_for_timeout(100)
            check(len(failed_polls) >= 2,
                  "BL-149 two successive /new poll failures occurred during one live turn")
            check(page.locator("#reconnect-banner").is_visible(),
                  "BL-149 repeated turn failures show reconnecting state")
            check(page.locator("#composer-text").input_value() == "draft survives reconnect",
                  "BL-149 reconnect probe does not lose an unsent draft")
            stable_url = page.url
            page.unroute("**/new*")
            page.unroute("**/health")
            wait_idle(page.request, api_base, timeout=12)
            page.wait_for_timeout(2300)
            check(page.url == stable_url, "BL-149 degraded health does not cause a reload loop")
            label = page.locator(".icon-machine-state").first.get_attribute("aria-label") or ""
            check("offline" not in label.lower(),
                  "BL-149 restored successful poll clears false offline state")
            print("ACCEPTANCE PHASE bl-149-done", flush=True)
            if time.monotonic() > hard_deadline:
                raise RuntimeError("acceptance deadline after BL-149")

            # BL-162 browser approximation: attach an existing session through
            # the public endpoint, reopen it, and require identity/history.
            r = page.request.post(base + "/attach", form={"agent_id": "grok",
                "session_id": "existing-session-001", "title": "Existing Luna"},
                max_redirects=0)
            location = r.headers.get("location", "")
            check(r.status == 303 and bool(location), "BL-162 attach returns a durable redirect")
            reopen = page.request.get(base + location)
            body = reopen.text()
            check(reopen.ok and "Existing Luna" in body, "BL-162 reopened page keeps conversation identity")
            # Seed history through the reopened UI, then reload the same URL.
            # The session id is intentionally abbreviated in the menu, so the
            # durable history plus stable conversation URL are the observable
            # identity contract here.
            page.goto(base + location, wait_until="networkidle")
            attached_id = location.rstrip("/").rsplit("/", 1)[-1]
            attached_api = base + "/api/v1/conversations/" + attached_id
            attached_before = api_json(page.request, attached_api)
            page.fill("#composer-text", "reopen history")
            page.click("#send-btn")
            page.wait_for_timeout(1300)
            attached_after = api_json(page.request, attached_api)
            run_after = api_json(page.request, attached_api + "/run")
            attached_agents = [m for m in attached_after.get("messages", []) if m.get("role") == "agent"]
            run = run_after.get("run", {})
            check(run.get("session_id") == "existing-session-001" and run.get("generation", 0) >= 1,
                  "BL-162 reopened run keeps exact attached session id")
            check(len(attached_agents) == 1, "BL-162 reopened conversation has one persisted final")
            page.reload(wait_until="networkidle")
            check("reopen history" in page.locator(".messages").text_content(),
                  "BL-162 reopened conversation retains durable history")
            attached_reload = api_json(page.request, attached_api)
            check(len([m for m in attached_reload.get("messages", []) if m.get("role") == "agent"]) == 1,
                  "BL-162 reopen reload does not replay the final")
            check(attached_before.get("conversation", {}).get("id") == attached_id,
                  "BL-162 attach identity is stable across API reopen")

            # Toolbar smoke on all page classes at representative phone and
            # desktop widths.  Side rails must leave content geometrically
            # reachable; this catches clipping that chat-only tests miss.
            for width, height in ((320, 568), (390, 844), (412, 915), (1280, 800)):
                page.set_viewport_size({"width": width, "height": height})
                for pos in ("top", "bottom", "left", "right"):
                    page.evaluate("p => setToolbar(p)", pos)
                    overflow = page.evaluate("() => document.documentElement.scrollWidth - document.documentElement.clientWidth")
                    check(overflow <= 2, f"toolbar {pos} chat {width} has no horizontal overflow")
                    check(reachable_last(page, ".messages > *"), f"toolbar {pos} chat {width} last row reachable")
            # Home and files are separate page classes; verify side placement
            # does not make their content unreachable at phone height.
            for path, marker, rows in (("/", "#home-machines", ".chat-row"), ("/files", ".files-toolbar", ".file-row")):
                page.goto(base + path, wait_until="networkidle")
                page.set_viewport_size({"width": 390, "height": 844})
                page.evaluate("() => setToolbar('left')")
                exists = page.locator(marker).count() > 0
                reachable = reachable_last(page, rows)
                check(exists and reachable, f"toolbar left {path} content remains reachable")
            ctx.close(); browser.close()
            print("ACCEPTANCE PHASE browser-closed", flush=True)
    except Exception as exc:
        print("ACCEPTANCE INCOMPLETE: " + type(exc).__name__ + ": " + str(exc), flush=True)
        raise
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
    if FAILURES:
        print("ACCEPTANCE FAILED: " + json.dumps(FAILURES), flush=True)
        return 1
    print("ACCEPTANCE PASSED", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
