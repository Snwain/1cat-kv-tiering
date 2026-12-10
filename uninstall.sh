#!/usr/bin/env bash
# uninstall.sh — stop and remove the watchdog service + installed script.
# Logs, JSONL telemetry, and the state file are LEFT IN PLACE (remove by hand
# if you want them gone).
set -euo pipefail
[[ $EUID -eq 0 ]] || { echo "ERROR: run as root (sudo ./uninstall.sh)" >&2; exit 1; }

systemctl disable --now kv-pool-watchdog.service 2>/dev/null || true
rm -f /etc/systemd/system/kv-pool-watchdog.service
rm -f /usr/local/sbin/kv-pool-watchdog.py
systemctl daemon-reload
systemctl reset-failed kv-pool-watchdog.service 2>/dev/null || true

echo "Uninstalled service + script."
echo "Kept (delete manually if desired):"
echo "  /var/log/kv-pool-watchdog.log"
echo "  /var/log/kv-pool-watchdog.jsonl"
echo "  /var/lib/kv-pool-watchdog-state.json"
