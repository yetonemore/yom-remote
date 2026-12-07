"""Tests for /app/ unified-ui step 4 (jobs and the kanban door).

Verifies:
1. In /app/, Jobs sheet lists and opens jobs from /api/v1/jobs.
2. The confirm flow is required for actions (both machine actions and job start).
3. The kanban link goes to /hq/kanban (does not build a second board).
4. Touch targets: interactive controls >= 44px.
5. Viewports: 320px with font 22, 390x844 (phone), and 1280x800 (desktop), light and dark.
6. Generates screenshots under docs/shots/unified-ui-step4/.
"""

from __future__ import annotations

import json
import os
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
SHOTS_DIR = ROOT / "docs" / "shots" / "unified-ui-step4"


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
    data_dir = tmp_path_factory.mktemp("app_step4_data")
    work_dir = tmp_path_factory.mktemp("app_step4_work")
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
  - id: restart_bridge
    label: Restart Bridge
    description: Restart the bridge service
    confirm: Restart Bridge?
    command: ["{Path(sys.executable).as_posix()}", "-c", "print('restart-ok')"]
  - id: test_audit
    label: Run Audit
    description: Quick operational audit
    confirm: Run quick operational audit?
    command: ["{Path(sys.executable).as_posix()}", "-c", "print('audit-ok')"]
jobs:
  - id: overnight_audit
    label: Overnight Audit
    description: Run comprehensive system audit in background
    command: ["{Path(sys.executable).as_posix()}", "-c", "import time; print('step1'); time.sleep(0.2); print('done')"]
    timeout: 60
    idle_timeout: 30
  - id: backup_db
    label: Backup Database
    description: Snapshot store and logs
    command: ["{Path(sys.executable).as_posix()}", "-c", "print('backup-done')"]
    timeout: 30
    idle_timeout: 15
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


def test_jobs_sheet_lists_and_opens_job(app_server):
    """Jobs sheet lists jobs from /api/v1/jobs and clicking a job opens its details."""
    base = app_server["base"]

    # 1. Seed a job via the existing /api/v1/jobs endpoint
    req = urllib.request.Request(
        f"{base}/api/v1/jobs",
        data=json.dumps({"template_id": "overnight_audit", "title": "Overnight audit run"}).encode(),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req) as resp:
        assert resp.status == 201
        created_job = json.loads(resp.read().decode())
    job_id = created_job["id"]

    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        ctx = browser.new_context(viewport={"width": 390, "height": 844})
        page = ctx.new_page()
        page.goto(f"{base}/app/")
        page.wait_for_selector("#app")

        # Verify #btn-jobs and #nav-jobs are present
        assert page.locator("#btn-jobs").count() == 1
        assert page.locator("#nav-jobs").count() == 1

        # Open the jobs sheet
        page.click("#btn-jobs")
        page.wait_for_selector("#dlg-jobs[open]")

        # Verify templates are listed
        page.wait_for_selector("#jobs-templates-list li")
        templates_text = page.locator("#jobs-templates-list").inner_text()
        assert "Overnight Audit" in templates_text
        assert "Backup Database" in templates_text

        # Verify recent jobs are listed
        page.wait_for_selector(f'#jobs-list li[data-job-id="{job_id}"]')
        job_row = page.locator(f'#jobs-list li[data-job-id="{job_id}"]')
        assert "Overnight audit run" in job_row.inner_text()
        assert job_row.locator(".job-badge").count() == 1

        # Open the job details
        open_btn = job_row.locator(f'button[data-job-open="{job_id}"]')
        assert open_btn.count() == 1
        open_btn.click()

        # Verify job detail view is open
        page.wait_for_selector("#job-detail:not([hidden])")
        page.wait_for_selector("#job-detail-body dl.job-detail-fields")
        detail_text = page.locator("#job-detail-body").inner_text()
        assert job_id in detail_text
        assert "overnight_audit" in detail_text

        # Click Back button in job detail
        page.click("#btn-job-back")
        page.wait_for_selector("#job-detail", state="hidden")
        page.wait_for_selector("#jobs-main-view:not([hidden])")

        # Close the dialog
        page.click("#btn-jobs-close")
        page.wait_for_selector("#dlg-jobs", state="hidden")

        browser.close()


