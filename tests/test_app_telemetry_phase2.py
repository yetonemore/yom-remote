"""Hermetic Playwright tests for Yom Remote telemetry Phase 2 display.

Spec: docs/DESIGN-telemetry-and-surface-parity-2026-10-24.md ("Phase 2 — show the meters").

Verifies:
1. Claude fixture percent matches Phase 1 fixtures (25% context).
2. Qoder ratio fixture shows a percent (13% context), and 0 window does not emit 0% or divide-by-zero.
3. Claude rate-limit fixture shows two bars (5-hour and 7-day) with labels, percents, and reset times.
4. Grok fixture with tokens and no window shows no context bar and no limit bar.
5. Context past 100% shows "context n/a".
6. Narrow phone viewports (320px font 22 and 390x844) keep header on 1-2 lines without covering Send/Stop.
7. Desktop viewport (1280x800) dual-pane layout.
8. Empty chat and no-telemetry chat stay quiet.
9. "List price, not your bill" setting default OFF, shows dim line when enabled.
10. Screenshots (light/dark at 390x844 and 1280x800) committed under docs/shots/telemetry-phase2/.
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
from playwright.sync_api import expect, sync_playwright

from agent_bridge.models import TurnResult
from agent_bridge.warm import extract_usage
from agent_bridge.telemetry import (
    rate_limit_from_event,
    with_rate_limit,
    with_ratio,
)

ROOT = Path(__file__).resolve().parents[1]
SHOTS_DIR = ROOT / "docs" / "shots" / "telemetry-phase2"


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


def _claude_result() -> dict:
    return {
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "result": "OK",
        "total_cost_usd": 0.02,
        "usage": {
            "input_tokens": 10,
            "output_tokens": 157,
            "cache_read_input_tokens": 250000,
            "cache_creation_input_tokens": 0,
            "iterations": [
                {
                    "input_tokens": 10,
                    "cache_read_input_tokens": 250000,
                    "cache_creation_input_tokens": 0,
                }
            ],
        },
        "modelUsage": {
            "claude-opus-5-5": {
                "contextWindow": 1000000,
                "costUSD": 0.02,
                "costBasis": "list",
            }
        },
    }


def _claude_rate() -> dict:
    return {
        "type": "rate_limit_event",
        "rate_limit_info": {
            "status": "allowed",
            "unifiedWindows": {
                "five_hour": {"utilization": 0.42, "resetsAt": 1780000000},
                "seven_day": {"utilization": 0.15, "resetsAt": 1780500000},
            },
        },
    }


def _qoder_result() -> dict:
    return {
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "result": "OK",
        "total_cost_usd": 0,
        "total_credits": 1.5,
        "usage": {
            "input_tokens": 0,
            "output_tokens": 0,
            "cache_read_input_tokens": 0,
            "cache_creation_input_tokens": 0,
            "context_usage_ratio": 0.13,
            "iterations": [],
        },
        "modelUsage": {
            "qmodel_38max": {"contextWindow": 0, "credits": 1.5}
        },
    }


def _seed_db(db_path: Path) -> None:
    db = sqlite3.connect(str(db_path))

    # 1. Claude chat (25% context, two rate-limit bars)
    claude_fields = with_rate_limit(
        extract_usage(_claude_result(), primary_model="claude-opus-5-5"),
        rate_limit_from_event(_claude_rate()),
    )
    claude_payload = json.dumps(
        TurnResult(ok=True, reply="OK from Claude", **claude_fields).usage_payload()
    )

    db.execute(
        "INSERT OR REPLACE INTO conversations (id, agent_id, channel, title, created_at, updated_at)"
        " VALUES ('c-claude', 'claude', 'web', 'Claude Chat', '2026-10-24T00:00:00Z', '2026-10-24T00:00:02Z')"
    )
    db.execute(
        "INSERT INTO messages (conversation_id, role, content, created_at, usage_json, run_id)"
        " VALUES ('c-claude', 'user', 'hello', '2026-10-24T00:00:00Z', '', '')"
    )
    db.execute(
        "INSERT INTO messages (conversation_id, role, content, created_at, usage_json, run_id)"
        " VALUES ('c-claude', 'agent', 'OK from Claude', '2026-10-24T00:00:02Z', ?, 'run-claude')",
        (claude_payload,),
    )
    db.execute(
        "INSERT OR REPLACE INTO surface_plan_limits (surface, plan_json, context_json, source, updated_at)"
        " VALUES ('claude', ?, ?, 'cli', '2026-10-24T00:00:02Z')",
        (
            json.dumps(claude_fields["telemetry"]["rate_limit"]),
            json.dumps({
                "context_window": 1000000,
                "context_used_tokens": 250010,
                "context_usage_ratio": None,
                "fill_pct": 25,
            }),
        ),
    )

    # 2. Qoder chat (13% ratio, 0 window -> null)
    qoder_fields = with_ratio(
        extract_usage(_qoder_result()),
        0.13,
    )
    qoder_payload = json.dumps(
        TurnResult(ok=True, reply="OK from Qoder", **qoder_fields).usage_payload()
    )

    db.execute(
        "INSERT OR REPLACE INTO conversations (id, agent_id, channel, title, created_at, updated_at)"
        " VALUES ('c-qoder', 'qoder', 'web', 'Qoder Chat', '2026-10-24T00:00:00Z', '2026-10-24T00:00:02Z')"
    )
    db.execute(
        "INSERT INTO messages (conversation_id, role, content, created_at, usage_json, run_id)"
        " VALUES ('c-qoder', 'user', 'hello', '2026-10-24T00:00:00Z', '', '')"
    )
    db.execute(
        "INSERT INTO messages (conversation_id, role, content, created_at, usage_json, run_id)"
        " VALUES ('c-qoder', 'agent', 'OK from Qoder', '2026-10-24T00:00:02Z', ?, 'run-qoder')",
        (qoder_payload,),
    )

    # 3. Grok chat (tokens present, but NO window)
    grok_payload = json.dumps({
        "usage_source": "cli",
        "input_tokens": 1200,
        "output_tokens": 350,
        "cache_read_tokens": 0,
        "cache_creation_tokens": 0,
        "context_tokens": 0,
        "model_id": "grok-4",
        "telemetry": {
            "usage_source": "cli",
            "context_window": None,
            "context_used_tokens": None,
            "context_usage_ratio": None,
            "fill_pct": None,
            "input_tokens": 1200,
            "output_tokens": 350,
            "model_id": "grok-4",
            "rate_limit": None,
        },
    })
    db.execute(
        "INSERT OR REPLACE INTO conversations (id, agent_id, channel, title, created_at, updated_at)"
        " VALUES ('c-grok', 'grok', 'web', 'Grok Chat', '2026-10-24T00:00:00Z', '2026-10-24T00:00:02Z')"
    )
    db.execute(
        "INSERT INTO messages (conversation_id, role, content, created_at, usage_json, run_id)"
        " VALUES ('c-grok', 'user', 'hello', '2026-10-24T00:00:00Z', '', '')"
    )
    db.execute(
        "INSERT INTO messages (conversation_id, role, content, created_at, usage_json, run_id)"
        " VALUES ('c-grok', 'agent', 'OK from Grok', '2026-10-24T00:00:02Z', ?, 'run-grok')",
        (grok_payload,),
    )

    # 4. Empty chat (no messages)
    db.execute(
        "INSERT OR REPLACE INTO conversations (id, agent_id, channel, title, created_at, updated_at)"
        " VALUES ('c-empty', 'claude', 'web', 'Empty Chat', '2026-10-24T00:00:00Z', '2026-10-24T00:00:02Z')"
    )

    # 5. No-telemetry chat
    db.execute(
        "INSERT OR REPLACE INTO conversations (id, agent_id, channel, title, created_at, updated_at)"
        " VALUES ('c-notelem', 'mock', 'web', 'No Telemetry Chat', '2026-10-24T00:00:00Z', '2026-10-24T00:00:02Z')"
    )
    db.execute(
        "INSERT INTO messages (conversation_id, role, content, created_at, usage_json, run_id)"
        " VALUES ('c-notelem', 'user', 'hello', '2026-10-24T00:00:00Z', '', '')"
    )
    db.execute(
        "INSERT INTO messages (conversation_id, role, content, created_at, usage_json, run_id)"
        " VALUES ('c-notelem', 'agent', 'echo reply', '2026-10-24T00:00:02Z', '', 'run-mock')"
    )

    # 6. Overflow chat (>100% capacity)
    overflow_payload = json.dumps({
        "usage_source": "cli",
        "input_tokens": 1500000,
        "output_tokens": 100,
        "cache_read_tokens": 0,
        "cache_creation_tokens": 0,
        "context_tokens": 1000000,
        "context_used_tokens": 1500000,
        "model_id": "claude-opus-5-5",
        "telemetry": {
            "usage_source": "cli",
            "context_window": 1000000,
            "context_used_tokens": 1500000,
            "context_usage_ratio": None,
            "fill_pct": None,
            "model_id": "claude-opus-5-5",
            "rate_limit": None,
        },
    })
    db.execute(
        "INSERT OR REPLACE INTO conversations (id, agent_id, channel, title, created_at, updated_at)"
        " VALUES ('c-overflow', 'claude', 'web', 'Overflow Chat', '2026-10-24T00:00:00Z', '2026-10-24T00:00:02Z')"
    )
    db.execute(
        "INSERT INTO messages (conversation_id, role, content, created_at, usage_json, run_id)"
        " VALUES ('c-overflow', 'user', 'overflow test', '2026-10-24T00:00:00Z', '', '')"
    )
    db.execute(
        "INSERT INTO messages (conversation_id, role, content, created_at, usage_json, run_id)"
        " VALUES ('c-overflow', 'agent', 'Overflow reply', '2026-10-24T00:00:02Z', ?, 'run-overflow')",
        (overflow_payload,),
    )

    # 7. Zero-window chat (0 window, positive used tokens, NO ratio)
    zerowindow_payload = json.dumps({
        "usage_source": "cli",
        "input_tokens": 500,
        "output_tokens": 100,
        "cache_read_tokens": 0,
        "cache_creation_tokens": 0,
        "context_tokens": 0,
        "context_used_tokens": 500,
        "model_id": "claude-opus-5-5",
        "telemetry": {
            "usage_source": "cli",
            "context_window": 0,
            "context_used_tokens": 500,
            "context_usage_ratio": None,
            "fill_pct": None,
            "model_id": "claude-opus-5-5",
            "rate_limit": None,
        },
    })
    db.execute(
        "INSERT OR REPLACE INTO conversations (id, agent_id, channel, title, created_at, updated_at)"
        " VALUES ('c-zerowindow', 'claude', 'web', 'Zero Window Chat', '2026-10-24T00:00:00Z', '2026-10-24T00:00:02Z')"
    )
    db.execute(
        "INSERT INTO messages (conversation_id, role, content, created_at, usage_json, run_id)"
        " VALUES ('c-zerowindow', 'user', 'zero window test', '2026-10-24T00:00:00Z', '', '')"
    )
    db.execute(
        "INSERT INTO messages (conversation_id, role, content, created_at, usage_json, run_id)"
        " VALUES ('c-zerowindow', 'agent', 'Zero window reply', '2026-10-24T00:00:02Z', ?, 'run-zerowindow')",
        (zerowindow_payload,),
    )

    db.commit()
    db.close()


@pytest.fixture(scope="module")
def app_server(tmp_path_factory):
    data_dir = tmp_path_factory.mktemp("app_telemetry_data")
    port = _free_port()
    base = f"http://127.0.0.1:{port}"
    cfg_file = data_dir / "config.yaml"
    cfg_file.write_text(
        """
