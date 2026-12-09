# Architecture

## Boundaries

```text
Browser / PWA / Android WebView
             |
     HTTPS proxy or localhost
             |
   FastAPI bridge daemon ---- SQLite + protected local files
             |
     ChatService / runtime journal
             |
      warm or headless adapters
             |
      local agent CLI / SDK ---- provider service

Optional: bridge -- outbound authenticated WebSocket --> Yet One More Relay
Optional: Telegram bot transport / local dashboard adapter
```

The daemon is the authority for conversation state and execution. The phone is a client, not the process supervisor. Closing a tab does not necessarily stop an agent. Multiple clients can observe the same conversation, but they do not become isolated security tenants.

## Daemon and data

`agent_bridge.cli` loads YAML/environment configuration and starts the selected web/Telegram transport. `web/app.py` exposes FastAPI routes, authentication, pairing, static assets, conversation APIs and streaming responses. `ChatService` coordinates persisted messages, per-conversation execution locks, cancellation and recovery. SQLite stores conversations, messages, jobs and runtime state; files in the configured data directory hold cookies/pairing/settings and related state. Backups must include those protected files, not only the database.

The runtime package normalizes native events into run IDs, sequence/state updates, tool/activity summaries, bounded tails and failure classifications. It sanitizes control characters and obvious credentials before exposing selected native diagnostics. Sanitization is not a comprehensive data-loss-prevention system. A quiet process and a failed process are different states; interactive silence is not an automatic kill timer.

## CLI execution

Profiles describe an agent CLI, working directory, optional model and explicit permission policy. Warm sessions avoid repeated startup and retain native context: Grok/Goose/Hermes use ACP, Claude/Qoder use stream-json, and Codex uses its Python SDK/app-server boundary. Headless adapters run single-turn commands and resume native session IDs where supported. Antigravity is headless-only. Generic commands substitute a prompt argument without shell interpolation and do not provide native continuity.

A warm connection can fail over to headless behavior where the adapter supports it; feature and resume parity depend on the installed CLI. Each configured model should have a separate profile/chat when comparing models. Model identity distinguishes configured values from runtime-reported values; a label is not proof of the underlying model.

OS processes remain privileged according to the daemon's account. Permission modes, prompt constraints, file-browser roots and room recipes do not create an OS sandbox. Conservative ACP callbacks deny permission requests unless unattended behavior was explicitly selected. See [SECURITY](../SECURITY.md).

## Web and PWA

The classic interface uses server-rendered Jinja templates and HTMX. `/app/` is a modular JavaScript interface sharing the same backend; static assets include a pinned theme/design bundle. The service worker supports the installable application shell, not offline agent execution. Browser storage contains interface preferences and connection metadata; authenticated data remains server-controlled. Streaming responses/events update the active conversation and runtime panel, with reconnect/recovery behavior when a phone sleeps or changes network.

## Android

The Java Android wrapper displays the same web UI. It manages endpoint metadata, separate WebView profiles/cookies, navigation policy, external browser sign-in and optional completion notifications. It does not run Python or host agent CLIs. The release network policy trusts system CAs and requires HTTPS; development cleartext settings are separate. Placeholder endpoints must be replaced with the operator's own addresses. Certain Gateway authentication/notification paths are build-time integrations, not a universal hosted login system.

## Optional Relay and integrations

A standalone bridge has no Relay requirement. When configured (`BRIDGE_GATEWAY_URL`), the bridge opens an outbound authenticated WebSocket and advertises its machine capabilities. Relay can route machine RPCs; full web pass-through requires the separate `BRIDGE_UPLINK_WEB=full` opt-in. Notification events contain completion metadata rather than reply bodies. This makes Relay another trusted control-plane component, not merely a static website.

Telegram is a separate external message transport with a configured chat allowlist. The optional local dashboard and room-completion callback have distinct credentials and boundaries. Room mode uses constrained per-kind recipes, fresh turns and scratch settings; treat it as experimental and not a general-purpose isolation boundary.

## Evolution

The current API/configuration/data layout may change during Developer Preview. Preserve backups and validate adapters against installed CLI versions before upgrading. Unit tests use fake native transports; browser tests use isolated mock daemons. Neither substitutes for validating the real provider account, Android device, reverse proxy and host permissions in an operator-owned environment.
