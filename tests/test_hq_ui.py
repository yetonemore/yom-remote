"""Playwright tests and screenshots for HQ bubble, HQ screen, and HQ room UI.

JOB 353 / HQ-PHONE-CONTRACT.md:
1. Bubble visible when HQ is enabled and hidden when off.
2. Seat tap opens the chat.
3. Default composer goes to Coordinator.
4. Room send and render.
5. Error state with retry.
6. Phone-size screenshots (deviceScaleFactor 2) in Light and Dark mode.
"""

from __future__ import annotations

import http.server
import json
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]
SHOTS_DIR = ROOT / "docs" / "shots" / "hq-ui"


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


class FakeYomBotHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query)

        if path == "/api/v1/hq/seats":
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            shep_path = getattr(self.server, "coordinator_chat_path", "/c/test-shep-conv")
            planner_path = getattr(self.server, "planner_chat_path", "/c/test-planner-conv")
            seats_data = {
                "default_seat": "coordinator",
                "seats": [
                    {
                        "id": "coordinator",
                        "name": "Coordinator",
                        "role": "Chief of Staff",
                        "chat_path": shep_path,
                        "state": "idle",
                        "last_activity": "2026-11-07T14:29:16Z",
                        "open_tasks": 0,
                    },
                    {
                        "id": "planner",
                        "name": "Planner",
                        "role": "Security Officer",
                        "chat_path": planner_path,
                        "state": "working",
                        "last_activity": "2026-11-07T14:30:00Z",
                        "open_tasks": 1,
                    },
                    {
                        "id": "maintainer",
                        "name": "Maintainer",
                        "role": "Butler",
                        "chat_path": None,
                        "state": "idle",
                        "last_activity": "2026-11-07T12:00:00Z",
                        "open_tasks": 0,
                    },
                    {
                        "id": "engineer",
                        "name": "Engineer",
                        "role": "Chief Engineer",
                        "chat_path": "/c/test-engineer-conv",
                        "state": "waiting",
                        "last_activity": "2026-11-07T14:15:00Z",
                        "open_tasks": 2,
                    },
                    {
                        "id": "researcher",
                        "name": "Researcher",
                        "role": "Investigator",
                        "chat_path": "/c/test-researcher-conv",
                        "state": "idle",
                        "last_activity": "2026-11-07T13:45:00Z",
                        "open_tasks": 0,
                    },
                    {
                        "id": "librarian",
                        "name": "Librarian",
                        "role": "Archivist",
                        "chat_path": "/c/test-librarian-conv",
                        "state": "idle",
                        "last_activity": "2026-11-07T11:20:00Z",
                        "open_tasks": 0,
                    },
                    {
                        "id": "operator",
                        "name": "Operator",
                        "role": "Tactical Operations",
                        "chat_path": "/c/test-operator-conv",
                        "state": "idle",
                        "last_activity": "2026-11-07T10:05:00Z",
                        "open_tasks": 0,
                    },
                ],
            }
            self.wfile.write(json.dumps(seats_data).encode("utf-8"))
            return

        if path == "/api/v1/hq/room":
            if getattr(self.server, "fail_room", False):
                self.send_response(502)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps({"error": "HQ home simulated error"}).encode("utf-8"))
                return

            since = qs.get("since", [None])[0]
            msgs = list(self.server.room_messages)
            if since:
                idx = next((i for i, m in enumerate(msgs) if m["id"] == since), None)
                if idx is None:
                    self.send_response(404)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(json.dumps({
                        "ok": False, "error": "message not found", "type": "not_found",
                    }).encode("utf-8"))
                    return
                msgs = msgs[idx + 1 :]
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"messages": msgs}).encode("utf-8"))
            return

        if path == "/api/v1/hq/room/events":
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            # Send initial keepalive or wait
            self.wfile.write(b": keepalive\n\n")
            self.wfile.flush()
            return

        self.send_response(404)
        self.end_headers()

    def do_POST(self):
        parsed = urlparse(self.path)
        path = parsed.path
        length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(length).decode("utf-8") if length else ""
        parsed_body = json.loads(body) if body else {}

        if path == "/api/v1/hq/room":
            text = parsed_body.get("text", "")
            to = parsed_body.get("to", ["all"])
            msg_id = f"m{len(self.server.room_messages) + 1}"
            new_msg = {
                "id": msg_id,
                "round_id": f"round-{len(self.server.room_messages) + 1}",
                "from": "owner",
                "to": to,
                "text": text,
                "ts": "2026-11-07T14:35:00Z",
                "kind": "message",
            }
            self.server.room_messages.append(new_msg)

            # Also generate a response from Coordinator
            shep_msg = {
                "id": f"m{len(self.server.room_messages) + 1}",
                "round_id": new_msg["round_id"],
                "from": "coordinator",
                "to": ["all"],
                "text": f"Acknowledged: {text}",
                "ts": "2026-11-07T14:35:05Z",
                "kind": "message",
            }
            self.server.room_messages.append(shep_msg)

            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"round_id": new_msg["round_id"], "message_id": msg_id}).encode("utf-8"))
            return

        self.send_response(404)
        self.end_headers()