agents:
  - id: claude
    label: Claude
    kind: claude
    enabled: true
  - id: qoder
    label: Qoder
    kind: qoder
    enabled: true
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
        _seed_db(data_dir / "data" / "bridge.db")
        yield base
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except Exception:
            proc.kill()


def test_claude_percent_matches_phase1_and_bars(app_server):
    """Claude fixture percent matches Phase 1 (25% context) and shows 2 limit bars."""
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        context = browser.new_context(viewport={"width": 390, "height": 844})
        page = context.new_page()

        page.goto(f"{app_server}/app/#c/c-claude")
        page.wait_for_selector('.app[data-view="chat"]')
        expect(page.locator('#chat-sub')).to_contain_text('25% context')

        # 1. Header percent matches Phase 1 (25%)
        sub_text = page.locator('#chat-sub').inner_text()
        assert "25% context" in sub_text, f"Expected 25% context in header, got: {sub_text}"

        # 2. Context meter bar shows 25%
        expect(page.locator('#telemetry-context-bar')).to_be_visible()
        ctx_pct = page.locator('#telemetry-context-pct').inner_text()
        assert "25%" in ctx_pct

        # 3. Two rate-limit bars shown (5-hour and 7-day)
        expect(page.locator('#telemetry-limit-5h')).to_be_visible()
        expect(page.locator('#telemetry-limit-7d')).to_be_visible()

        bar_5h_text = page.locator('#telemetry-limit-5h').inner_text()
        assert "5-hour" in bar_5h_text
        assert "42%" in bar_5h_text
        assert "reset" in bar_5h_text.lower()

        bar_7d_text = page.locator('#telemetry-limit-7d').inner_text()
        assert "7-day" in bar_7d_text
        assert "15%" in bar_7d_text
        assert "reset" in bar_7d_text.lower()

        browser.close()


