# Yom Remote

> **Developer Preview** — early self-hosted software for developers. APIs and configuration may evolve. Read [SECURITY.md](SECURITY.md) before exposing the bridge beyond localhost. This is not a multi-tenant service or an agent sandbox.

[![License: Apache-2.0](https://img.shields.io/badge/License-Apache--2.0-blue.svg)](LICENSE)

Yom Remote brings your local CLI agents to a phone-friendly web app. Keep projects, CLI installations and agent sessions on your computer; use a browser, installed PWA, or Android wrapper to send messages, follow streamed work, stop a turn and return to a conversation.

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

Put the generated value in `.env` as `BRIDGE_AUTH_TOKEN`. Leave `BRIDGE_PROVIDER_MODE=mock` and `BRIDGE_HOST=127.0.0.1` for the first run:

```sh
agent-bridge --config config.yaml --env .env serve
```

Open `http://127.0.0.1:8765/app/` and sign in with the token. Mock mode exercises the interface without calling an agent or a paid model. Before live use, set absolute profile `cwd` paths, install/login to your CLIs, run `agent-bridge doctor`, and change the provider mode to `live`. Windows commands and networking steps are in the installation guide.

## Web, PWA and Android

The responsive web application supports conversations, streamed activity, runtime diagnostics, themes, optional read-only file browsing, and operator-defined actions/jobs. Install the PWA from a supported browser using localhost or HTTPS. The Android client wraps the same web UI with endpoint profiles, browser sign-in and optional notifications; it is not an embedded agent runtime. Its bundled addresses are examples, not hosted services. Release builds require HTTPS.

Standalone use needs no Gateway. The optional [YOM Gateway](https://yetonemore.com/yom-gateway/) (public repository currently held pending security hardening) connects multiple bridges through an outbound uplink; it adds a trust boundary and must be secured separately.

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

## License and preview limitations

First-party code is Apache-2.0. See [LICENSE](LICENSE), [NOTICE](NOTICE), [third-party notices](THIRD_PARTY_NOTICES.md), and [trademarks](TRADEMARKS.md). The pinned theme snapshot has an unresolved kit-license notice recorded in the third-party notices; this preview does not claim that all redistribution questions are settled. CLI compatibility, Android device behavior and production hardening need validation for your environment.

The public export removes an internal approval reference from the Classic theme README and updates the integrity manifests. All runtime theme assets remain unchanged. The preserved third-party notices identify the original snapshot; this documentation-only repin does not resolve its licensing flags.
