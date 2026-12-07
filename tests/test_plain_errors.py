"""Plain-words mapping for bridge and YOMG errors (shared app + classic).

The sentences live in static/app/errors.js. This runs that file, so the test
and the page cannot drift. Node is executed by absolute path: the suite's
``env -i`` PATH does not include it.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
ERRORS = ROOT / "src" / "agent_bridge" / "web" / "static" / "app" / "errors.js"
APP = ROOT / "src" / "agent_bridge" / "web" / "static" / "app"
NOW = 1_700_000_000_000  # ms

# What a person may read. `forbidden` is the substring that must not appear.
CASES = [
    {
        "in": {"status": 503, "body": {"error": "machine_offline"}, "machine": "Laptop", "intent": "send"},
        "text": "Laptop isn't connected right now. It will reconnect by itself. Your message wasn't sent.",
        "detail": "machine_offline",
        "retry": True,
        "auto": False,
    },
    {
        "in": {"status": 503, "body": {"error": "machine_offline"}, "machine": "Laptop", "intent": "read"},
        "text": "Laptop isn't connected right now. It will reconnect by itself.",
        "quiet": True,
        "auto": True,
        "forbidden": ["wasn't sent", "HTTP", "machine_offline"],
    },
    {
        "in": {"status": 503, "body": {"error": "uplink_web_off"}, "machine": "Server", "intent": "read"},
        "text": "Server isn't connected right now. It will reconnect by itself.",
        "detail": "uplink_web_off",
    },
    {
        "in": {"status": 502, "body": None, "machine": "Server", "intent": "read"},
        "text": "Can't reach Server right now — retrying…",
        "settled": "Can't reach Server right now.",
        "detail": "HTTP 502",
        "auto": True,
        "forbidden": ["HTTP 502"],
    },
    {
        "in": {"status": 503, "body": {}, "machine": "Workstation", "intent": "read"},
        "text": "Can't reach Workstation right now — retrying…",
        "settled": "Can't reach Workstation right now.",
        "auto": True,
    },
    {
        "in": {"status": 0, "body": None, "machine": "Laptop", "intent": "read",
               "thrown": "TypeError: Failed to fetch"},
        "text": "Can't reach Laptop right now — retrying…",
        "detail": "network",
        "forbidden": ["TypeError", "Failed to fetch", "HTTP"],
    },
    {
        "in": {"status": 502, "body": {"error": "upstream"}, "machine": "Laptop", "intent": "send"},
        "text": "Can't reach Laptop right now. Your message wasn't sent.",
        "auto": False,
        "retry": True,
        "forbidden": ["upstream", "HTTP"],
    },
    {
        # Status is not 502. The single-word code must still take this path.
        "in": {"status": 200, "body": {"error": "upstream"}, "machine": "Laptop", "intent": "send"},
        "text": "Can't reach Laptop right now. Your message wasn't sent.",
        "detail": "upstream",
        "code": "upstream",
        "auto": False,
        "retry": True,
        "forbidden": ["upstream", "HTTP"],
    },
    {
        "in": {"status": 504, "body": None, "machine": "Laptop", "intent": "action"},
        "text": "Can't reach Laptop right now. It was not confirmed.",
        "auto": False,
    },
    {
        "in": {"status": 429, "body": {"error": "rate_limit_exceeded"}, "machine": "Laptop", "intent": "read"},
        "text": "Too many tries — wait a minute.",
        "auto": False,
        "retry": False,
        "forbidden": ["rate_limit_exceeded", "HTTP", "429"],
    },
    {
        "in": {"status": 429, "body": {"error": "rate_limited"}, "intent": "send"},
        "text": "Too many tries — wait a minute.",
        "forbidden": ["rate_limited"],
    },
    {
        "in": {"status": 403, "body": {"error": "owner_only"}, "intent": "read"},
        "text": "Only the owner can use this.",
        "forbidden": ["owner_only"],
    },
    {
        "in": {"status": 401, "body": {"error": "unauthorized"}, "intent": "read"},
        "text": "Signed out. Reload to sign in again.",
        "forbidden": ["unauthorized"],
    },
    {
        # Status does not say 401. The code itself must select the sentence.
        "in": {"status": 200, "body": {"error": "unauthorized"}, "intent": "read"},
        "text": "Signed out. Reload to sign in again.",
        "detail": "unauthorized",
        "code": "unauthorized",
        "forbidden": ["unauthorized"],
    },
    {
        "in": {"status": 403, "body": {"error": "forbidden"}, "intent": "read"},
        "text": "This request was refused.",
        "forbidden": ["forbidden"],
    },
    {
        "in": {"status": 200, "body": {"error": "forbidden"}, "intent": "read"},
        "text": "This request was refused.",
        "detail": "forbidden",
        "code": "forbidden",
        "forbidden": ["forbidden"],
    },
    {
        "in": {"status": 404, "body": {"error": "not_found"}, "intent": "read"},
        "text": "That isn't available.",
        "forbidden": ["not_found"],
    },
    {
        "in": {"status": 404, "body": {"error": "unknown_machine"}, "intent": "read"},
        "text": "That machine is not on YOMG.",
        "forbidden": ["unknown_machine"],
    },
    {
        "in": {"status": 400, "body": {"error": "bad_request"}, "intent": "send"},
        "text": "That request wasn't understood.",
        "forbidden": ["bad_request"],
    },
    {
        "in": {"status": 400, "body": {"error": "text is required"}, "intent": "send"},
        "text": "text is required",
        "forbidden": ["HTTP"],
    },
    {
        "in": {"status": 503, "body": {"error": "Bridge is temporarily unavailable. The host is still online.",
                                       "retry": True},
               "intent": "read"},
        "text": "Bridge is temporarily unavailable. The host is still online.",
        "forbidden": ["HTTP", "retrying"],
    },
    {
        "in": {"status": 400, "body": {"error": "some_new_code"}, "intent": "read"},
        "text": "That didn't go through.",
        "detail": "some_new_code",
        "forbidden": ["some_new_code"],
    },
    {
        "in": {"status": 500, "body": {"error": "boom"}, "intent": "write"},
        "text": "Something went wrong. Nothing was changed.",
        "detail": "HTTP 500",
        "code": "",
        "forbidden": ["boom", "HTTP"],
    },
    {
        "in": {"status": 502, "body": {"error": '{"error":"machine_offline"}'}, "intent": "read"},
        "settled": "Can't reach this machine right now.",
        "forbidden": ["machine_offline", "{"],
    },
    {
        "in": {"status": 413, "body": {"error": "body_too_large"}, "intent": "send"},
        "text": "That is too large to send. Your message wasn't sent.",
        "forbidden": ["body_too_large"],
    },
    {
        "in": {"status": 503, "body": {"error": "too_many_streams"}, "intent": "read"},
        "text": "Too many pages are open. Close one and try again.",
        "forbidden": ["too_many_streams"],
    },
]


def _node() -> str:
    pf = os.environ.get("ProgramFiles", r"C:\Program Files")
    pfx86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
    local_app = os.environ.get("LOCALAPPDATA", "")
    candidates = [
        os.environ.get("NODE", ""),
        shutil.which("node") or "",
        shutil.which("nodejs") or "",
        str(Path(pf) / "nodejs" / "node.exe"),
        str(Path(pfx86) / "nodejs" / "node.exe"),
        str(Path(local_app) / "Programs" / "nodejs" / "node.exe") if local_app else "",
        "/usr/bin/node",
        "/usr/bin/nodejs",
        str(Path.home() / ".local/bin/node"),
    ]
    for candidate in candidates:
        if candidate and Path(candidate).is_file() and os.access(candidate, os.X_OK):
            return candidate
    pytest.skip("node is not installed (checked NODE, PATH, Program Files, /usr/bin)")


def _run_js(expr: str) -> object:
    script = (
        "const fs=require('fs'); const vm=require('vm');"
        "const sandbox={console};"
        "vm.createContext(sandbox); sandbox.globalThis=sandbox;"
        f"vm.runInContext(fs.readFileSync({json.dumps(str(ERRORS))},'utf8'), sandbox);"
        f"const out=vm.runInContext({json.dumps(expr)}, sandbox);"
        "process.stdout.write(JSON.stringify(out));"
    )
    env = {"PATH": "/usr/bin:/bin", "HOME": str(Path.home())}
    if os.name == "nt":
        env["SystemRoot"] = os.environ.get("SystemRoot", r"C:\Windows")
    proc = subprocess.run(
        [_node(), "-e", script],
        check=False, capture_output=True, text=True, encoding="utf-8", timeout=30,
        env=env,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def test_plain_error_table():
    """Every owner-facing code becomes a sentence. The sentence never contains
    the code, an HTTP label, or JSON."""
    payload = json.dumps([c["in"] for c in CASES])
    got = _run_js(
        "(function(){ const cases = " + payload
        + "; return cases.map(c => globalThis.yomExplain(c)); })()"
    )
    assert len(got) == len(CASES)
    for case, info in zip(CASES, got):
        visible = info["text"] + "\n" + info["settled"]
        if "text" in case:
            assert info["text"] == case["text"], case["in"]
        if "settled" in case:
            assert info["settled"] == case["settled"], case["in"]
        if "detail" in case:
            assert info["detail"] == case["detail"], case["in"]
        if "retry" in case:
            assert info["retry"] is case["retry"], case["in"]
        if "auto" in case:
            assert info["auto"] is case["auto"], case["in"]
        if "quiet" in case:
            assert info["quiet"] is case["quiet"], case["in"]
        if "code" in case:
            assert info["code"] == case["code"], case["in"]
        for banned in case.get("forbidden", []):
            assert banned not in visible, (case["in"], banned, visible)
        # The visible sentence is never the raw code and never an HTTP label.
        assert "HTTP " not in visible
        raw = (case["in"].get("body") or {}).get("error") if isinstance(case["in"].get("body"), dict) else ""
        if raw and "_" in raw and " " not in raw:
            assert raw not in visible


def test_known_single_word_codes_are_raw_and_other_words_are_not():
    """unauthorized, forbidden, and upstream have no underscore. They are still
    codes. An unknown word is not, so it cannot take a dead code branch."""
    got = _run_js(
        "(function(){ return {"
        " unauthorized: globalThis.yomIsRawCode('unauthorized'),"
        " forbidden: globalThis.yomIsRawCode(' forbidden '),"
        " upstream: globalThis.yomIsRawCode('upstream'),"
        " underscored: globalThis.yomIsRawCode('machine_offline'),"
        " boom: globalThis.yomIsRawCode('boom'),"
        " sentence: globalThis.yomIsRawCode('Signed out')"
        "}; })()"
    )
    assert got == {
        "unauthorized": True,
        "forbidden": True,
        "upstream": True,
        "underscored": True,
        "boom": False,
        "sentence": False,
    }


def test_offline_machine_is_a_label_not_an_error():
    got = _run_js(
        "(function(){"
        f"const now={NOW};"
        "return {"
        "  on: globalThis.yomMachineOption({id:'server', name:'Server', connected:true, last_seen: now/1000}, now),"
        "  off: globalThis.yomMachineOption({id:'laptop', name:'Laptop', connected:false, last_seen: now/1000 - 3600}, now),"
        "  unknown: globalThis.yomMachineOption({id:'laptop', name:'Laptop', connected:false, last_seen: 0}, now),"
        "  msg: globalThis.yomOfflineMessage('Laptop', now/1000 - 3600, now)"
        "};})()"
    )
    assert got["on"] == "Server"
    assert got["off"] == "Laptop — offline, last seen 1 h ago"
    assert "error" not in got["off"].lower()
    assert "machine_offline" not in got["off"]
    assert got["unknown"] == "Laptop — offline"
    assert got["msg"] == "Laptop isn't connected right now. It will reconnect by itself. Last seen 1 h ago."


def test_read_retries_back_off_and_sends_do_not():
    got = _run_js(
        "(function(){"
        "const read = globalThis.yomExplain({status:502, machine:'Server', intent:'read'});"
        "const send = globalThis.yomExplain({status:502, machine:'Server', intent:'send'});"
        "const rate = globalThis.yomExplain({status:429, body:{error:'rate_limit_exceeded'}, intent:'read'});"
        "return {"
        "  delays: [1,2,3].map(globalThis.yomRetryDelay),"
        "  read: [0,1,2,3].map(n => globalThis.yomShouldRetry(read, n)),"
        "  send: globalThis.yomShouldRetry(send, 0),"
        "  rate: globalThis.yomShouldRetry(rate, 0)"
        "};})()"
    )
    assert got["delays"] == [400, 900, 1600]
    assert got["delays"] == sorted(got["delays"])
    assert got["read"] == [True, True, True, False]
    assert got["send"] is False
    assert got["rate"] is False


def test_app_does_not_paint_raw_errors():
    api = (APP / "api.js").read_text(encoding="utf-8")
    main = (APP / "main.js").read_text(encoding="utf-8")
    html = (APP / "index.html").read_text(encoding="utf-8")
    assert "HTTP ${" not in api
    assert "yomExplain" in api
    assert "yomMachineOption" in main
    assert "yomOfflineMessage" in main
    assert "(offline)" not in main
    # errors.js is a classic script so it runs before the deferred module.
    assert html.find('src="/static/app/errors.js"') < html.find('type="module" src="/static/app/main.js"')
    assert 'href="/static/app/notices.css"' in html
    classic = (ROOT / "src" / "agent_bridge" / "web" / "templates")
    for name in ("files.html", "index.html", "chat.html"):
        text = (classic / name).read_text(encoding="utf-8")
        assert "yomPlain(" in text, name
    base = (classic / "base.html").read_text(encoding="utf-8")
    assert "/static/app/errors.js" in base
    # The old status toast is gone; the row stays.
    chat = (classic / "chat.html").read_text(encoding="utf-8")
    assert "Delete failed (" not in chat
    assert "It is still here." in chat
    assert "Snippets request failed (" not in chat