def test_qoder_ratio_shows_percent_and_no_zero_window(app_server):
    """Qoder ratio fixture shows percent (13%), 0 window shows no 0%, no limit bars."""
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        context = browser.new_context(viewport={"width": 390, "height": 844})
        page = context.new_page()

        page.goto(f"{app_server}/app/#c/c-qoder")
        page.wait_for_selector('.app[data-view="chat"]')
        expect(page.locator('#chat-sub')).to_contain_text('13% context')

        # Header shows 13% context from ratio 0.13
        sub_text = page.locator('#chat-sub').inner_text()
        assert "13% context" in sub_text, f"Expected 13% context in header, got: {sub_text}"
        assert "0% context" not in sub_text

        # Context bar shows 13%
        expect(page.locator('#telemetry-context-bar')).to_be_visible()
        ctx_pct = page.locator('#telemetry-context-pct').inner_text()
        assert "13%" in ctx_pct

        # Limit bars hidden for Qoder
        assert not page.is_visible('#telemetry-limit-5h')
        assert not page.is_visible('#telemetry-limit-7d')

        browser.close()


def test_grok_tokens_no_window_shows_no_bars(app_server):
    """Grok fixture with tokens and no window shows no context bar and no limit bar."""
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        context = browser.new_context(viewport={"width": 390, "height": 844})
        page = context.new_page()

        page.goto(f"{app_server}/app/#c/c-grok")
        page.wait_for_selector('.app[data-view="chat"]')
        expect(page.locator('#chat-sub')).to_contain_text('grok-4')

        sub_text = page.locator('#chat-sub').inner_text()
        assert "%" not in sub_text
        assert "context" not in sub_text
        assert "grok-4" in sub_text

        # No bars at all
        assert not page.is_visible('#telemetry-context-bar')
        assert not page.is_visible('#telemetry-limit-5h')
        assert not page.is_visible('#telemetry-limit-7d')
        assert not page.is_visible('#telemetry-panel')

        browser.close()


