"""Shared config + helpers for the YomR GUI-recovery browser harnesses (QDR).

These harnesses drive the REAL web UI headless (system Edge via Playwright)
against an ISOLATED mock bridge (``provider_mode: mock``). They are manual
evidence/repro tools, NOT pytest tests: no ``test_*`` naming, so pytest never
collects them, and they require a running isolated mock server (README.md).

Configuration is environment-driven — nothing secret or machine-specific is
hardcoded:

- ``YOMR_MOCK_BASE_URL``  isolated mock base URL (default http://127.0.0.1:8791)
- ``YOMR_MOCK_TOKEN``     web token of that mock config (REQUIRED, no default)
- ``YOMR_SHOT_DIR``       screenshot output dir (default: fresh temp dir)

The LIVE bridge port 8765 is refused outright: these harnesses must only ever
point at a sandbox mock with its own config and empty data dir.
"""
from __future__ import annotations

import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlparse

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

LIVE_PORT = 8765  # production listener — harnesses must refuse it
PREVIEW_PORT = 8770
FORBIDDEN_PORTS = {LIVE_PORT, PREVIEW_PORT}
DEFAULT_MOCK_URL = "http://127.0.0.1:8791"
DEFAULT_MOCK_TOKEN = "compare-repair-token"


def mock_base_url() -> str:
    url = os.environ.get("YOMR_MOCK_BASE_URL", DEFAULT_MOCK_URL)
    port = urlparse(url).port
    if port in FORBIDDEN_PORTS:
        raise SystemExit(
            f"refusing {url}: port {port} is a live/preview listener. Point "
            "YOMR_MOCK_BASE_URL at an isolated mock (e.g. :8791) with its own "
            "config and empty data dir.")
    return url.rstrip("/")


def mock_token() -> str:
    tok = os.environ.get("YOMR_MOCK_TOKEN", "").strip()
    if not tok:
        raise SystemExit(
            "YOMR_MOCK_TOKEN is required (the BRIDGE_AUTH_TOKEN / web token of "
            "the isolated mock; see README.md). No token is hardcoded here.")
    return tok


def repo_root() -> Path:
    """Repo root, derived from this file (tests/browser_recovery/br_common.py)."""
    return Path(__file__).resolve().parents[2]


def kit_css(static: Path) -> str:
    """CSS to embed in a proof page, in the order the real page loads it.

    ``style.css`` carries no colour of its own any more: the YOM design system
    kit paints the schemes and the semantic tokens (DESIGN-YOM-DESIGN-SYSTEM
    step 5). Embedding it alone would render a proof page unstyled and measure
    the wrong thing.
    """
    parts = (static / "app" / "schemes.css", static / "app" / "yom-ds.css",
             static / "style.css")
    return "\n".join(p.read_text(encoding="utf-8") for p in parts)


def shot_dir(tag: str) -> Path:
    env = os.environ.get("YOMR_SHOT_DIR", "").strip()
    if env:
        out = Path(env)
    else:
        out = Path(tempfile.mkdtemp(prefix=f"yomr-br-{tag}-"))
    out.mkdir(parents=True, exist_ok=True)
    return out


def log(prefix: str, msg: str) -> None:
    print(f"[{prefix}] {msg}", flush=True)


def make_checker(prefix: str, failures: list[str]):
    def check(cond: bool, label: str) -> None:
        log(prefix, ("PASS " if cond else "FAIL ") + label)
        if not cond:
            failures.append(label)
    return check


def shot(page, out: Path, name: str, prefix: str) -> None:
    page.screenshot(path=str(out / f"{name}.png"), full_page=False)
    log(prefix, f"saved {name}.png")


def in_viewport(page, sel: str) -> bool:
    el = page.query_selector(sel)
    if not el:
        return False
    box = el.bounding_box()
    if not box:
        return False
    vp = page.viewport_size
    return (0 <= box["y"] and box["y"] + box["height"] <= vp["height"]
            and 0 <= box["x"] and box["x"] + box["width"] <= vp["width"])


def pick_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        port = int(sock.getsockname()[1])
    if port in FORBIDDEN_PORTS:
        raise SystemExit(f"refusing to bind forbidden port {port}")
    return port


