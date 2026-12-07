# Linux service template

Review `agent-bridge.service` before copying it into the host's systemd configuration. It assumes a dedicated unprivileged `yomremote` account, installation at `/opt/yom-remote`, virtual environment at `/opt/yom-remote/.venv`, and local `.env` / `config.yaml`. Provision those deliberately; the template does not create them.

Keep installation code/interpreter/service files administrator-owned and not writable by agent processes. Give the service account write access only to its data/log/project directories and required CLI settings. Add the exact directories containing your authenticated agent executables to the service PATH. Set the protected environment file to loopback/mock first, generate a token, and validate a manual launch as the service account. Move to live mode only after `doctor` and local CLI checks.

The template enables a restrictive umask, private temporary directory and `NoNewPrivileges=true`. Some CLIs may need additional host facilities; investigate specific failures rather than dropping all restrictions. Terminate TLS at a separate reverse proxy and restrict ingress. Start/restart the installed unit only from a host administrator session, then verify health, authentication and a mock conversation.

## Optional restart consumer

`agent-bridge-restart.path` observes the marker path, `agent-bridge-restart.timer` retries pending work, and `agent-bridge-restart.service` invokes `consume-restart-request.sh`. This optional service runs as root. Do not enable it until the script and the Python interpreter/modules it executes are root-owned and protected from bridge writes.

The script supports `AGENT_BRIDGE_LOGS_DIR`, `AGENT_BRIDGE_RESTARTCTL_PYTHON`, `AGENT_BRIDGE_SYSTEMD_UNIT`, `AGENT_BRIDGE_RESTART_MIN_AGE_S` (10), `AGENT_BRIDGE_PORT` (8765), `AGENT_BRIDGE_RESTART_MAX_ATTEMPTS` (3), and `AGENT_BRIDGE_HEALTH_URL`. Align all unit paths and the marker directory with your actual installation. Default sample paths use `/opt/yom-remote`, not a personal home/worktree.

The consumer waits for marker age, checks a new process/invocation and health response, and records a bounded retry/alert on failure. Unit files are templates only: installation, privilege review and runtime verification are operator tasks. Do not execute this consumer from a bridge child or use it to restart another installation.