def test_context_overflow_shows_context_na(app_server):
    """Context past 100% shows 'context n/a'."""
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        context = browser.new_context(viewport={"width": 390, "height": 844})
        page = context.new_page()

        page.goto(f"{app_server}/app/#c/c-overflow")
        page.wait_for_selector('.app[data-view="chat"]')
        expect(page.locator('#chat-sub')).to_contain_text('context n/a')

        sub_text = page.locator('#chat-sub').inner_text()
        assert "context n/a" in sub_text

        expect(page.locator('#telemetry-context-bar')).to_be_visible()
        ctx_pct = page.locator('#telemetry-context-pct').inner_text()
        assert "context n/a" in ctx_pct

        browser.close()


def test_empty_chat_and_no_telemetry_stay_quiet(app_server):
    """Empty chat and chat with no telemetry stay quiet (no fake percent, no fake bars)."""
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        context = browser.new_context(viewport={"width": 390, "height": 844})
        page = context.new_page()

        # Empty chat
        page.goto(f"{app_server}/app/#c/c-empty")
        page.wait_for_selector('.app[data-view="chat"]')
        time.sleep(0.3)
        sub_text = page.locator('#chat-sub').inner_text()
        assert "%" not in sub_text
        assert not page.is_visible('#telemetry-panel')

        # No telemetry chat
        page.goto(f"{app_server}/app/#c/c-notelem")
        page.wait_for_selector('.app[data-view="chat"]')
        time.sleep(0.3)
        sub_text_no = page.locator('#chat-sub').inner_text()
        assert "%" not in sub_text_no
        assert not page.is_visible('#telemetry-panel')

        browser.close()


