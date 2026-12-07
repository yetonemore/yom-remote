# Deployment templates

These are optional templates, not an installer. Read [SECURITY](../SECURITY.md), prove a manual loopback/mock run first, and adapt paths/accounts before enabling any background service. Do not run deployment scripts from a turn hosted by the bridge they manage.

## Windows

`Start-AgentBridge.ps1` launches the configured project environment; `Watch-AgentBridge.ps1` monitors it and consumes restart requests. `Register-AgentBridgeTasks.ps1 -ProjectRoot C:/work/yom-remote` installs current-user scheduled tasks. Review the entire scripts before executing: registration replaces tasks named `AgentBridge-Serve` / `AgentBridge-Watch` and starts them immediately. `-Unregister` removes those named tasks. The scripts assume a `.venv` under the configured project, create local logs, and use the current user's CLI credentials/PATH. Do not register multiple installations under the same task names.

Keep credentials/configuration local and protected. These scripts are not a sandbox and their process supervision should be tested on a disposable installation before adoption.

## Linux

See [linux/README.md](linux/README.md). The base service uses a dedicated `yomremote` user, `/opt/yom-remote`, loopback configuration, restrictive umask and `NoNewPrivileges=true`. Configure actual CLI locations explicitly. Do not run the daemon as root.

## Restart automation

The optional restart-marker mechanism separates the requesting action from host supervision so the HTTP response/audit record can complete before recycling. Restart control is still privileged. Protect service files, wrapper scripts, Python interpreter and imported modules against modification by the bridge account. Do not grant general `sudo systemctl` permission to agents. Keep automatic restart actions disabled until this boundary has been independently reviewed on your host.

Back up data/configuration before upgrades. Stop/start through the supervising terminal or service manager and verify `/health`, authentication and a synthetic conversation afterward. No deployment command in these docs is required merely to try the preview.
