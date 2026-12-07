# Configuration reference

Read [SECURITY](../SECURITY.md) first. Configuration belongs to the operator, not a remote chat participant. Examples are not hosted endpoints.

## Files and precedence

The command is `agent-bridge [--config FILE] [--env FILE] COMMAND`; global options precede `serve`, `doctor`, `agents`, `pair`, `version`, `telegram`, or `both`.

1. Explicit CLI paths take precedence over `BRIDGE_CONFIG_FILE` / `BRIDGE_ENV_FILE`, then `config.yaml` / `.env` in the working directory.
2. Existing process environment wins over values loaded from `.env`. The minimal dotenv loader supports simple `KEY=value` lines, not shell evaluation.
3. Environment variables override supported YAML fields. Most daemon settings are environment-only; arbitrary top-level YAML keys do not configure them.
4. If the selected YAML file is missing, the loader can fall back to `config.example.yaml` with a warning. If no profiles are loaded, built-in Grok and Claude profiles are used. Use `enabled: false`, not an empty list, when you intend no live profiles.
5. Relative `paths.data_dir` / `BRIDGE_DATA_DIR` is anchored to the configuration file's directory. A saved machine nickname in `data/settings.json` overrides the environment label.

## YAML sections

| Key | Default | Meaning |
|---|---|---|
| `agents` | Grok + Claude fallback | List of CLI profiles below |
| `paths.data_dir` | `data` | Protected SQLite, session and settings storage |
| `workspace_roots` | `[]` | Explicit read-only file-browser roots; not an agent sandbox |
| `actions` | `[]` | Fixed-argv, confirmed operator actions |
| `jobs` | `[]` | Fixed-argv background job templates |
| `notify.uplink` | `false` | Send completion metadata to configured Gateway |
| `notify.machine_id` | empty | Gateway machine ID; otherwise derived from label |
| `hq_enabled` | `false` | Optional dashboard features |
| `hermes_hq.base_url` | `http://127.0.0.1:9119` | Optional local dashboard origin |
| `hermes_hq.token` | empty | Dashboard secret; prefer environment rather than YAML |
| `hermes_hq.enabled` | `false` | Fallback for `hq_enabled` when that key is absent |
| `loop_lag_dump` | `true` | Write diagnostics for event-loop stalls |
| `loop_lag_threshold_s` | `3` | Diagnostic stall threshold |
| `room` | scratch-directory defaults | Restricted conference recipes, described below |

### Agent profile fields

| Field | Default | Meaning |
|---|---|---|
| `id` | generated `agent-N` if absent | Stable conversation/profile key; explicitly choose one |
| `label` | ID | Human-readable picker label |
| `kind` | `mock` | `grok`, `claude`, `codex`, `qoder`, `goose`, `agy`, `hermes`, `generic`, or `mock` |
| `enabled` | `true` | Whether the profile is offered for new chats |
| `cwd` | empty | Set an absolute existing project directory for live use |
| `model` | empty | Native CLI default; nonempty values are passed through unchanged |
| `permission_mode` | `default` | CLI-specific; missing/empty YAML values are conservative |
| `warm` | `false` | Keep a persistent process/session where supported |
| `timeout` | `0` | Legacy/unattended ceiling; not an ordinary interactive-chat kill timer |
| `idle_timeout` | `180` | Quiet-time indication; interactive silence alone is not termination |
| `extra_args` | `[]` | Trusted native arguments; can undermine permission settings |
| `command` | `[]` | Generic-kind argv; each `{prompt}` argument is replaced by the prompt |
| `instructions_file` | empty | Standing prompt file, absolute or relative to cwd; missing/empty file fails the turn |
| `env` | `{}` | Non-secret per-profile map; only `YOMBOT_SEAT_SENDER` is currently allowed |

`env` values must be short non-secret identifiers. Provider keys belong in the host's protected CLI/environment configuration, not profile maps. Child processes inherit the host environment; this is another reason to use a dedicated OS account. `room_turn` is runtime-only and is not a YAML field.

The shipped example provides Grok Build and Claude enabled for mock use, and disabled Codex/Qoder/Goose/Antigravity/Hermes examples. Configure each before enabling live mode. Add multiple entries of the same kind to select different projects/models; do not rename IDs used by existing chats.

| Kind | Executable / transport | Suggested preview mode |
|---|---|---|
| Grok Build | `grok`, ACP warm or headless | `default` (or native `plan`) |
| Claude Code | `claude`, stream-json | `default` |
| Codex | SDK/app-server warm, `codex exec` fallback | `default` |
| Qoder | `qodercli`, stream-json | `dont_ask` |
| Goose | `goose acp` / `goose run` | `default` |
| Antigravity | `agy`, headless only | `default` |
| Hermes | `hermes acp` / `hermes chat` | `default` |

See [CLI-CONTRACT](CLI-CONTRACT.md) for limitations and [SECURITY](../SECURITY.md) for explicitly enabled unattended behavior. No universal mode spelling exists across all CLIs.

### Actions and jobs

An action requires `id` and nonempty `command`. Other fields: `label` (ID), `description` (empty), `confirm` (empty; UI can use the label), `category` (`general`), `timeout` (30 seconds).

A job requires `id` and nonempty `command`. Other fields: `label` (ID), `description` (empty), `cwd` (empty), `timeout` (3600 seconds), `idle_timeout` (300 seconds). Unlike interactive chat, jobs have explicit lifetime controls. Neither facility is enabled by the public example.

```yaml
jobs:
  - id: project-tests
    label: Project tests
    command: ["python", "-m", "pytest", "-q"]
    cwd: /work/my-project
    timeout: 600
    idle_timeout: 120
```

The executable must exist in the daemon account's PATH. Arguments are fixed arrays, not client-supplied shell expressions. A configured program can still perform dangerous operations.