def test_confirm_flow_required_for_actions(app_server):
    """The confirm flow is required for actions:
    1. In Machine actions (dlg-actions): dismissing confirm prevents run; accepting confirm runs action.
    2. In Jobs sheet: starting a template requires the inline confirm step.
    """
    base = app_server["base"]

    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        ctx = browser.new_context(viewport={"width": 390, "height": 844})
        page = ctx.new_page()
        page.goto(f"{base}/app/")
        page.wait_for_selector("#app")

        # --- 1. Machine actions confirm flow ---
        page.click("#btn-actions")
        page.wait_for_selector("#dlg-actions[open]")
        page.wait_for_selector("#action-list li.action-row")

        # Find Run button for test_audit
        audit_row = page.locator("#action-list li.action-row").filter(has_text="Run Audit")
        run_btn = audit_row.locator("button.btn")

        # Case A: Dismiss dialog -> action must NOT run
        page.once("dialog", lambda dialog: dialog.dismiss())
        run_btn.click()
        time.sleep(0.3)
        assert page.locator("#action-result").is_hidden()

        # Case B: Accept dialog -> action runs and displays result
        page.once("dialog", lambda dialog: dialog.accept())
        run_btn.click()
        page.wait_for_selector("#action-result:not([hidden])")
        result_text = page.locator("#action-result").inner_text()
        assert "done" in result_text or "audit-ok" in result_text

        # Close actions sheet
        page.click('#dlg-actions button[value="cancel"]')
        page.wait_for_selector("#dlg-actions", state="hidden")

        # --- 2. Jobs sheet template start confirm flow ---
        page.click("#btn-jobs")
        page.wait_for_selector("#dlg-jobs[open]")
        page.wait_for_selector("#job-start-backup_db")

        # Track POST requests made to /api/v1/jobs
        job_posts = []
        page.on("request", lambda req: job_posts.append(req.url) if req.method == "POST" and "/api/v1/jobs" in req.url else None)

        # Initially confirm row is hidden, start button visible
        assert page.locator("#job-confirm-backup_db").is_hidden()
        assert page.locator("#job-start-backup_db").is_visible()

        # Click Start -> confirm row becomes visible, Start button hidden
        page.click("#job-start-backup_db")
        page.wait_for_selector("#job-confirm-backup_db:not([hidden])")
        assert page.locator("#job-start-backup_db").is_hidden()

        # Case A: Click Cancel in confirm row -> disarms without starting job
        page.click("#job-confirm-cancel-backup_db")
        page.wait_for_selector("#job-confirm-backup_db", state="hidden")
        assert page.locator("#job-start-backup_db").is_visible()
        # Verify no POST was made to /api/v1/jobs
        assert len(job_posts) == 0, f"Expected 0 POST requests to /api/v1/jobs after cancel, got {len(job_posts)}"

        # Case B: Click Start, then confirm "Yes, start" -> job starts
        page.click("#job-start-backup_db")
        page.wait_for_selector("#job-confirm-backup_db:not([hidden])")
        assert len(job_posts) == 0, f"POST was made before confirming Yes: {job_posts}"

        with page.expect_response(lambda res: "/api/v1/jobs" in res.url and res.request.method == "POST") as resp_info:
            page.click("#job-confirm-start-backup_db")

        assert len(job_posts) == 1, f"Expected exactly 1 POST request to /api/v1/jobs, got {len(job_posts)}"
        created_job_data = resp_info.value.json()
        started_job_id = created_job_data["id"]

        # Result shows success
        page.wait_for_selector("#job-result:not([hidden])")
        job_result_text = page.locator("#job-result").inner_text()
        assert "Started" in job_result_text

        # Verify the started job's real id is listed in recent jobs
        page.wait_for_selector(f'#jobs-list li[data-job-id="{started_job_id}"]')
        assert page.locator(f'#jobs-list li[data-job-id="{started_job_id}"]').count() == 1
        recent_text = page.locator("#jobs-list").inner_text()
        assert "Backup Database" in recent_text or "backup_db" in recent_text

        # Close jobs sheet
        page.click("#btn-jobs-close")
        page.wait_for_selector("#dlg-jobs", state="hidden")

        browser.close()


