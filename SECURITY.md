# Security

## Developer Preview threat model

Yet One More Remote is a single-operator remote control plane for programs running as the bridge's OS user. An authenticated client can cause configured agents, actions and jobs to access that user's files, tools, credentials and network. Treat bridge access as workstation access. It is not safe for anonymous hosting or mutually untrusted users. A private network is not a sandbox, and an agent's instruction prompt is not an enforcement boundary.

## Before enabling live mode or remote access

- Keep `BRIDGE_HOST=127.0.0.1` by default. Never expose a development listener directly to the Internet.
- Generate a unique high-entropy `BRIDGE_AUTH_TOKEN`; never use `change-me` outside disposable loopback testing. Startup refuses that default token on non-loopback binds.
- Terminate TLS at a maintained reverse proxy. Restrict ingress with a firewall and, preferably, a private VPN/access policy. Do not forward the bridge port on a home router.
- Set `BRIDGE_PUBLIC_URL` to the actual HTTPS origin. Set `BRIDGE_TRUSTED_PROXY` only to the immediate trusted proxy address; do not trust arbitrary forwarded headers.
- Keep CORS empty unless a specific frontend needs it. Allow exact origins, never a wildcard. CORS is browser policy, not authentication or a network firewall.
- Use a dedicated unprivileged OS account and a disposable project/worktree or container. Do not run the daemon as administrator/root. Restrict provider credentials and OS permissions independently.
- Review every enabled profile, `cwd`, `instructions_file`, `command`, `extra_args`, action and job. Configuration and executable directories must not be writable by untrusted clients.
- Leave Relay uplink, full-web uplink, Telegram, notifications and dashboard integration disabled unless needed. Each expands the trust/data boundary.
- Back up the data directory securely. Protect `.env`, CLI login stores, cookies, pairing records, transcripts, native output, attachments, logs and the SQLite database. Redaction is best-effort, not a guarantee.

## Agent permissions: explicit opt-in

New/fallback profiles use `default`; missing/empty YAML modes normalize to it. The public example uses `dont_ask` for Qoder and conservative modes for every other CLI. The bridge no longer treats an omitted mode as permission to bypass checks.

| Runner | Conservative behavior | Explicit unattended behavior |
|---|---|---|
| Grok ACP | `default`/`plan` do not launch with automatic approval; permission callbacks are rejected or cancelled | `dontAsk`, `bypassPermissions` and their supported bridge aliases can auto-approve ACP callbacks |
| Claude/Qoder | CLI permission mode is passed through; default/deny modes may refuse tools or wait for CLI approval | Native bypass modes are passed through only when configured |
| Codex SDK/headless | SDK denies approval escalation; headless sets `--ask-for-approval never`; both select a read-only sandbox | Explicit bridge unattended modes select automatic review/full access or the native bypass flag |
| Antigravity | No skip-permissions flag for default/empty mode | Explicit skip/auto/dontAsk/bypass or accept-edits aliases add the skip-permissions flag |
| Hermes | No automatic yolo/hook acceptance; inherited bridge yolo/hook variables are cleared | Explicit yolo/auto/dontAsk/bypass/off/allow aliases enable those options |
| Goose | `GOOSE_MODE=approve`; ACP permission requests are not automatically granted | Explicit bypass/allow selects auto mode; inspect your native CLI configuration too |

**The same word does not mean the same thing across CLIs.** In particular Codex `dontAsk` is a bridge bypass alias, not a read-only policy. Grok ACP `dontAsk` historically enables automatic callbacks. Do not copy permission modes between profiles. The UI does not implement a universal interactive approval dialog, so restricted turns may fail or wait. Use Stop and inspect the CLI locally rather than silently changing to a bypass.

To opt in, edit only the intended profile after isolating its OS account/project: for example `permission_mode: bypassPermissions` for Grok/Claude or `bypass_permissions` for Qoder. These are dangerous options, not recommended defaults. `extra_args`, generic commands, native CLI settings, hooks and extensions can override protections; the bridge does not validate all upstream options. Runtime policies require testing with your installed CLI version.

## Authentication and revocation

The bridge accepts bearer-token API authentication and signs browser session cookies using `data/.cookie_secret`. Cookies are HttpOnly and SameSite=Lax; HTTPS/public-origin configuration controls their Secure behavior. Sessions are deliberately long-lived — the server lifetime is ten years, and browsers may cap persistence — so your phone stays signed in. To sign phones out, stop the bridge, run `agent-bridge pair --revoke` (revokes every paired device token), and replace `data/.cookie_secret` (invalidates existing browser session cookies). Authentication attempts have an in-memory rate limit, which resets with a daemon restart and is not a replacement for edge protection.

Prefer the sign-in form or an 8-digit pairing code. `agent-bridge pair` prints a code that lasts 5 minutes. Legacy `?token=` URLs remain accepted for compatibility and are redirected to a clean URL, but tokens can still reach browser history, proxy logs or referrers. Do not share, bookmark or log such URLs. Avoid putting tokens directly into shell commands/history.

For a compromise: disconnect remote ingress/uplink, stop the daemon from its supervising terminal/service, rotate `BRIDGE_AUTH_TOKEN`, revoke paired devices (`agent-bridge pair --revoke` revokes all paired device tokens), and replace the data directory's `.cookie_secret` to invalidate existing browser sessions. Restart, reauthenticate trusted devices, and rotate any provider/Gateway credentials the compromised account could access. Token rotation alone must not be assumed to revoke independently signed cookies. Preserve evidence securely without publishing transcripts or raw tokens.

## Files, jobs and optional services

`workspace_roots` is an explicit read-only browser allowlist; it does not restrict the agent's filesystem access. Actions and jobs use fixed operator-configured argument arrays, not arbitrary client shell strings, but those programs still run with host privileges. Keep all three empty until reviewed. Restart automation must be host-owned, with scripts/interpreters protected from bridge-user modification; never give the bridge general sudo rights.

The optional Relay hub receives authenticated machine RPCs. `BRIDGE_UPLINK_WEB=full` additionally lets Relay forward requests into the bridge web application; enable only for a Relay instance you fully trust. Protect the machine key and TLS connection. Notifications send metadata rather than reply bodies. Telegram sends conversation material through a third party and needs a strict chat-ID allowlist.

Room mode uses scratch directories, constrained recipes and prompts, but is not proven OS isolation. The optional dashboard adapter and internal completion callback are privileged integrations, not a general multi-user authorization system. Release checks query GitHub metadata; independently verify any code/artifacts before installing. A successful privacy scan or unit suite is not a penetration test or production-security certification.

## Reporting vulnerabilities

Send a minimal private report to `dev@yetonemore.com` with affected version, reproducible steps and impact. Do not include live credentials or private transcripts. Avoid public exploit details until coordinated disclosure; no response-time guarantee is made for this developer preview. No stable-version support window is promised yet.