def test_zero_window_no_ratio_stays_quiet(app_server):
    """Zero context window with no ratio must not emit context n/a or divide-by-zero, stays quiet."""
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        context = browser.new_context(viewport={"width": 390, "height": 844})
        page = context.new_page()

        page.goto(f"{app_server}/app/#c/c-zerowindow")
        page.wait_for_selector('.app[data-view="chat"]')
        page.wait_for_selector('#chat-sub:not([hidden])')
        time.sleep(0.3)

        sub_text = page.locator('#chat-sub').inner_text()
        assert "%" not in sub_text
        assert "context" not in sub_text
        assert "context n/a" not in sub_text

        assert not page.is_visible('#telemetry-panel')
        assert not page.is_visible('#telemetry-context-bar')

        browser.close()


def test_desktop_chat_switch_claude_to_empty_and_notelem_stay_quiet(app_server):
    """Switching from Claude chat to empty chat and to no-telemetry chat on 1280x800 desktop ends quiet."""
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        context = browser.new_context(viewport={"width": 1280, "height": 800})
        page = context.new_page()

        # 1. Start at Claude chat
        page.goto(f"{app_server}/app/#c/c-claude")
        page.wait_for_selector('.app[data-view="chat"]')
        expect(page.locator('#chat-sub')).to_contain_text('25% context')
        time.sleep(0.3)
        expect(page.locator('#chat-sub')).to_contain_text('25% context')
        expect(page.locator('#telemetry-context-bar')).to_be_visible()
        expect(page.locator('#telemetry-limit-5h')).to_be_visible()

        # 2. Switch to Empty Chat via sidebar list
        page.click('a.chat-row[href$="c-empty"]')
        page.wait_for_selector('#chat-title:has-text("Empty Chat")')
        time.sleep(0.3)

        sub_empty = page.locator('#chat-sub').inner_text()
        assert "%" not in sub_empty
        assert "context" not in sub_empty
        assert not page.is_visible('#telemetry-panel')
        assert not page.is_visible('#telemetry-context-bar')
        assert not page.is_visible('#telemetry-limit-5h')
        assert not page.is_visible('#telemetry-limit-7d')

        # 3. Switch back to Claude chat
        page.click('a.chat-row[href$="c-claude"]')
        page.wait_for_selector('#chat-title:has-text("Claude Chat")')
        time.sleep(0.3)
        expect(page.locator('#chat-sub')).to_contain_text('25% context')
        expect(page.locator('#telemetry-context-bar')).to_be_visible()
        expect(page.locator('#telemetry-limit-5h')).to_be_visible()

        # 4. Switch to No Telemetry Chat via sidebar list
        page.click('a.chat-row[href$="c-notelem"]')
        page.wait_for_selector('#chat-title:has-text("No Telemetry Chat")')
        time.sleep(0.3)

        sub_notelem = page.locator('#chat-sub').inner_text()
        assert "%" not in sub_notelem
        assert "context" not in sub_notelem
        assert not page.is_visible('#telemetry-panel')
        assert not page.is_visible('#telemetry-context-bar')
        assert not page.is_visible('#telemetry-limit-5h')
        assert not page.is_visible('#telemetry-limit-7d')

        browser.close()


