"""Local mock bridge that holds a turn open so the working bubble can be shot.

Clean env, skip_auth, no gateway. Binds 127.0.0.1 on a free port that is
never 8765. Does not read the live config.yaml. Patch is in this process
only — it does not touch the running bridge.
"""

from __future__ import annotations

import asyncio
import os
import socket
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
sys.path.insert(0, str(SRC))

_DROP_PREFIXES = (
    "BRIDGE_",
    "YOMG",
    "GATEWAY",
    "TELEGRAM",
    "HERMES_",
    "TG_",
)
for _key in list(os.environ):
    if _key.startswith(_DROP_PREFIXES) or _key in {"HERMES_HQ_TOKEN"}:
        os.environ.pop(_key, None)
os.environ["BRIDGE_PROVIDER_MODE"] = "mock"
os.environ["BRIDGE_UPLINK_WEB"] = "off"

from agent_bridge.config import BridgeConfig  # noqa: E402
from agent_bridge.models import AgentProfile, TurnResult  # noqa: E402
from agent_bridge.runner import AgentRunner  # noqa: E402
from agent_bridge.web.app import create_app  # noqa: E402

import uvicorn  # noqa: E402


async def _held_run_turn(self, profile, prompt, agent_session_id="", **kwargs):
    """Stay in the turn until the process stops. Screenshots need the bubble."""
    del profile, prompt, kwargs
    try:
        await asyncio.sleep(600)
    except asyncio.CancelledError:
        raise
    return TurnResult(
        ok=True,
        reply="[mock] held",
        agent_session_id=agent_session_id or "mock-hold",
    )


def _pick_port() -> int:
    for port in range(8810, 8899):
        if port == 8765:
            continue
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            try:
                sock.bind(("127.0.0.1", port))
            except OSError:
                continue
            return port
    raise SystemExit("no free loopback port")


def main() -> None:
    here = Path(agent_bridge_file())
    if SRC not in here.parents:
        raise SystemExit(f"refusing to serve {here} — expected {SRC}")
    port = _pick_port()
    if port == 8765:
        raise SystemExit("refusing port 8765")
    data = Path(os.environ.get("APP_BUBBLE_DATA") or tempfile.mkdtemp(prefix="app-bubble-hold-"))
    data.mkdir(parents=True, exist_ok=True)
    os.chdir(data)
    AgentRunner.run_turn = _held_run_turn  # type: ignore[method-assign]
    cfg = BridgeConfig(
        provider_mode="mock",
        auth_token="hold-local",
        host="127.0.0.1",
        port=port,
        machine_name="smoke-local",
        data_dir=str(data),
        gateway_url="",
        machine_key="",
        uplink_web="off",
        hermes_hq_token="",
        tg_bot_token="",
        agents=[
            AgentProfile(
                id="grok",
                label="Grok 4.7",
                kind="mock",
                permission_mode="dontAsk",
            )
        ],
    )
    app = create_app(cfg, skip_auth=True)
    print(f"READY {port}", flush=True)
    uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning", access_log=False)


def agent_bridge_file() -> str:
    import agent_bridge

    return str(Path(agent_bridge.__file__).resolve())


if __name__ == "__main__":
    main()
