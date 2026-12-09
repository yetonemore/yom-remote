"""Agent-Bridge CLI — serve web, run telegram bot, inspect config.

Usage:
    agent-bridge serve [--host H] [--port P] [--reload]
    agent-bridge telegram
    agent-bridge both
    agent-bridge agents
    agent-bridge doctor
    agent-bridge pair [--revoke]
    agent-bridge version
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import shutil
import sys
from pathlib import Path

from agent_bridge import __version__
from agent_bridge.config import BridgeConfig, load_config
from agent_bridge.execution_host import (
    ExecutionHostError,
    LossyShimError,
    resolve_native_executable,
)
from agent_bridge.runner import AgentRunner

log = logging.getLogger("agent_bridge.cli")

# Unattended phone/headless: these modes AUTO-DENY (or prompt) — they are
# not "auto approve". Codex `dontAsk` is the opposite (sandbox bypass).
_PHONE_DENY_CLASS: dict[str, frozenset[str]] = {
    "qoder": frozenset({"dont_ask", "default", "auto"}),
    "claude": frozenset({"dontask", "default"}),
    "grok": frozenset({"dontask"}),
}


def phone_deny_class_warning(kind: str, mode: str, agent_id: str) -> str | None:
    """Return a doctor warning if this live profile will freeze unattended builds."""
    k = (kind or "").strip().lower()
    m = (mode or "").strip().lower()
    if not m:
        return None
    bad = _PHONE_DENY_CLASS.get(k)
    if not bad or m not in bad:
        return None
    return (
        f"agent {agent_id}: permission_mode {mode!r} may deny tools or require "
        f"approval on kind {k}. This is intentional for safe defaults. "
        "Review SECURITY.md before explicitly enabling unattended execution."
    )



def _looks_like_abs_fs_path(value: str) -> bool:
    """True for absolute filesystem paths; skip flags and bare command names."""
    if not value or value.startswith("-"):
        return False
    return Path(value).is_absolute()


def _argv_target_exists(exe: str) -> bool:
    """Resolve command[0]: absolute/path-like must exist; else PATH lookup."""
    if not exe:
        return False
    path = Path(exe)
    if path.is_absolute() or "/" in exe or "\\" in exe:
        return path.exists()
    return shutil.which(exe) is not None


def is_restart_like_action(action) -> bool:
    return "restart" in (action.id or "").lower() or "restart" in (
        action.label or ""
    ).lower()


def action_command_issues(action) -> list[str]:
    """Doctor issues when a predefined action cannot actually be executed.

    command[0] must resolve. Restart-like actions also cannot point at
    missing absolute script/executable paths later in argv (the Server
    2026-08-21 missing request-restart.sh class).
    """
    issues: list[str] = []
    cmd = list(action.command or [])
    aid = action.id or "?"
    if not cmd:
        issues.append(f"action {aid}: empty command")
        return issues
    if not _argv_target_exists(cmd[0]):
        issues.append(f"action {aid}: command not found: {cmd[0]}")
    if is_restart_like_action(action):
        for part in cmd[1:]:
            if _looks_like_abs_fs_path(part) and not Path(part).exists():
                issues.append(f"action {aid}: restart path missing: {part}")
    return issues


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="agent-bridge", description="Yet One More Remote (agent-bridge)")
    p.add_argument("--config", help="Path to config.yaml", default=None)
    p.add_argument("--env", help="Path to .env", default=None)
    sub = p.add_subparsers(dest="command")

    serve = sub.add_parser("serve", help="Run the phone-first web chat UI")
    serve.add_argument("--host", default=None)
    serve.add_argument("--port", type=int, default=None)
    serve.add_argument("--reload", action="store_true")

    sub.add_parser("telegram", help="Run the Telegram chat bot (long polling)")
    both = sub.add_parser("both", help="Run web UI and Telegram bot together")
    # _run_both reads args.host/args.port — without these the command crashed
    # instantly with AttributeError (only `serve` defined them).
    both.add_argument("--host", default=None)
    both.add_argument("--port", type=int, default=None)
    sub.add_parser("agents", help="List configured agents")
    sub.add_parser("doctor", help="Check environment and config")
    pair = sub.add_parser(
        "pair", help="Show a one-time pairing code for the Android app"
    )
    pair.add_argument(
        "--revoke",
        action="store_true",
        help="Revoke all paired Android device tokens",
    )
    sub.add_parser("version", help="Print version")
    return p


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    command = args.command or "serve"

    if command == "version":
        print(f"agent-bridge {__version__}")
        return 0

    # Persist explicit paths so any child/reload process loads the same config.
    if args.config:
        os.environ["BRIDGE_CONFIG_FILE"] = args.config
    if args.env:
        os.environ["BRIDGE_ENV_FILE"] = args.env

    config = load_config(args.config, args.env)

    if command == "serve":
        return _serve(config, args)
    if command == "telegram":
        return _telegram(config)
    if command == "both":
        return _both(config, args)
    if command == "agents":
        return _agents(config)
    if command == "doctor":
        return _doctor(config)
    if command == "pair":
        return _pair(config, args)

    _build_parser().print_help()
    return 1


def _pair(config: BridgeConfig, args) -> int:
    from agent_bridge.pairing import PIN_TTL_S, PairingStore

    store = PairingStore(config.data_dir)
    if args.revoke:
        count = store.revoke_all_devices()
        print(f"Revoked {count} paired device token(s).")
        return 0
    pin = store.create_pin()
    minutes = max(1, PIN_TTL_S // 60)
    print(f"Yet One More Remote pairing code for {config.display_name}")
    print()
    print(f"  {pin}")
    print()
    print(f"Valid for {minutes} minutes. One-time use.")
    print("Enter this code in the Yet One More Remote Android app for this machine.")
    return 0


def _serve(config: BridgeConfig, args) -> int:
    import uvicorn

    from agent_bridge.log_setup import install_serve_logging
    from agent_bridge.web.app import create_app

    log_config = install_serve_logging()
    host = args.host or config.host
    port = args.port or config.port
    LOOPBACK = {"127.0.0.1", "localhost", "::1"}
    if config.auth_token == "change-me":
        if host not in LOOPBACK:
            print(
                "REFUSING TO START: BRIDGE_AUTH_TOKEN is still 'change-me' while "
                f"binding {host} (non-loopback). Set a real token first.",
                file=sys.stderr,
            )
            return 2
        print("WARNING: BRIDGE_AUTH_TOKEN is still 'change-me' — set a real token.",
              file=sys.stderr)
    log.info(
        "Agent-Bridge web on http://%s:%s (mode: %s)",
        host, port, config.provider_mode,
    )
    if args.reload:
        # --reload needs an import string; BRIDGE_CONFIG_FILE/BRIDGE_ENV_FILE
        # (set in main) make the reloaded factory load the same config.
        uvicorn.run(
            "agent_bridge.web.app:create_app",
            factory=True,
            host=host,
            port=port,
            reload=True,
            log_config=log_config,
        )
    else:
        # Pass the CLI-loaded config object directly — no disk re-load (C1).
        uvicorn.run(create_app(config), host=host, port=port, log_config=log_config)
    return 0


def _telegram(config: BridgeConfig) -> int:
    return asyncio.run(_run_telegram(config))


async def _run_telegram(config: BridgeConfig) -> int:
    from agent_bridge.log_setup import install_serve_logging
    from agent_bridge.runner import AgentRunner
    from agent_bridge.service import ChatService
    from agent_bridge.store import ConversationStore
    from agent_bridge.telegram_bot import TelegramBot

    install_serve_logging()
    store = ConversationStore(config.db_path)
    await store.init()
    service = ChatService(config, store, AgentRunner(config))
    bot = TelegramBot(config, service)
    try:
        await service.start()
        await bot.run()
    except RuntimeError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        pass
    finally:
        await service.aclose()
        await store.close()
    return 0


def _both(config: BridgeConfig, args) -> int:
    return asyncio.run(_run_both(config, args))


async def _run_both(config: BridgeConfig, args) -> int:
    import uvicorn

    from agent_bridge.log_setup import install_serve_logging
    from agent_bridge.runner import AgentRunner
    from agent_bridge.service import ChatService
    from agent_bridge.store import ConversationStore
    from agent_bridge.telegram_bot import TelegramBot
    from agent_bridge.web.app import create_app

    log_config = install_serve_logging()
    host = args.host or config.host
    port = args.port or config.port

    # ONE store/service/lock map shared by web and Telegram (C2).
    store = ConversationStore(config.db_path)
    await store.init()
    service = ChatService(config, store, AgentRunner(config))
    # Before the bot task can admit. Lifespan calls start() again; the
    # lock and the sweep are both idempotent in this process.
    from agent_bridge.instance_lock import BridgeAlreadyRunning

    try:
        await service.start()
    except BridgeAlreadyRunning as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        await service.aclose()
        await store.close()
        return 2

    app = create_app(config, service=service)
    server = uvicorn.Server(
        uvicorn.Config(app, host=host, port=port, log_level="info", log_config=log_config)
    )

    tasks = [asyncio.create_task(server.serve())]

    bot = None
    if config.tg_bot_token and config.tg_allowed_chat_ids:
        bot = TelegramBot(config, service)
        tasks.append(asyncio.create_task(bot.run()))
        log.info("Agent-Bridge web + telegram (mode: %s)", config.provider_mode)
    else:
        log.info(
            "Telegram not configured; running web only. "
            "Set BRIDGE_TG_BOT_TOKEN + BRIDGE_TG_ALLOWED_CHAT_IDS to enable."
        )

    try:
        await asyncio.gather(*tasks)
    except KeyboardInterrupt:
        pass
    finally:
        # Orderly shutdown (AB-8): stop the server and bot loops and wait for
        # them BEFORE closing the service/store they are still using — a
        # mid-poll bot writing its offset into a closed store would raise.
        server.should_exit = True
        if bot is not None:
            bot.stop()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await service.aclose()
        await store.close()
    return 0


def _agents(config: BridgeConfig) -> int:
    runner = AgentRunner(config)
    print(f"Provider mode: {config.provider_mode}")
    for a in config.agents:
        status = "on" if a.enabled else "off"
        avail = "available" if runner.available(a) else "CLI not found"
        warm = " warm" if a.warm else ""
        print(f"  {a.id:<10} {a.label:<16} kind={a.kind:<8} [{status}]{warm} {avail}")
    return 0


def _doctor(config: BridgeConfig) -> int:
    ok = True
    print(f"agent-bridge {__version__}")
    print(f"provider_mode : {config.provider_mode}")
    print(f"data_dir      : {config.data_dir}")
    print(f"db_path       : {config.db_path}")
    print(f"web bind      : {config.host}:{config.port}")

    # BL-060: trailing-user tails = phone-hang risk after a crash/restart.
    try:
        import asyncio

        from agent_bridge.store import ConversationStore

        async def _count_orphans() -> int:
            store = ConversationStore(config.db_path)
            await store.init()
            try:
                return len(await store.unanswered_conversations())
            finally:
                await store.close()

        n_orphans = asyncio.run(_count_orphans())
        print(f"unanswered tails: {n_orphans}")
        if n_orphans:
            print(
                "  ! conversations end on a user message (no agent bubble) — "
                "restart serve to recover, or Retry from the phone"
            )
    except Exception as exc:  # noqa: BLE001 — doctor must stay best-effort
        print(f"unanswered tails: (could not read db: {exc})")

    # Phone-host reachability (BL-005): a loopback bind is invisible to the
    # phone — the whole point of the bridge.
    if config.host in ("127.0.0.1", "localhost", "::1"):
        print("  ! web bind is loopback-only — the phone cannot reach it. "
              "Bind the Tailscale IP (or 0.0.0.0 + firewall), see deploy/README.md")

    if config.auth_token == "change-me":
        print("  ! web auth token is default 'change-me' (set BRIDGE_AUTH_TOKEN)")
        ok = False

    tg = bool(config.tg_bot_token)
    allow = bool(config.tg_allowed_chat_ids)
    print(f"telegram token: {'set' if tg else 'missing'}")
    print(f"telegram allow: {config.tg_allowed_chat_ids or 'empty'}")
    if tg and not allow:
        print("  ! bot token set but allowlist empty — bot will refuse to start")
        ok = False

    if config.provider_mode == "live":
        from agent_bridge.session_index import default_adapters

        runner = AgentRunner(config)
        for a in config.enabled_agents():
            exe = runner.executable_for(a)
            try:
                found = resolve_native_executable(exe) if exe else None
            except LossyShimError as exc:
                print(f"agent {a.id:<10}: LOSSY SHIM — {exc}")
                found = None
            except ExecutionHostError:
                found = None
            print(f"agent {a.id:<10}: {'ok ' + str(found) if found else 'CLI NOT FOUND'}")
            if a.kind != "generic" and not found:
                ok = False
            # Generic agents run whatever command config.yaml names (AB-10) —
            # worth a loud reminder that the file is part of the trust boundary.
            if a.kind == "generic":
                print(f"  ! agent {a.id}: kind 'generic' runs an arbitrary "
                      "command from config.yaml — make sure only trusted "
                      "operators can edit that file")
            # Live turns run inside cwd — empty means "wherever the bridge was
            # launched", which is wrong for a multi-project machine (S3/C5).
            if not a.cwd:
                print(f"  ! agent {a.id}: cwd is empty — live turns would inherit "
                      "the bridge launch directory. Set cwd in config.yaml.")
                ok = False
            elif not Path(a.cwd).is_dir():
                print(f"  ! agent {a.id}: cwd does not exist: {a.cwd}")
                ok = False
            deny = phone_deny_class_warning(a.kind, a.permission_mode, a.id)
            if deny:
                print(f"  ! {deny}")
                ok = False
            if a.warm:
                from agent_bridge.warm import WarmSessionManager
                if not WarmSessionManager.supports(a):
                    print(f"  ! agent {a.id}: warm=true but kind {a.kind!r} has "
                          "no warm backend (stream-json or ACP) — turns will "
                          "run headless")
                elif a.kind == "grok":
                    print(f"  agent {a.id}: warm=ACP (grok agent stdio)")
                elif a.kind == "goose":
                    print(f"  agent {a.id}: warm=ACP (goose acp)")
            # Machine-session attach (BL-027) needs the CLI's own store dir.
            adapter = default_adapters().get(a.kind)
            if adapter is not None:
                root = getattr(adapter, "root", None)
                if root is not None and not root.is_dir():
                    print(f"  agent {a.id}: session store not found at {root} "
                          "— machine-session attach will list nothing")
    else:
        print("(mock mode — real CLIs not required)")

    # Host-config parity (not on the GitHub bus): Maintenance / Restart only
    # appear when config.yaml defines actions. Empty actions = silent UI gap.
    n_actions = len(config.actions or [])
    print(f"predefined actions: {n_actions}")
    if n_actions == 0:
        print(
            "  ! no actions in config.yaml — Settings shows Maintenance as "
            "unconfigured (no restart control). Copy the bridge-restart "
            "example from config.example.yaml if this host should expose one "
            "(host-local; git does not carry this file)."
        )
    else:
        restart_ids = [
            a.id for a in config.actions
            if "restart" in (a.id or "").lower()
            or "restart" in (a.label or "").lower()
        ]
        if not restart_ids:
            print(
                "  ! actions exist but none look like restart — phone "
                "Maintenance may lack Restart Bridge (see config.example.yaml)"
            )
        else:
            print(f"  restart-like: {', '.join(restart_ids)}")
        for action in config.actions:
            for issue in action_command_issues(action):
                print(f"  ! {issue}")
                ok = False

    print("OK" if ok else "ISSUES FOUND")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