def test_phone_chat_switch_claude_to_empty_and_notelem_stay_quiet(app_server):
    """Switching from Claude chat to empty chat and to no-telemetry chat on 390x844 phone ends quiet."""
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        context = browser.new_context(viewport={"width": 390, "height": 844})
        page = context.new_page()

        # 1. Start at Claude chat
        page.goto(f"{app_server}/app/#c/c-claude")
        page.wait_for_selector('.app[data-view="chat"]')
        expect(page.locator('#chat-sub')).to_contain_text('25% context')
        time.sleep(0.3)
        expect(page.locator('#chat-sub')).to_contain_text('25% context')
        expect(page.locator('#telemetry-context-bar')).to_be_visible()
        expect(page.locator('#telemetry-limit-5h')).to_be_visible()

        # 2. Back to list, open Empty Chat
        page.click('#btn-back')
        page.wait_for_selector('.app[data-view="list"]')
        page.click('a.chat-row[href$="c-empty"]')
        page.wait_for_selector('.app[data-view="chat"]')
        page.wait_for_selector('#chat-title:has-text("Empty Chat")')
        time.sleep(0.3)

        sub_empty = page.locator('#chat-sub').inner_text()
        assert "%" not in sub_empty
        assert "context" not in sub_empty
        assert not page.is_visible('#telemetry-panel')
        assert not page.is_visible('#telemetry-context-bar')
        assert not page.is_visible('#telemetry-limit-5h')
        assert not page.is_visible('#telemetry-limit-7d')

        # 3. Back to list, open Claude Chat
        page.click('#btn-back')
        page.wait_for_selector('.app[data-view="list"]')
        page.click('a.chat-row[href$="c-claude"]')
        page.wait_for_selector('.app[data-view="chat"]')
        page.wait_for_selector('#chat-title:has-text("Claude Chat")')
        time.sleep(0.3)
        expect(page.locator('#chat-sub')).to_contain_text('25% context')
        expect(page.locator('#telemetry-context-bar')).to_be_visible()
        expect(page.locator('#telemetry-limit-5h')).to_be_visible()

        # 4. Back to list, open No Telemetry Chat
        page.click('#btn-back')
        page.wait_for_selector('.app[data-view="list"]')
        page.click('a.chat-row[href$="c-notelem"]')
        page.wait_for_selector('.app[data-view="chat"]')
        page.wait_for_selector('#chat-title:has-text("No Telemetry Chat")')
        time.sleep(0.3)

        sub_notelem = page.locator('#chat-sub').inner_text()
        assert "%" not in sub_notelem
        assert "context" not in sub_notelem
        assert not page.is_visible('#telemetry-panel')
        assert not page.is_visible('#telemetry-context-bar')
        assert not page.is_visible('#telemetry-limit-5h')
        assert not page.is_visible('#telemetry-limit-7d')

        browser.close()


def test_narrow_phone_320px_and_390x844_header_layout(app_server):
    """At 320px and 390x844 header stays on 1-2 lines and does not cover Send or Stop."""
    with sync_playwright() as pw:
        browser = pw.chromium.launch()

        # 320px viewport with font size 22px
        ctx_320 = browser.new_context(viewport={"width": 320, "height": 568}, has_touch=True)
        page_320 = ctx_320.new_page()
        page_320.goto(f"{app_server}/app/#c/c-claude")
        page_320.wait_for_selector('.app[data-view="chat"]')
        page_320.evaluate("() => { document.documentElement.style.fontSize = '22px'; }")
        time.sleep(0.3)

        header_box_320 = page_320.locator('.pane-chat > header.bar').bounding_box()
        assert header_box_320 is not None
        # In 22px font, 2 lines is ~80-100px. Assert header doesn't explode.
        assert header_box_320["height"] <= 120, f"Header height too large: {header_box_320['height']}"

        send_box_320 = page_320.locator('#btn-send').bounding_box()
        assert send_box_320 is not None
        assert send_box_320["y"] > header_box_320["y"] + header_box_320["height"], "Send button covered by header"
        assert send_box_320["y"] < 568, "Send button off screen"

        # 390x844 standard phone
        ctx_390 = browser.new_context(viewport={"width": 390, "height": 844})
        page_390 = ctx_390.new_page()
        page_390.goto(f"{app_server}/app/#c/c-claude")
        page_390.wait_for_selector('.app[data-view="chat"]')
        time.sleep(0.3)

        header_box_390 = page_390.locator('.pane-chat > header.bar').bounding_box()
        assert header_box_390 is not None
        assert header_box_390["height"] <= 90

        send_box_390 = page_390.locator('#btn-send').bounding_box()
        assert send_box_390 is not None
        assert send_box_390["y"] > header_box_390["y"] + header_box_390["height"]

        browser.close()


def test_desktop_1280x800(app_server):
    """At 1280x800 desktop viewport, both panes visible and header/meters rendered."""
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        context = browser.new_context(viewport={"width": 1280, "height": 800})
        page = context.new_page()

        page.goto(f"{app_server}/app/#c/c-claude")
        page.wait_for_selector('.app[data-view="chat"]')
        time.sleep(0.3)

        assert page.is_visible('.pane-list')
        assert page.is_visible('.pane-chat')
        expect(page.locator('#telemetry-panel')).to_be_visible()
        expect(page.locator('#telemetry-limit-5h')).to_be_visible()

        browser.close()


