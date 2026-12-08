# Yom Remote

> **Developer Preview** — early self-hosted software for developers. APIs and configuration may evolve. Read [SECURITY.md](SECURITY.md) before exposing the bridge beyond localhost. This is not a multi-tenant service or an agent sandbox.

[![License: Apache-2.0](https://img.shields.io/badge/License-Apache--2.0-blue.svg)](LICENSE)

Yom Remote started as a phone client for Grok Build and grew into a universal remote chat interface for local coding agents, CLIs and IDE surfaces. It connects over **Agent Client Protocol (ACP)**, **stream-json**, the **Codex app-server SDK**, or a shell-free CLI command — it is a remote chat interface, not an SSH terminal. Projects, sessions, and execution stay on your computer.

<p align="center">
  <img src="docs/images/yom-remote-mobile-chat.png" alt="Yom Remote phone chat with Grok Build" width="270">&nbsp;&nbsp;
  <img src="docs/images/yom-remote-mobile-activity.png" alt="Yom Remote phone Activity timeline" width="270">
</p>

<p align="center">
  <img src="docs/images/yom-remote-desktop.png" alt="Yom Remote desktop view with Grok Build" width="760">
</p>

*Live capture on 2026-12-08 — Yom Remote v0.11.0 with Grok Build CLI 1.0.106 on Windows against a local sample workspace.*

[Product website](https://yetonemore.com/yom-remote/) · [Public repository](https://github.com/yetonemore/yom-remote)

## Protocols and supported surfaces

The bridge talks to the coding agent already installed on your computer:

- **ACP (stdio)** — Grok Build (where Yom Remote started), Goose, Hermes, and any other ACP tool.
- **Stream-JSON** — Claude Code, Qoder CLI, headless Antigravity (`agy`), and any stream-json CLI.
- **Codex SDK / app-server** — Codex.
- **Generic shell-free CLI** — a fixed argument list for another tool, such as Cline, Pi, OpenClaw, Cursor, or a VS Code CLI.

Each profile keeps its own label, working directory, model setting, and permission policy. Install and sign in to each tool on the computer.

## Customizable interface (YOM Themes)

The chat UI includes the YOM Themes engine: 14 built-in color schemes, 10 UI layout slots, and controls for font, density, toolbar, and handedness. Themes are declarative files — `theme.json`, `theme.css`, and `icons.svg` — so you can author a custom theme with your AI coding agents.

## Safety controls & boundaries

- Token authentication, plus an 8-digit pairing code that expires in 5 minutes.
- Loopback (`127.0.0.1`) is the default bind. Mock mode is the default provider.
- ACP permission requests are denied unless you explicitly opt in.
- Commands are shell-free argument lists. Profile environment values that look like secrets are rejected against an allowlist.
- File browsing uses explicit read-only `workspace_roots`.
- Stop kills the process tree, and an orphan reaper cleans leftover child processes.

Yom Remote is a remote chat interface. It is not an SSH terminal, it is not an OS sandbox, and it does not bundle model accounts.

## Local quickstart

Python 3.11 or newer is required. From this repository, on Linux/macOS:

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -e .
cp config.example.yaml config.yaml
cp .env.example .env
python -c "import secrets; print(secrets.token_urlsafe(32))"
```

Put the generated value in `.env` as `BRIDGE_AUTH_TOKEN`. Leave `BRIDGE_PROVIDER_MODE=mock` and `BRIDGE_HOST=127.0.0.1` for the first run.

The command is named `agent-bridge` because that is the local process on your computer; Yom Remote is the product you open on the phone.

```sh
agent-bridge --config config.yaml --env .env serve
```

Open `http://127.0.0.1:8765/app/` and sign in with the token. Mock mode exercises the interface without calling an agent or a paid model. Before live use, set absolute profile `cwd` paths, install/login to your CLIs, run `agent-bridge doctor`, and change the provider mode to `live`. Windows commands and networking steps are in the installation guide.

## Web, PWA and Android

The responsive web application supports conversations, streamed activity, runtime diagnostics, themes, optional read-only file browsing, and operator-defined actions/jobs. Install the PWA from a supported browser using localhost or HTTPS.

Start with the web app or PWA. Android wrapper source is included; no APK is currently published through GitHub Releases. The wrapper displays the same web UI with endpoint profiles, browser sign-in, and optional notifications. It is not an embedded agent runtime. Pair a phone with an 8-digit code that lasts 5 minutes (`agent-bridge pair` on the computer). Bundled addresses are examples, not hosted services. Release builds require HTTPS.

Standalone use needs no Gateway. Yet One More does not operate a hosted Gateway service; once security review finishes, YOM Gateway source will be published so you can compile and self-host it on your own server. [Architecture docs](https://yetonemore.com/yom-gateway/).

## Documentation

- [Quick install](docs/QUICK-INSTALL.md)
- [Configuration reference](docs/CONFIGURATION.md)
- [Architecture](docs/ARCHITECTURE.md)
- [CLI adapter contract](docs/CLI-CONTRACT.md)
- [FAQ](docs/FAQ.md)
- [Security](SECURITY.md)
- [Contributing](CONTRIBUTING.md)
- [Android build](android/README.md)
- [Deployment templates](deploy/README.md)

## License

First-party code is Apache-2.0. See [LICENSE](LICENSE), [NOTICE](NOTICE), [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md), and [TRADEMARKS.md](TRADEMARKS.md).

One bundled theme snapshot has an open licensing notice tracked in [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) and will be cleared or replaced before a stable release.

Brand marks are separate trademarks of Nikita Yu.