def wait_health(url: str, timeout: float = 20.0) -> None:
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url + "/health", timeout=1) as resp:
                if resp.status == 200:
                    return
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last = exc
        time.sleep(0.15)
    raise SystemExit(f"isolated mock never became healthy: {last}")


def start_isolated_server(port: int, data_dir: Path, token: str) -> subprocess.Popen:
    """Isolated mock on loopback. HOLD: prompts spawn a cancellable local
    sleep child so Stop can complete through ChatService; FAIL: still fails.
    Never binds 8765/8770.
    """
    if port in FORBIDDEN_PORTS:
        raise SystemExit(f"refusing forbidden port {port}")
    src = repo_root() / "src"
    py = os.environ.get("YOMR_SERVER_PYTHON", sys.executable)
    runner = data_dir / "_serve.py"
    runner.write_text(
        "\n".join(
            [
                "import asyncio",
                "import os",
                "import sys",
                f"sys.path.insert(0, {str(src)!r})",
                "from agent_bridge.config import BridgeConfig",
                "from agent_bridge.models import AgentProfile, TurnResult",
                "from agent_bridge.web.app import create_app",
                "import uvicorn",
                f"cfg = BridgeConfig(",
                f"    provider_mode='mock', auth_token={token!r},",
                f"    host='127.0.0.1', port={port},",
                f"    data_dir={str(data_dir)!r}, machine_name='Laptop-compare',",
                "    rate_limit_max_turns=0,",
                f"    workspace_roots=[{str(data_dir)!r}],",
                "    agents=[",
                "        AgentProfile(id='grok', label='Grok Build', kind='mock',",
                f"                     permission_mode='dontAsk', cwd={str(data_dir)!r}),",
                "        AgentProfile(id='claude', label='Claude Code', kind='mock',",
                f"                     permission_mode='dontAsk', cwd={str(data_dir)!r}),",
                "    ],",
                ")",
                "app = create_app(cfg)",
                "orig = app.state.runner.run_turn",
                "async def maybe_hold(profile, prompt, agent_session_id='', on_proc=None, **kwargs):",
                "    if isinstance(prompt, str) and prompt.startswith('FAIL:'):",
                "        return TurnResult(ok=False, reply='', error='mock failed')",
                "    if isinstance(prompt, str) and prompt.startswith('HOLD:'):",
                "        extra = {}",
                "        if sys.platform == 'win32':",
                "            extra['creationflags'] = 0x08000000",
                "        proc = await asyncio.create_subprocess_exec(",
                "            sys.executable, '-c', 'import time; time.sleep(30)',",
                "            stdout=asyncio.subprocess.DEVNULL,",
                "            stderr=asyncio.subprocess.DEVNULL,",
                "            **extra,",
                "        )",
                "        if on_proc:",
                "            on_proc(proc)",
                "        await proc.wait()",
                "        if proc.returncode != 0:",
                "            return TurnResult(ok=False, reply='', error='Turn cancelled.')",
                "        return await orig(profile, prompt, agent_session_id, on_proc=on_proc, **kwargs)",
                "    return await orig(profile, prompt, agent_session_id, on_proc=on_proc, **kwargs)",
                "app.state.runner.run_turn = maybe_hold",
                f"uvicorn.run(app, host='127.0.0.1', port={port}, log_level='warning')",
                "",
            ]
        ),
        encoding="utf-8",
    )
    env = os.environ.copy()
    env["PYTHONPATH"] = str(src) + os.pathsep + env.get("PYTHONPATH", "")
    env["AGENT_BRIDGE_CHILD"] = "1"
    return subprocess.Popen(
        [py, str(runner)],
        cwd=str(repo_root()),
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def stop_isolated_server(proc: subprocess.Popen) -> None:
    if proc is None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()


def launch_browser(pw):
    try:
        return pw.chromium.launch(headless=True, channel="msedge")
    except Exception:
        return pw.chromium.launch(headless=True)


def neutralize_sw(ctx) -> None:
    ctx.add_init_script(
        "if (navigator.serviceWorker) {"
        "  navigator.serviceWorker.register = function () {"
        "    return Promise.resolve({installing: null, waiting: null,"
        "      active: null, unregister: function () {"
        "        return Promise.resolve(true); }});};}"
    )