def test_kanban_link_goes_to_hq_kanban(app_server):
    """The kanban link goes to /hq/kanban (does not build a second board)."""
    base = app_server["base"]

    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        ctx = browser.new_context(viewport={"width": 390, "height": 844})
        page = ctx.new_page()
        page.goto(f"{base}/app/")
        page.wait_for_selector("#app")

        # Verify kanban links exist with href="/hq/kanban"
        btn_kanban = page.locator("#btn-kanban")
        assert btn_kanban.count() == 1
        assert btn_kanban.get_attribute("href") == "/hq/kanban"

        nav_kanban = page.locator("#nav-kanban")
        assert nav_kanban.count() == 1
        assert nav_kanban.get_attribute("href") == "/hq/kanban"

        # Click the kanban link in list-tools
        btn_kanban.click()
        page.wait_for_url("**/hq/kanban")
        assert page.url.endswith("/hq/kanban")

        # Verify page is the classic /hq/kanban board page
        heading = page.locator("h1, h2, title").first.inner_text()
        assert "kanban" in heading.lower() or "hermes" in heading.lower() or "kanban" in page.content().lower()

        browser.close()


def _seed_job_if_needed(base: str) -> None:
    try:
        with urllib.request.urlopen(f"{base}/api/v1/jobs?limit=1") as resp:
            data = json.loads(resp.read().decode())
            if data.get("jobs"):
                return
    except Exception:
        pass
    req = urllib.request.Request(
        f"{base}/api/v1/jobs",
        data=json.dumps({"template_id": "overnight_audit", "title": "Overnight audit run"}).encode(),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req) as resp:
        pass


