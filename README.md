# Yom Remote

> **Developer Preview** — early self-hosted software for developers. APIs and configuration may evolve. Read [SECURITY.md](SECURITY.md) before exposing the bridge beyond localhost. This is not a multi-tenant service or an agent sandbox.

[![License: Apache-2.0](https://img.shields.io/badge/License-Apache--2.0-blue.svg)](LICENSE)

Yom Remote puts Grok Build — and the other coding agents on your machine — on your phone. Projects, CLIs, and sessions stay on your computer; the phone is just the chat.

<p align="center">
  <img src="docs/images/yom-remote-mobile-chat.png" alt="Yom Remote phone chat with Grok Build" width="270">&nbsp;&nbsp;
  <img src="docs/images/yom-remote-mobile-activity.png" alt="Yom Remote phone Activity timeline" width="270">
</p>

<p align="center">
  <img src="docs/images/yom-remote-desktop.png" alt="Yom Remote desktop view with Grok Build" width="760">
</p>

*Live capture on 2026-12-08 — Yom Remote v0.11.0 with Grok Build CLI 1.0.106 on Windows against a local sample workspace.*

[Product website](https://yetonemore.com/yom-remote/) · [Public repository](https://github.com/yetonemore/yom-remote)

## Grok Build and multi-CLI workflows

Grok Build is a first-class workflow: configure a project directory, use a persistent ACP connection for multi-turn chat, and reconnect to the same conversation from your phone. The bridge also supports Claude Code, Codex, Qoder CLI and Goose, with optional Antigravity and Hermes adapters. Each profile has its own label, working directory, model setting and permission policy. Multiple profiles can target different projects or models without pretending that every CLI has the same capabilities.

The bridge does not supply model accounts or credentials. Install and authenticate each CLI independently. Conservative defaults can refuse tool actions or require approval; unattended execution is a deliberate security decision, not a prerequisite for using the UI.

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

Standalone use needs no Gateway. The optional [YOM Gateway](https://yetonemore.com/yom-gateway/) (source held for security review) connects multiple bridges through an outbound uplink; it adds a trust boundary and must be secured separately.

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