class FakeYomBot:
    def __init__(self):
        self.server = http.server.HTTPServer(("127.0.0.1", 0), FakeYomBotHandler)
        self.server.coordinator_chat_path = "/c/afe22aec204b"
        self.server.planner_chat_path = "/c/b1234567890a"
        self.server.fail_room_once = False
        self.server.room_messages = [
            {
                "id": "m1",
                "round_id": "r1",
                "from": "owner",
                "to": ["all"],
                "text": "Status report across all stations please.",
                "ts": "2026-11-07T14:00:00Z",
                "kind": "message",
            },
            {
                "id": "m2",
                "round_id": "r1",
                "from": "coordinator",
                "to": ["all"],
                "text": "All stations operational. Next sprint queue is primed.",
                "ts": "2026-11-07T14:01:00Z",
                "kind": "message",
            },
            {
                "id": "m3",
                "round_id": "r1",
                "from": "planner",
                "to": ["all"],
                "text": "Perimeter scans clean. Zero intrusion alerts in the last 24h.",
                "ts": "2026-11-07T14:02:00Z",
                "kind": "message",
            },
            {
                "id": "m4",
                "round_id": "r1",
                "from": "summary",
                "to": ["all"],
                "text": "All seven seats reporting nominal status. Security green, engineering standby.",
                "ts": "2026-11-07T14:03:00Z",
                "kind": "summary",
            },
        ]
        self.port = self.server.server_port
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture(scope="module")
def fake_yombot_service():
    yb = FakeYomBot()
    try:
        yield yb
    finally:
        yb.close()


@pytest.fixture(scope="module")
def app_server_hq(tmp_path_factory, fake_yombot_service):
    data_dir = tmp_path_factory.mktemp("app_hq_data")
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
        "BRIDGE_HQ_ENABLED": "1",
        "HERMES_HQ_BASE_URL": fake_yombot_service.base_url,
        "HERMES_HQ_TOKEN": "test-yombot-token",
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
        yield base, fake_yombot_service
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except Exception:
            proc.kill()