def test_touch_targets_and_viewports(app_server):
    """Interactive touch targets >= 44px, and works at 320px with font 22."""
    base = app_server["base"]
    _seed_job_if_needed(base)

    with sync_playwright() as pw:
        browser = pw.chromium.launch()

        # 1. Check touch targets on phone viewport
        ctx = browser.new_context(viewport={"width": 390, "height": 844}, has_touch=True)
        page = ctx.new_page()
        page.goto(f"{base}/app/")
        page.wait_for_selector("#app")

        # Tool buttons
        btn_jobs_box = page.locator("#btn-jobs").bounding_box()
        assert btn_jobs_box is not None
        assert btn_jobs_box["height"] >= 43.5, f"#btn-jobs height {btn_jobs_box['height']} < 44px"
        assert btn_jobs_box["width"] >= 43.5, f"#btn-jobs width {btn_jobs_box['width']} < 44px"

        btn_kanban_box = page.locator("#btn-kanban").bounding_box()
        assert btn_kanban_box is not None
        assert btn_kanban_box["height"] >= 43.5, f"#btn-kanban height {btn_kanban_box['height']} < 44px"
        assert btn_kanban_box["width"] >= 43.5, f"#btn-kanban width {btn_kanban_box['width']} < 44px"

        # Open jobs sheet
        page.click("#btn-jobs")
        page.wait_for_selector("#dlg-jobs[open]")

        # Refresh button
        refresh_box = page.locator("#btn-jobs-refresh").bounding_box()
        assert refresh_box is not None
        assert refresh_box["height"] >= 43.5, f"Refresh button height {refresh_box['height']} < 44px"

        # Start button on template
        start_box = page.locator(".btn-job-start").first.bounding_box()
        assert start_box is not None
        assert start_box["height"] >= 43.5, f"Start button height {start_box['height']} < 44px"

        # Open button on recent job
        open_box = page.locator(".btn-job-open").first.bounding_box()
        assert open_box is not None
        assert open_box["height"] >= 43.5, f"Open button height {open_box['height']} < 44px"

        # Close button
        close_box = page.locator("#btn-jobs-close").bounding_box()
        assert close_box is not None
        assert close_box["height"] >= 43.5, f"Close button height {close_box['height']} < 44px"

        # Test confirm buttons touch targets
        page.locator(".btn-job-start").first.click()
        page.wait_for_selector(".confirm-row:not([hidden])")
        yes_box = page.locator(".btn-confirm-start").first.bounding_box()
        assert yes_box is not None
        assert yes_box["height"] >= 43.5
        cancel_box = page.locator(".btn-confirm-cancel").first.bounding_box()
        assert cancel_box is not None
        assert cancel_box["height"] >= 43.5
        page.locator(".btn-confirm-cancel").first.click()

        # Test job detail back button touch target
        page.locator(".btn-job-open").first.click()
        page.wait_for_selector("#job-detail:not([hidden])")
        back_box = page.locator("#btn-job-back").bounding_box()
        assert back_box is not None
        assert back_box["height"] >= 43.5
        assert back_box["width"] >= 43.5
        page.click("#btn-job-back")

        ctx.close()

        # 2. Check 320px with font 22 (narrow viewport, no horizontal overflow)
        ctx320 = browser.new_context(viewport={"width": 320, "height": 600})
        page320 = ctx320.new_page()
        page320.goto(f"{base}/app/")
        page320.wait_for_selector("#app")
        page320.evaluate("document.documentElement.style.setProperty('--font-root', '22px')")

        page320.click("#btn-jobs")
        page320.wait_for_selector("#dlg-jobs[open]")

        # Verify no horizontal scroll / overflow on dlg-jobs sheet
        overflow = page320.evaluate(
            "() => { const b = document.querySelector('#dlg-jobs .sheet-body'); return b.scrollWidth - b.clientWidth; }"
        )
        assert overflow <= 5, f"Horizontal overflow {overflow}px on 320px with font 22"

        # Open job details at 320px font 22
        page320.locator(".btn-job-open").first.click()
        page320.wait_for_selector("#job-detail:not([hidden])")
        overflow_detail = page320.evaluate(
            "() => { const b = document.querySelector('#dlg-jobs .sheet-body'); return b.scrollWidth - b.clientWidth; }"
        )
        assert overflow_detail <= 5, f"Horizontal overflow {overflow_detail}px in detail on 320px with font 22"

        ctx320.close()
        browser.close()


