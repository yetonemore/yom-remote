#!/bin/bash
# Host-owned Yom Remote restart consumer (BL-067 Linux, BL-187 verify).
# Mirrors deploy/Watch-AgentBridge.ps1: consume-once + age guard via
# agent_bridge.restartctl, then recycle the unit. Never run this from a
# bridge child. Root-only: children must not hold systemctl restart rights.
#
# PathExists can fire the instant the marker appears. wait-consume holds
# for AGENT_BRIDGE_RESTART_MIN_AGE_S (default 10) so the action subprocess,
# audit row, and HTTP response complete before recycle begins.
#
# Success is not "systemctl restart returned 0". Type=simple must come
# back as a different MainPID and /health must answer. Type=oneshot (the
# sequencing proof) must show a new InvocationID. A miss logs
# RESTART FAILED, writes ALERT-bridge.md, and rewrites the marker for a
# bounded retry. Exit 0 on that miss so Restart=on-failure does not
# tight-loop; the timer picks the marker up after retry_not_before.
set -euo pipefail

LOGS_DIR="${AGENT_BRIDGE_LOGS_DIR:-/opt/yom-remote/logs}"
PY="${AGENT_BRIDGE_RESTARTCTL_PYTHON:-/opt/yom-remote/.venv/bin/python}"
UNIT="${AGENT_BRIDGE_SYSTEMD_UNIT:-agent-bridge.service}"
MIN_AGE="${AGENT_BRIDGE_RESTART_MIN_AGE_S:-10}"
PORT="${AGENT_BRIDGE_PORT:-8765}"
MAX_ATTEMPTS="${AGENT_BRIDGE_RESTART_MAX_ATTEMPTS:-3}"

if [ "$(id -u)" -ne 0 ]; then
  echo "consume-restart-request.sh must run as root" >&2
  exit 2
fi

if [ ! -x "$PY" ]; then
  echo "restartctl python missing: $PY" >&2
  exit 2
fi

payload_file=$(mktemp)
trap 'rm -f "$payload_file"' EXIT

# Exit 1 from wait-consume = no fresh/ready marker (stale already dropped,
# or still inside grace / retry backoff). That is success for a path-unit
# or timer tick, not a failed systemd unit. Any other non-zero (missing
# interpreter crash, etc.) fails the unit so Restart=on-failure can retry
# without relying on PathExists retrigger — the marker is still on disk
# in that case because wait-consume did not consume it.
set +e
"$PY" -m agent_bridge.restartctl wait-consume \
  --logs-dir "$LOGS_DIR" --max-age 600 --min-age "$MIN_AGE" \
  >"$payload_file"
rc=$?
set -e
if [ "$rc" -eq 1 ]; then
  exit 0
fi
if [ "$rc" -ne 0 ]; then
  exit "$rc"
fi

set +e
unit_type=$(systemctl show -p Type --value "$UNIT" 2>/dev/null | tr -d '\r')
old_main=$(systemctl show -p MainPID --value "$UNIT" 2>/dev/null | tr -d '\r')
old_inv=$(systemctl show -p InvocationID --value "$UNIT" 2>/dev/null | tr -d '\r')
systemctl restart "$UNIT"
restart_rc=$?
set -e

health_url=""
case "${unit_type:-simple}" in
  oneshot) health_url="${AGENT_BRIDGE_HEALTH_URL:-}" ;;
  *) health_url="${AGENT_BRIDGE_HEALTH_URL:-http://127.0.0.1:${PORT}/health}" ;;
esac

tries=15
pause=1
if [ "${unit_type:-simple}" = "oneshot" ]; then
  # systemctl restart already waited for the oneshot process. A short
  # resample covers a late InvocationID publish without holding the
  # sequencing proof for the simple-unit health wait.
  tries=5
  pause=0.2
fi

verified=1
new_main=""
new_inv=""
health_flag="skip"
i=0
while [ "$i" -lt "$tries" ]; do
  i=$((i + 1))
  set +e
  new_main=$(systemctl show -p MainPID --value "$UNIT" 2>/dev/null | tr -d '\r')
  new_inv=$(systemctl show -p InvocationID --value "$UNIT" 2>/dev/null | tr -d '\r')
  set -e
  health_flag="skip"
  if [ -n "$health_url" ]; then
    if "$PY" -m agent_bridge.restartctl health --url "$health_url"; then
      health_flag="1"
    else
      health_flag="0"
    fi
  fi
  if [ "$restart_rc" -eq 0 ] && "$PY" -m agent_bridge.restartctl service-verdict \
      --unit-type "${unit_type:-simple}" \
      --old-main-pid "${old_main:-0}" \
      --new-main-pid "${new_main:-0}" \
      --old-invocation "${old_inv:-}" \
      --new-invocation "${new_inv:-}" \
      --health "$health_flag" \
      --restart-rc "$restart_rc"; then
    verified=0
    break
  fi
  if [ "$restart_rc" -ne 0 ]; then
    break
  fi
  if [ "$i" -lt "$tries" ]; then
    sleep "$pause"
  fi
done

if [ "$verified" -eq 0 ]; then
  "$PY" -m agent_bridge.restartctl clear-alert --logs-dir "$LOGS_DIR" || true
  exit 0
fi

reason="RESTART FAILED: unit=${UNIT} type=${unit_type:-unknown} old_main=${old_main:-0} new_main=${new_main:-0} health=${health_flag} systemctl=${restart_rc}"
echo "$reason" >&2
"$PY" -m agent_bridge.restartctl write-alert --logs-dir "$LOGS_DIR" --reason "$reason" || true
set +e
"$PY" -m agent_bridge.restartctl defer \
  --logs-dir "$LOGS_DIR" \
  --payload-file "$payload_file" \
  --max-attempts "$MAX_ATTEMPTS"
defer_rc=$?
set -e
if [ "$defer_rc" -eq 0 ]; then
  echo "restart marker kept for a bounded retry" >&2
elif [ "$defer_rc" -eq 2 ]; then
  echo "restart attempts exhausted; marker not kept" >&2
else
  echo "restart defer failed exit=${defer_rc}" >&2
fi
# Exit 0: systemd Restart=on-failure must not spin. The timer retries
# after retry_not_before, at most MAX_ATTEMPTS, then the marker is dropped.
exit 0