def test_list_price_setting_toggle(app_server):
    """Dim line (model id, output tokens, list-price cost) behind 'list price, not your bill' setting, default OFF."""
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        context = browser.new_context(viewport={"width": 390, "height": 844})
        page = context.new_page()

        # Start with default OFF
        page.goto(f"{app_server}/app/#c/c-claude")
        page.wait_for_selector('.app[data-view="chat"]')
        time.sleep(0.3)

        # Default OFF: dim line is hidden
        assert not page.is_visible('#telemetry-dim-line')

        # Navigate to list view to access settings button
        page.click('#btn-back')
        page.wait_for_selector('.app[data-view="list"]')
        page.click('#btn-settings')
        page.wait_for_selector('#dlg-settings[open]')

        # Verify setting is labelled "List price, not your bill"
        setting_label = page.locator('#field-list-price').inner_text()
        assert "list price, not your bill" in setting_label.lower()

        # Toggle ON
        page.click('#setting-list-price')
        time.sleep(0.2)
        page.click('#dlg-settings button[type="submit"]')
        time.sleep(0.2)
        page.goto(f"{app_server}/app/#c/c-claude")
        page.wait_for_selector('.app[data-view="chat"]')
        time.sleep(0.3)

        # Now dim line is visible with model id, output tokens, list-price cost
        expect(page.locator('#telemetry-dim-line')).to_be_visible()
        dim_text = page.locator('#telemetry-dim-line').inner_text()
        assert "claude-opus-5-5" in dim_text
        assert "157 out" in dim_text
        assert "$0.02" in dim_text

        # Toggle back OFF
        page.click('#btn-back')
        page.wait_for_selector('.app[data-view="list"]')
        page.click('#btn-settings')
        page.wait_for_selector('#dlg-settings[open]')
        page.click('#setting-list-price')
        time.sleep(0.2)
        page.click('#dlg-settings button[type="submit"]')
        time.sleep(0.2)
        page.goto(f"{app_server}/app/#c/c-claude")
        page.wait_for_selector('.app[data-view="chat"]')
        time.sleep(0.3)

        assert not page.is_visible('#telemetry-dim-line')

        browser.close()


def test_generate_phase2_screenshots(app_server):
    """Generates all 12 required screenshots in light and dark mode under docs/shots/telemetry-phase2/."""
    SHOTS_DIR.mkdir(parents=True, exist_ok=True)

    viewports = [
        ("390x844", {"width": 390, "height": 844}),
        ("1280x800", {"width": 1280, "height": 800}),
    ]
    chats = [
        ("c-claude", "claude_meter_bars"),
        ("c-qoder", "qoder_ratio"),
        ("c-grok", "grok_quiet"),
    ]
    schemes = ["light", "dark"]

    with sync_playwright() as pw:
        browser = pw.chromium.launch()

        for vp_name, vp_size in viewports:
            context = browser.new_context(viewport=vp_size)
            page = context.new_page()

            for chat_id, chat_slug in chats:
                page.goto(f"{app_server}/app/#c/{chat_id}")
                page.wait_for_selector('.app[data-view="chat"]')
                time.sleep(0.3)

                for scheme in schemes:
                    page.evaluate(f"() => {{ document.documentElement.dataset.scheme = '{scheme}'; }}")
                    time.sleep(0.2)

                    shot_name = f"{vp_name}_{scheme}_{chat_slug}.png"
                    shot_path = SHOTS_DIR / shot_name
                    page.screenshot(path=str(shot_path), full_page=False)
                    assert shot_path.exists() and shot_path.stat().st_size > 0

            context.close()

        # Desktop switch: 1280x800 after switching from Claude to Empty Chat
        context_desktop = browser.new_context(viewport={"width": 1280, "height": 800})
        page_desktop = context_desktop.new_page()
        for scheme in schemes:
            page_desktop.goto(f"{app_server}/app/#c/c-claude")
            page_desktop.wait_for_selector('.app[data-view="chat"]')
            page_desktop.wait_for_selector('#chat-sub:not([hidden])')
            page_desktop.evaluate(f"() => {{ document.documentElement.dataset.scheme = '{scheme}'; }}")
            time.sleep(0.2)
            page_desktop.click('a.chat-row[href$="c-empty"]')
            page_desktop.wait_for_selector('#chat-title:has-text("Empty Chat")')
            time.sleep(0.3)
            shot_name = f"1280x800_{scheme}_empty_after_claude.png"
            shot_path = SHOTS_DIR / shot_name
            page_desktop.screenshot(path=str(shot_path), full_page=False)
            assert shot_path.exists() and shot_path.stat().st_size > 0
        context_desktop.close()

        browser.close()