def test_generate_step4_screenshots(app_server):
    """Generates the required screenshots under docs/shots/unified-ui-step4/ at 390x844 and 1280x800, light and dark."""
    base = app_server["base"]
    _seed_job_if_needed(base)

    SHOTS_DIR.mkdir(parents=True, exist_ok=True)
    schemes = ["dark", "light"]

    with sync_playwright() as pw:
        browser = pw.chromium.launch()

        # 390x844 screenshots
        for scheme in schemes:
            ctx = browser.new_context(viewport={"width": 390, "height": 844})
            page = ctx.new_page()
            page.goto(f"{base}/app/")
            page.wait_for_selector("#app")
            page.evaluate(f"() => {{ document.documentElement.dataset.scheme = '{scheme}'; }}")
            page.reload()
            page.wait_for_selector("#app")
            page.evaluate(f"() => {{ document.documentElement.dataset.scheme = '{scheme}'; }}")

            # 1. Jobs sheet screenshot
            page.click("#btn-jobs")
            page.wait_for_selector("#dlg-jobs[open]")
            page.wait_for_selector("#jobs-templates-list li")
            page.wait_for_selector("#jobs-list li")
            time.sleep(0.3)
            shot_sheet = SHOTS_DIR / f"390x844_{scheme}_jobs_sheet.png"
            page.screenshot(path=str(shot_sheet))
            assert shot_sheet.exists() and shot_sheet.stat().st_size > 0

            # 2. Job detail screenshot
            page.locator(".btn-job-open").first.click()
            page.wait_for_selector("#job-detail:not([hidden])")
            time.sleep(0.3)
            shot_detail = SHOTS_DIR / f"390x844_{scheme}_job_detail.png"
            page.screenshot(path=str(shot_detail))
            assert shot_detail.exists() and shot_detail.stat().st_size > 0

            ctx.close()

        # 1280x800 screenshots
        for scheme in schemes:
            ctx = browser.new_context(viewport={"width": 1280, "height": 800})
            page = ctx.new_page()
            page.goto(f"{base}/app/")
            page.wait_for_selector("#app")
            page.evaluate(f"() => {{ document.documentElement.dataset.scheme = '{scheme}'; }}")
            page.reload()
            page.wait_for_selector("#app")
            page.evaluate(f"() => {{ document.documentElement.dataset.scheme = '{scheme}'; }}")

            # 1. Jobs sheet screenshot
            page.click("#btn-jobs")
            page.wait_for_selector("#dlg-jobs[open]")
            page.wait_for_selector("#jobs-templates-list li")
            page.wait_for_selector("#jobs-list li")
            time.sleep(0.3)
            shot_sheet = SHOTS_DIR / f"1280x800_{scheme}_jobs_sheet.png"
            page.screenshot(path=str(shot_sheet))
            assert shot_sheet.exists() and shot_sheet.stat().st_size > 0

            # 2. Job detail screenshot
            page.locator(".btn-job-open").first.click()
            page.wait_for_selector("#job-detail:not([hidden])")
            time.sleep(0.3)
            shot_detail = SHOTS_DIR / f"1280x800_{scheme}_job_detail.png"
            page.screenshot(path=str(shot_detail))
            assert shot_detail.exists() and shot_detail.stat().st_size > 0

            ctx.close()

        browser.close()


def test_failed_job_start_after_confirm_reports_failure_not_unconfirmed(app_server):
    """When a job start fails after confirmation (e.g. network abort), the notice
    must report failure / nothing was changed, NOT that it was unconfirmed."""
    base = app_server["base"]

    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        ctx = browser.new_context(viewport={"width": 390, "height": 844})
        page = ctx.new_page()
        page.goto(f"{base}/app/")
        page.wait_for_selector("#app")

        page.click("#btn-jobs")
        page.wait_for_selector("#dlg-jobs[open]")
        page.wait_for_selector("#job-start-backup_db")

        # Abort the POST request when user confirms
        page.route("**/api/v1/jobs", lambda route: route.abort() if route.request.method == "POST" else route.continue_())

        page.click("#job-start-backup_db")
        page.wait_for_selector("#job-confirm-backup_db:not([hidden])")
        page.click("#job-confirm-start-backup_db")

        # Result shows failure
        page.wait_for_selector("#job-result.action-err")
        job_result_text = page.locator("#job-result").inner_text()
        assert "Could not start that" in job_result_text

        # Notice shows error and must NOT say "It was not confirmed."
        page.wait_for_selector("#jobs-notice:not([hidden])")
        notice_text = page.locator("#jobs-notice").inner_text()
        assert "not confirmed" not in notice_text.lower()
        assert "Nothing was changed." in notice_text

        page.unroute("**/api/v1/jobs")
        page.click("#btn-jobs-close")
        page.wait_for_selector("#dlg-jobs", state="hidden")
        browser.close()