### Room mode

`room.cwd` defaults to `~/conference-room-cwd`. `room.card` can provide inline instructions; `room.card_file` takes precedence when configured. The built-in card requests plain text and no tools. `room.isolation.agy_gemini_dir` and `room.isolation.qoder_config_dir` select clean per-CLI settings directories. Required directories must exist. Grok/Claude have constrained recipes; Antigravity/Qoder need configured isolation paths. Codex/Goose/Hermes are not room-capable. Room turns do not reuse ordinary warm sessions or standing profile instruction files. This is defense in depth, not an OS sandbox.

## Environment variables

| Variable | Default / purpose |
|---|---|
| `BRIDGE_CONFIG_FILE`, `BRIDGE_ENV_FILE` | Optional file paths; CLI arguments win |
| `BRIDGE_PROVIDER_MODE` | `mock`; use `live` only after CLI setup |
| `BRIDGE_AUTH_TOKEN` | `change-me`; replace with a random token |
| `BRIDGE_HOST`, `BRIDGE_PORT` | `127.0.0.1`, `8765` |
| `BRIDGE_PUBLIC_URL` | Empty; actual external origin for links/cookie decisions |
| `BRIDGE_MACHINE_NAME` | Empty; OS hostname fallback, unless saved nickname exists |
| `BRIDGE_DATA_DIR` | `data`; overrides YAML storage directory |
| `BRIDGE_TRUSTED_PROXY` | Empty; exact trusted reverse-proxy IP |
| `BRIDGE_CORS_ORIGINS` | Empty; comma-separated exact browser origins, trailing slashes stripped |
| `BRIDGE_WARM_IDLE_S` | `900`; idle warm-process reaping |
| `BRIDGE_WARM_MAX_SESSIONS` | `0` means unlimited; positive value enables LRU cap |
| `BRIDGE_GATEWAY_URL` | Empty; outbound Gateway WebSocket URL |
| `BRIDGE_MACHINE_KEY` | Empty; private machine credential for Gateway |
| `BRIDGE_UPLINK_WEB` | `off`; only `off` or `full` accepted |
| `BRIDGE_NOTIFY_UPLINK` | `false`; overrides YAML notification toggle |
| `BRIDGE_NOTIFY_MACHINE_ID` | Empty; overrides YAML machine ID |
| `BRIDGE_TG_BOT_TOKEN` | Empty; Telegram bot token |
| `BRIDGE_TG_ALLOWED_CHAT_IDS` | Empty; comma/semicolon-separated numeric allowlist |
| `BRIDGE_ORPHAN_CHILD_STOP` | `false`; optional stored-child cleanup |
| `BRIDGE_LOOP_LAG_DUMP` | `true`; overrides YAML diagnostics toggle |
| `BRIDGE_LOOP_LAG_THRESHOLD_S` | `3`; seconds |
| `BRIDGE_HQ_ENABLED` | `false`; overrides dashboard toggle |
| `HERMES_HQ_BASE_URL`, `HERMES_HQ_TOKEN` | Optional local dashboard origin/secret |
| `BRIDGE_SURFACE_ROSTER` | Optional operator JSON registry of agent CLIs; otherwise the packaged `identity/surfaces.json` |
| `BRIDGE_REAP_ORPHANS` | `1`; set `0` to disable startup orphan reaping, automatically disabled in pytest |
| `BRIDGE_HQ_ROOM_NOTIFY_SECRET_FILE` | Optional path to the room-completion callback secret; legacy `YOMBOT_HQ_ROOM_NOTIFY_SECRET_FILE` is also accepted |
| `AGENT_BRIDGE_BUILD_SHA`, `AGENT_BRIDGE_BUILD_DIR` | Optional build identity metadata; avoid publishing private filesystem paths |

Boolean toggles accept `1`, `true`, `yes`, `on` (case-insensitive). Warm limits and port parse numbers. The per-conversation rate limit defaults to 10 turns/60 seconds in `BridgeConfig`; it has no YAML/environment override in this preview. Standard native variables such as `PATH`, `GROK_HOME`, `HERMES_HOME`, `GOOSE_MODEL`, `GOOSE_PROVIDER` and provider credentials remain the upstream CLI's responsibility. The bridge sets child/process markers and permission-related Goose/Hermes variables at launch.

The optional room-finished callback requires a loopback socket peer and an owner-only secret file. Its permission check uses POSIX mode bits; ordinary Windows files fail closed because `chmod` does not express equivalent NTFS permissions. Leave this integration disabled on Windows; do not weaken the file-permission check to enable it.

## Authentication, CORS and optional uplink

Use the sign-in form, bearer API authentication, or a host-generated 8-digit pairing code with a 5-minute lifetime (`agent-bridge pair`). `agent-bridge pair --revoke` revokes all paired devices. Cookie revocation is separate; follow [SECURITY](../SECURITY.md). The bridge intentionally serves a public UI shell and `/health`; private data endpoints still require authentication.

For a separate fleet frontend, set `BRIDGE_CORS_ORIGINS=https://frontend.example.com` to your actual origin; do not add an origin merely because a link points to it. CORS does not open a firewall or grant authorization.

For a trusted Gateway deployment, provision its machine identity/key first, then set `BRIDGE_GATEWAY_URL` to its documented `wss://` machine endpoint and `BRIDGE_MACHINE_KEY` to the issued key. Do not guess the endpoint path. `BRIDGE_UPLINK_WEB=off` permits the machine protocol without general web forwarding; `full` grants additional access to the web app. Set notification machine ID to the Gateway's exact ID. Standalone use needs none of these variables. See `https://yetonemore.com/yom-gateway/` for that component's architecture and setup notes (source held for security review).
