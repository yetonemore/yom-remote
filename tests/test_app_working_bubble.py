""" /app/ renders the classic working bubble, not a second design.

The CSS blocks under the working-indicator marker must stay byte-for-byte
with style.css (newline-normalized). The arm steps are the classic ones:
first tap does not stop, 3 s disarms, second tap stops once (AB-D41).
Geometry: at 360 px the bubble box matches classic within 2 px. At 1280 px
the chat pane is the split-view column, so absolute x/width are recorded
and the card must still be 92% of that column with the same height.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "src" / "agent_bridge" / "web" / "static"
STYLE = STATIC / "style.css"
BUBBLE = STATIC / "working-bubble.css"
APP = STATIC / "app"
NODE_TEST = ROOT / "tests" / "app_stop_arm.mjs"
GEOM = ROOT / "tests" / "app_bubble_geometry.mjs"
HOLD = ROOT / "tests" / "app_bubble_hold.py"

_A = "/* ---- Working indicator (poll placeholder, BL-025) ---- */"
_A_END = "/* BL-067: reconnecting banner"
_B = "/* BL-065: a turn silent"
_B_END = ".retry-row { align-self: center; }"


def _norm(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def classic_bubble_css(text: str) -> str:
    raw = _norm(text)
    a0 = raw.index(_A)
    a1 = raw.index(_A_END)
    b0 = raw.index(_B)
    b1 = raw.index(_B_END)
    return raw[a0:a1].rstrip() + "\n" + raw[b0:b1].rstrip() + "\n"


def test_working_bubble_css_matches_style():
    shared = classic_bubble_css(STYLE.read_text(encoding="utf-8"))
    extract = _norm(BUBBLE.read_text(encoding="utf-8"))
    assert _A in extract
    body = extract[extract.index(_A):].rstrip() + "\n"
    assert body == shared
    assert "line-height: 1.5;" in shared
    assert ".retry-row" not in body
    assert ".btn-stop {" not in body
    assert "--ctrl-w: 24px;" in extract
    assert "--ctrl-h: 24px;" in extract


def test_app_wires_the_classic_bubble():
    index = (APP / "index.html").read_text(encoding="utf-8")
    main = (APP / "main.js").read_text(encoding="utf-8")
    api = (APP / "api.js").read_text(encoding="utf-8")
    bubble = (APP / "working-bubble.js").read_text(encoding="utf-8")
    assert '<link rel="stylesheet" href="/static/working-bubble.css">' in index
    live = index.index('id="live"')
    poll = index.index('<div id="turn-poll" class="turn-poll" hidden></div>')
    assert live < poll
    assert "btn-stop" in index  # composer slot stays in the DOM
    assert "$('btn-stop').hidden = !running" not in main
    assert "$('btn-stop').hidden = true" in main
    assert "fillWorkingBubble" in main
    assert "createStopArm" in main
    assert "STOP_ARM_MS = 3000" in bubble
    assert "Stop turn?" in bubble
    assert "generation" in api
    assert "run_id" in api


def test_stop_arm_does_not_stop_on_the_first_tap():
    node = shutil.which("node")
    if node is None:
        pytest.fail("node is not on PATH")
    proc = subprocess.run(
        [node, str(NODE_TEST)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "6 checks passed" in proc.stdout


def _python() -> str:
    return sys.executable


def test_bubble_geometry_matches_classic_on_the_phone(tmp_path):
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    out = tmp_path / "geometry"
    out.mkdir()
    env = os.environ.copy()
    for key in list(env):
        if key.startswith(("BRIDGE_", "YOMG", "GATEWAY", "TELEGRAM", "HERMES_", "TG_")):
            env.pop(key, None)
    env["PYTHONPATH"] = str(ROOT / "src") + os.pathsep + env.get("PYTHONPATH", "")
    env["PYTHONUNBUFFERED"] = "1"
    env["APP_BUBBLE_DATA"] = str(tmp_path / "data")
    env["BRIDGE_PROVIDER_MODE"] = "mock"
    env["BRIDGE_UPLINK_WEB"] = "off"
    env["BRIDGE_REAP_ORPHANS"] = "0"
    proc = subprocess.Popen(
        [_python(), str(HOLD)],
        cwd=str(tmp_path),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert proc.stdout is not None
        line = proc.stdout.readline().strip()
        assert line.startswith("READY "), proc.stderr.read() if proc.stderr else line
        port = int(line.split()[1])
        assert port != 8765
        env["PYTHON"] = _python()
        geom = subprocess.run(
            [node, str(GEOM), f"http://127.0.0.1:{port}", str(out)],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        if geom.returncode == 77:
            pytest.skip((geom.stdout or geom.stderr).strip() or "playwright is not installed")
        payload = json.loads((out / "geometry.json").read_text(encoding="utf-8"))
        assert geom.returncode == 0, geom.stdout + "\n" + geom.stderr + "\n" + json.dumps(payload)[:4000]
        assert payload["pass"] is True
        for state in ("running", "armed", "disarmed"):
            row = payload["widths"]["360"][state]
            assert row["absoluteOk"] is True
            assert abs(row["delta"]["x"]) <= 2
            assert abs(row["delta"]["width"]) <= 2
            assert abs(row["delta"]["height"]) <= 2
            assert (out / f"compare-360-{state}.png").is_file()
            assert (out / f"compare-1280-{state}.png").is_file()
            wide = payload["widths"]["1280"][state]
            assert wide["heightOk"] is True
            assert wide["columnOk"] is True
            assert wide["stopsOk"] is True
    finally:
        proc.kill()
        proc.wait(timeout=10)
