# FAQ

### 1. Is this ready for an Internet-facing production service?

No. It is a Developer Preview for trusted self-hosting. Read [SECURITY](../SECURITY.md), use loopback/private ingress and TLS, and assume authenticated clients can operate the daemon account through configured tools.

### 2. Where do agents actually run?

On the computer running the Python bridge. The phone/PWA/Android wrapper is only a client. Provider inference may still use external services according to each CLI's configuration.

### 3. Does YOM Remote include Grok Build or other provider accounts?

No. Install and authenticate CLIs separately. Grok Build is a first-class ACP/headless integration, but provider access and model charges are independent of the bridge.

### 4. How do I test without making paid model calls?

Keep `BRIDGE_PROVIDER_MODE=mock`. Start locally, sign in, create a conversation and send a message. Mock mode uses synthetic replies rather than calling real CLIs.

### 5. Why can my phone not open localhost?

Localhost on a phone means the phone itself. Use the computer's own private HTTPS endpoint via a trusted LAN proxy or private VPN. The examples in the repository are not live services.

### 6. Why are tools denied or a turn waiting for approval?

The public defaults are conservative. Native CLIs differ in permission semantics, and there is no universal approval dialog in the bridge. Inspect the CLI locally and use Stop if needed; do not silently enable a bypass. See the permission table in SECURITY.

### 7. Can I enable unattended editing?

Only as an explicit operator choice after isolating the OS account/project and reviewing credentials, hooks and extensions. Set the intended profile's native/bridge permission mode. A private network alone does not make unattended execution safe.

### 8. Why are there several entries for one CLI?

Profiles can represent different projects or models of the same CLI. `label` is a picker name; `kind` chooses the adapter; `model` is passed through. Keep IDs stable because stored chats reference them.

### 9. What is a warm session?

A persistent native process/connection for a conversation, avoiding startup on every turn. It is reaped after the configured idle interval. Unsupported or unavailable warm paths can use headless fallback where implemented. Changing a model does not necessarily change an already-running session.

### 10. Does closing the browser stop a turn?

No. The daemon owns execution. Reopen the conversation to observe it, or use the explicit Stop control. Do not kill the bridge from one of its own agent turns.

### 11. Why does doctor fail?

Common reasons include a missing CLI, missing project directory, default token, invalid action executable, or a permission-mode warning. Run the command as the daemon's OS user and inspect the specific message. Mock UI success does not prove live CLI readiness.

### 12. Is the file browser an agent sandbox?

No. `workspace_roots` limits only the bridge's read-only file browser. Agents/actions/jobs still have the OS account's privileges and upstream CLI permissions.

### 13. How do I revoke access?

Rotate the bridge token, revoke all paired device tokens with `agent-bridge pair --revoke`, and replace the protected cookie-signing secret while stopped if existing browser sessions must be invalidated. Follow the complete incident steps in SECURITY; rotating a token alone is not sufficient for all session types.

### 14. Do I need YOM Gateway?

No. Standalone browser/PWA/Android access works without it. A Gateway adds multi-machine routing and optionally web pass-through, with its own authentication, machine credentials and trust requirements.

### 15. Is there an Android app to install?

Start with the web app or PWA. Android wrapper source is included; no APK is currently published through GitHub Releases. Pair the wrapper, when you build it, with an 8-digit code that lasts 5 minutes (`agent-bridge pair` on the computer).

### 16. Why will a release Android APK not open an HTTP address?

Release builds require HTTPS and trust system certificate authorities. Debug builds have a separate development policy. Do not disable certificate validation to work around an invalid server certificate.

### 17. Where are conversations stored and what should I back up?

In the configured data directory, including SQLite and associated local settings/authentication files. Stop the daemon for a straightforward consistent backup, protect the backup like credentials, and preserve configuration separately. Do not publish diagnostic archives without reviewing them.

### 18. Can I use it offline?

The PWA can retain its application shell, but messaging needs the bridge and any configured provider. Most agent providers require connectivity. Offline shell availability is not offline execution.

### 19. Are all third-party redistribution questions settled?

No. First-party code is Apache-2.0. One bundled theme snapshot has an open licensing notice in THIRD_PARTY_NOTICES.md and will be cleared or replaced before a stable release. Brand marks are separate trademarks of Nikita Yu.
