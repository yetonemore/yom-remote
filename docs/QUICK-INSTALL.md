# Quick install

This is a Developer Preview. Begin on localhost with mock agents. Read [SECURITY](../SECURITY.md) before enabling live execution or remote access.

## 1. Prerequisites

- Python 3.11+ and pip, with a writable virtual environment.
- A supported desktop OS; the Python daemon supports Windows and Unix-like systems.
- Each desired agent CLI installed and authenticated as the same OS user that runs the bridge. Model/provider subscriptions are separate.
- Node.js for JavaScript checks in the development suite. Android builds additionally need JDK 17 and Android SDK platform 36.

Obtain the source from `https://github.com/yetonemore/yom-remote` and open a terminal in its root. The command is named `agent-bridge` because that is the local process on your computer; Yet One More Remote is the product you open on the phone.

## 2. Create a virtual environment

Linux/macOS:

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -e .
cp config.example.yaml config.yaml
cp .env.example .env
```

Windows PowerShell (activation is optional):

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e .
Copy-Item config.example.yaml config.yaml
Copy-Item .env.example .env
```

If the environment lives elsewhere, use its full Python/command path. Never install dependencies into the source package directory. The Codex SDK dependency also installs its platform CLI binary and may be a substantial download.

## 3. Generate the sign-in token

```sh
python -c "import secrets; print(secrets.token_urlsafe(32))"
```

On Windows, use `.\.venv\Scripts\python.exe` instead of `python`. Copy the result into `.env` after `BRIDGE_AUTH_TOKEN=`. Do not publish `.env`. Keep:

```dotenv
BRIDGE_PROVIDER_MODE=mock
BRIDGE_HOST=127.0.0.1
BRIDGE_PORT=8765
```

## 4. Start and sign in

```sh
agent-bridge --config config.yaml --env .env serve
```

Windows without activation:

```powershell
.\.venv\Scripts\agent-bridge.exe --config config.yaml --env .env serve
```

Visit `http://127.0.0.1:8765/app/`, enter the token, create a chat and send a message. Mock mode returns a synthetic reply without a CLI/model call. `/health` is a public liveness endpoint; it does not prove CLI authentication or remote-access safety.

## 5. Configure real agents

Run the installed CLI directly first: `grok --help`, `claude --help`, `codex --help`, `qodercli --help`, or `goose --help`. Use that version's documented login/setup flow; confirm a local interactive prompt works before involving the bridge. Do not send provider credentials through chat.

Edit the chosen profile in `config.yaml`:

```yaml
agents:
  - id: grok
    label: Grok Build
    kind: grok
    enabled: true
    cwd: /work/my-project
    model: ""
    permission_mode: default
    warm: true
```

On Windows use an absolute path such as `C:/work/my-project`. Set `cwd` for every enabled profile; disable unavailable CLIs. Keep IDs stable because conversations store them. Leave `model` empty for the native account default, or set a model identifier supported by your installed CLI.

Grok uses persistent ACP when warm mode is enabled. Claude/Qoder use stream-json; Codex uses its SDK; Goose uses ACP. See [configuration](CONFIGURATION.md) and the [adapter contract](CLI-CONTRACT.md). Restricted modes may deny tool requests or wait for upstream approval. Do not enable bypass merely to make a smoke test pass.

Run `agent-bridge --config config.yaml --env .env doctor`, review its findings, then change `.env` to `BRIDGE_PROVIDER_MODE=live` and restart the process from its supervising terminal. `agent-bridge agents` lists configured profiles. A model change requires a new native session; create a new profile/chat when comparing models.

## 6. Connect a phone

A phone's `localhost` is the phone, not your computer.

- **Same LAN:** prefer an HTTPS reverse proxy on the computer, forwarding to `http://127.0.0.1:8765`. Allow only trusted devices through the firewall. Plain HTTP can expose tokens and does not provide normal PWA secure-context features; use it only for disposable debug testing on a trusted isolated network.
- **Tailscale/private VPN:** install and authorize both devices, use least-privilege network ACLs, and publish a private HTTPS endpoint to the loopback bridge. Use the hostname assigned to your own network; this repository contains no personal network presets. VPN membership does not replace bridge authentication.
- **Reverse proxy:** configure a valid certificate for your own domain, preserve streaming responses, disable proxy buffering where needed, and allow long-running connections. Set `BRIDGE_PUBLIC_URL=https://bridge.example.com` to your real HTTPS origin and `BRIDGE_TRUSTED_PROXY` to the proxy's exact address. The example domain is not a running service.

Binding the daemon to another interface is an explicit exposure decision. Never expose it before setting a strong token, firewall and TLS/access policy. Do not use router port forwarding as a shortcut.

Open the HTTPS address in the phone browser, sign in and choose the browser's install/Add to Home Screen action if available. PWA installation, notifications and background behavior vary by browser/OS.

## 7. Android

Start with the web app or PWA. Android wrapper source is included; no APK is currently published through GitHub Releases. Follow [android/README.md](../android/README.md) when you want to build a debug APK yourself with JDK 17, Android SDK platform 36, and the included Gradle wrapper. Add or edit an endpoint to your own bridge HTTPS URL; bundled endpoints are placeholders. Use the sign-in form or generate an 8-digit code with a 5-minute lifetime (`agent-bridge pair` on the host). Debug builds permit cleartext only for development; release builds trust system CAs and require HTTPS. Signing and distribution are the operator's responsibility; no private keystore is supplied.

## 8. Operate and upgrade

Back up the protected data directory and configuration while the daemon is stopped. Install a reviewed version into the virtual environment, run its tests, and restart through your service manager. See [deployment templates](../deploy/README.md). Do not ask a hosted agent to kill its own bridge process. Inspect [FAQ](FAQ.md) for common failures; API/configuration migrations may be required between preview versions.