@pytest.fixture(scope="module")
def app_server_nohq(tmp_path_factory):
    data_dir = tmp_path_factory.mktemp("app_nohq_data")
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
"""
    )
    env = {
        **os.environ,
        "PYTHONPATH": str(ROOT / "src"),
        "BRIDGE_PROVIDER_MODE": "mock",
        "BRIDGE_DATA_DIR": str(data_dir / "data"),
        "BRIDGE_CONFIG_FILE": str(cfg_file),
        "BRIDGE_HQ_ENABLED": "0",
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


def test_hq_bubble_visibility_toggle(app_server_hq, app_server_nohq):
    """Verify bubble visible when HQ is enabled and hidden when off."""
    base_hq, _ = app_server_hq
    base_nohq = app_server_nohq

    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        # 1. When HQ is enabled
        page = browser.new_page(viewport={"width": 390, "height": 844})
        page.goto(f"{base_hq}/app/")
        page.wait_for_selector("#app")
        page.wait_for_selector("#bubble-hq")
        assert page.is_visible("#bubble-hq")
        assert "HQ" in page.inner_text("#bubble-hq")

        # 2. When HQ is disabled
        page2 = browser.new_page(viewport={"width": 390, "height": 844})
        page2.goto(f"{base_nohq}/app/")
        page2.wait_for_selector("#app")
        # Ensure bubble-hq is not visible
        assert not page2.is_visible("#bubble-hq")
        assert not page2.is_visible("#btn-hq")

        browser.close()


def test_seat_tap_opens_chat(app_server_hq):
    """Tapping a seat row opens that seat's chat view; seats without chat are disabled."""
    base_hq, fake_yb = app_server_hq

    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page(viewport={"width": 390, "height": 844})

        # Pre-seed Planner conversation in bridge
        req = urllib.request.Request(
            f"{base_hq}/api/v1/conversations",
            data=json.dumps({"agent_id": "grok", "title": "Planner Direct"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            planner_conv_id = data["id"]
        fake_yb.server.planner_chat_path = f"/c/{planner_conv_id}"

        # Navigate to HQ screen
        page.goto(f"{base_hq}/app/#hq")
        page.wait_for_selector("#pane-hq")
        page.wait_for_selector("#hq-seat-list li")

        # Check all 7 seat rows rendered
        rows = page.query_selector_all("#hq-seat-list .hq-seat-row")
        assert len(rows) == 7

        # Check Maintainer row shows 'chat not set up' and is disabled
        maintainer_row = page.query_selector('.hq-seat-row:has-text("Maintainer")')
        assert maintainer_row is not None
        assert "chat not set up" in maintainer_row.inner_text()
        assert maintainer_row.get_attribute("aria-disabled") == "true"

        # Check Coordinator, Planner, Engineer roles and state dots
        shep_row = page.query_selector('.hq-seat-row:has-text("Coordinator")')
        assert "Chief of Staff" in shep_row.inner_text()
        assert page.query_selector('.hq-seat-row:has-text("Coordinator") .state-idle') is not None

        engineer_row = page.query_selector('.hq-seat-row:has-text("Engineer")')
        assert "waiting for you" in engineer_row.inner_text()
        assert page.query_selector('.hq-seat-row:has-text("Engineer") .state-waiting') is not None

        # Tap Planner row -> opens Planner chat
        page.click('.hq-seat-row:has-text("Planner")')
        page.wait_for_url(f"**/#c/{planner_conv_id}")
        page.wait_for_selector("#pane-chat")
        assert page.is_visible("#pane-chat")
        assert "Planner Direct" in page.inner_text("#chat-title")

        browser.close()


def test_default_composer_goes_to_coordinator(app_server_hq):
    """The composer on HQ screen addresses Coordinator by default, sends message, then opens chat."""
    base_hq, fake_yb = app_server_hq

    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page(viewport={"width": 390, "height": 844})

        # Pre-seed Coordinator conversation in bridge
        req = urllib.request.Request(
            f"{base_hq}/api/v1/conversations",
            data=json.dumps({"agent_id": "grok", "title": "Coordinator Chat"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            shep_conv_id = data["id"]
        fake_yb.server.coordinator_chat_path = f"/c/{shep_conv_id}"

        page.goto(f"{base_hq}/app/#hq")
        page.wait_for_selector("#pane-hq")
        page.wait_for_selector("#hq-input")

        # Verify placeholder addresses Coordinator
        placeholder = page.get_attribute("#hq-input", "placeholder")
        assert "Coordinator" in placeholder

        # Send a prompt to Coordinator
        test_msg = "Hello Coordinator, need approval on deployment schedule"
        page.fill("#hq-input", test_msg)
        page.click("#btn-hq-send")

        # Expect transition into Coordinator's chat view
        page.wait_for_url(f"**/#c/{shep_conv_id}")
        page.wait_for_selector("#pane-chat")
        page.wait_for_selector("#msg-list .bubble-user")
        assert test_msg in page.inner_text("#msg-list")

        browser.close()


def test_room_send_and_render(app_server_hq):
    """HQ room renders messages with sender labels, recipient chips, and sends new rounds."""
    base_hq, fake_yb = app_server_hq

    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page(viewport={"width": 390, "height": 844})

        page.goto(f"{base_hq}/app/#hq/room")
        page.wait_for_selector("#pane-hq-room")
        page.wait_for_selector("#hq-room-msg-list .bubble-hq")

        # 1. Verify messages and labels
        bubbles = page.query_selector_all("#hq-room-msg-list .bubble-hq")
        assert len(bubbles) >= 4

        # Check sender labels: You, Coordinator, Planner, Summary
        text_content = page.inner_text("#hq-room-msg-list")
        assert "You" in text_content
        assert "Coordinator" in text_content
        assert "Planner" in text_content
        assert "Summary" in text_content or "SUMMARY" in text_content

        # Verify summary message is visually distinct with summary badge/class
        summary_bubble = page.query_selector(".bubble-hq-summary")
        assert summary_bubble is not None
        assert "Summary" in summary_bubble.inner_text() or "SUMMARY" in summary_bubble.inner_text()

        # 2. Verify recipient chips
        assert page.get_attribute('.chip-recipient[data-recipient="all"]', "aria-pressed") == "true"
        assert page.query_selector('.chip-recipient[data-recipient="coordinator"]') is not None

        # Toggle individual recipient chip
        page.click('.chip-recipient[data-recipient="coordinator"]')
        assert page.get_attribute('.chip-recipient[data-recipient="coordinator"]', "aria-pressed") == "true"
        assert page.get_attribute('.chip-recipient[data-recipient="all"]', "aria-pressed") == "false"

        # Toggle 'All' chip back
        page.click('.chip-recipient[data-recipient="all"]')
        assert page.get_attribute('.chip-recipient[data-recipient="all"]', "aria-pressed") == "true"
        assert page.get_attribute('.chip-recipient[data-recipient="coordinator"]', "aria-pressed") == "false"

        # 3. Send message in room
        test_room_msg = "Starting emergency sync round"
        page.fill("#hq-room-input", test_room_msg)
        page.click("#btn-room-send")

        # Expect new message to be appended and rendered
        page.wait_for_selector(f'.bubble-hq:has-text("{test_room_msg}")')
        assert test_room_msg in page.inner_text("#hq-room-msg-list")

        browser.close()


def test_room_error_state_and_retry(app_server_hq):
    """When loading room messages fails, error state is displayed with Retry."""
    base_hq, fake_yb = app_server_hq
    fake_yb.server.fail_room = True

    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page(viewport={"width": 390, "height": 844})

        page.goto(f"{base_hq}/app/#hq/room")
        page.wait_for_selector("#pane-hq-room")

        # Error notice and retry button should be visible
        page.wait_for_selector("#hq-room-notice:not([hidden])")
        assert page.is_visible("#hq-room-notice")
        assert page.is_visible("#btn-room-retry")

        # Clear error on server before clicking retry
        fake_yb.server.fail_room = False

        # Clicking retry recovers
        page.click("#btn-room-retry")
        page.wait_for_selector("#hq-room-msg-list .bubble-hq")
        assert not page.is_visible("#hq-room-notice")

        browser.close()


def test_capture_phone_screenshots(app_server_hq):
    """Capture phone-size screenshots (deviceScaleFactor 2) of HQ screen and room in light and dark."""
    base_hq, _ = app_server_hq
    SHOTS_DIR.mkdir(parents=True, exist_ok=True)

    with sync_playwright() as pw:
        browser = pw.chromium.launch()

        # Phone viewport: 390 x 844, scale factor 2
        for theme_scheme in ("dark", "light"):
            context = browser.new_context(
                viewport={"width": 390, "height": 844},
                device_scale_factor=2,
                color_scheme=theme_scheme,
            )
            page = context.new_page()

            # 1. HQ screen
            page.goto(f"{base_hq}/app/#hq")
            page.wait_for_selector("#pane-hq")
            page.wait_for_selector("#hq-seat-list li")
            page.evaluate(f"document.documentElement.dataset.scheme = '{theme_scheme}'")
            time.sleep(0.5)

            shot_hq = SHOTS_DIR / f"hq_screen_{theme_scheme}.png"
            page.screenshot(path=str(shot_hq))
            assert shot_hq.exists() and shot_hq.stat().st_size > 5000

            # 2. HQ room screen
            page.goto(f"{base_hq}/app/#hq/room")
            page.wait_for_selector("#pane-hq-room")
            page.wait_for_selector("#hq-room-msg-list .bubble-hq")
            page.evaluate(f"document.documentElement.dataset.scheme = '{theme_scheme}'")
            time.sleep(0.5)

            shot_room = SHOTS_DIR / f"hq_room_{theme_scheme}.png"
            page.screenshot(path=str(shot_room))
            assert shot_room.exists() and shot_room.stat().st_size > 5000

            # Also create hyphenated aliases
            (SHOTS_DIR / f"hq-screen-{theme_scheme}.png").write_bytes(shot_hq.read_bytes())
            (SHOTS_DIR / f"hq-room-{theme_scheme}.png").write_bytes(shot_room.read_bytes())

            context.close()

        browser.close()