def test_no_control_overlap_at_320px_font22_with_confirm_row(app_server):
    """At 320px with root font 22, opening a confirm row must not cause Close
    or any other control to overlap another control."""
    base = app_server["base"]

    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        ctx = browser.new_context(viewport={"width": 320, "height": 600}, has_touch=True)
        page = ctx.new_page()
        page.goto(f"{base}/app/")
        page.wait_for_selector("#app")

        # Set root font to 22px
        page.evaluate("document.documentElement.style.setProperty('--font-root', '22px')")

        page.click("#btn-jobs")
        page.wait_for_selector("#dlg-jobs[open]")
        page.wait_for_selector(".btn-job-start")

        # Open confirm row on the first template
        first_start = page.locator(".btn-job-start").first
        first_start.click()
        page.wait_for_selector(".confirm-row:not([hidden])")

        # Close must still be a >= 44px touch target
        close_box = page.locator("#btn-jobs-close").bounding_box()
        assert close_box is not None
        assert close_box["height"] >= 43.5, f"Close button height {close_box['height']} < 44px"
        assert close_box["width"] >= 43.5, f"Close button width {close_box['width']} < 44px"

        # Check all visible interactive controls inside #dlg-jobs for overlaps
        controls_rects = page.evaluate(
            """() => {
                const dlg = document.querySelector('#dlg-jobs');
                const els = Array.from(dlg.querySelectorAll('button, a, input, select')).filter(el => {
                    if (el.hidden || el.closest('[hidden]')) return false;
                    const style = window.getComputedStyle(el);
                    if (style.display === 'none' || style.visibility === 'hidden' || style.opacity === '0') return false;
                    const r = el.getBoundingClientRect();
                    return r.width > 0 && r.height > 0;
                });
                return els.map(el => {
                    const r = el.getBoundingClientRect();
                    return {
                        id: el.id,
                        tag: el.tagName,
                        className: el.className,
                        text: (el.innerText || el.value || '').trim(),
                        left: r.left,
                        top: r.top,
                        right: r.right,
                        bottom: r.bottom,
                        width: r.width,
                        height: r.height,
                    };
                });
            }"""
        )

        assert len(controls_rects) >= 4  # Close, Refresh, confirm Yes, confirm Cancel, 2nd template Start, etc.

        for i in range(len(controls_rects)):
            for j in range(i + 1, len(controls_rects)):
                c1 = controls_rects[i]
                c2 = controls_rects[j]
                x_overlap = max(0, min(c1["right"], c2["right"]) - max(c1["left"], c2["left"]))
                y_overlap = max(0, min(c1["bottom"], c2["bottom"]) - max(c1["top"], c2["top"]))
                # If both x and y overlap by more than 1px, controls collide
                assert x_overlap <= 1 or y_overlap <= 1, (
                    f"Control overlap detected ({x_overlap:.1f}px x {y_overlap:.1f}px):\n"
                    f"  Control 1: <{c1['tag']} id='{c1['id']}' class='{c1['className']}'>{c1['text']}</{c1['tag']}> at {c1}\n"
                    f"  Control 2: <{c2['tag']} id='{c2['id']}' class='{c2['className']}'>{c2['text']}</{c2['tag']}> at {c2}"
                )

        # In particular, Close button must not overlap any other control:
        close_rect = next(c for c in controls_rects if c["id"] == "btn-jobs-close")
        for c in controls_rects:
            if c["id"] == "btn-jobs-close":
                continue
            x_overlap = max(0, min(close_rect["right"], c["right"]) - max(close_rect["left"], c["left"]))
            y_overlap = max(0, min(close_rect["bottom"], c["bottom"]) - max(close_rect["top"], c["top"]))
            assert x_overlap <= 1 or y_overlap <= 1, (
                f"Close button overlaps control {c['id'] or c['text']}: {x_overlap}x{y_overlap}"
            )

        browser.close()

