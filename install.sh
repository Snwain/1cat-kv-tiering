#!/usr/bin/env bash
# install.sh — install the KV disk-cache watchdog as a systemd service.
#
# Usage:
#   sudo ./install.sh
#   sudo MOUNT=/data/kv KV_ROOT=/data/kv/kv-1cat HIGH_PCT=85 LOW_PCT=65 ./install.sh
#   sudo NASWATCH_URL=http://monitor.lan:8790 ./install.sh   # optional pool-health push
#
# Steps:
#   1. preflight the target mount + KV root (warn, don't hard-fail)
#   2. install kv-pool-watchdog.py -> /usr/local/sbin/
#   3. write /etc/systemd/system/kv-pool-watchdog.service (mount-unit aware)
#   4. enable + start
#   5. print verification (status, log tail, first report, doctor verdict)
set -euo pipefail

MOUNT="${MOUNT:-/mnt/nvme-kv}"
KV_ROOT="${KV_ROOT:-$MOUNT/kv-1cat}"
HIGH_PCT="${HIGH_PCT:-80}"
LOW_PCT="${LOW_PCT:-60}"
HEARTBEAT="${HEARTBEAT:-30}"
SNAP_INTERVAL="${SNAP_INTERVAL:-300}"
LOG="${LOG:-/var/log/kv-pool-watchdog.log}"
JLOG="${JLOG:-/var/log/kv-pool-watchdog.jsonl}"
STATE_FILE="${STATE_FILE:-/var/lib/kv-pool-watchdog-state.json}"
# optional: push pool health (mounted / md_state / per-disk temps) to a monitor
NASWATCH_URL="${NASWATCH_URL:-}"
NASWATCH_FALLBACK="${NASWATCH_FALLBACK:-}"

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SCRIPT_SRC="$HERE/kv-pool-watchdog.py"

[[ $EUID -eq 0 ]] || { echo "ERROR: run as root (sudo ./install.sh)" >&2; exit 1; }
[[ -f "$SCRIPT_SRC" ]] || { echo "ERROR: kv-pool-watchdog.py not found next to install.sh" >&2; exit 1; }

# --- preflight (warnings only; the daemon also self-checks at runtime) ---
if command -v mountpoint >/dev/null 2>&1 && ! mountpoint -q "$MOUNT"; then
  echo "WARN: $MOUNT is not a mountpoint yet — watchdog will FATAL at runtime until it is mounted."
fi
if [[ ! -d "$KV_ROOT" ]]; then
  echo "WARN: KV root $KV_ROOT does not exist yet (OneCat Studio creates it on first disk-tier write)."
  echo "      The watchdog will run monitor-only until it appears. If it never appears,"
  echo "      the engine may be writing KV somewhere else — check that the fs"
  echo "      secondary_tier root_dir in the engine launch args matches KV_ROOT."
  if [[ -d "$MOUNT" ]]; then
    echo "      top level of $MOUNT:"
    ls -A "$MOUNT" 2>/dev/null | head -20 | sed 's/^/        /' || true
  fi
fi

# systemd escapes '/'->'-' and '.'->'-' in unit names; /mnt/nvme-kv -> mnt-nvme-kv.mount
mount_unit="$(printf '%s' "${MOUNT#/}" | tr '/.' '--').mount"

extra_env=""
[[ -n "$NASWATCH_URL" ]] && extra_env+="Environment=NASWATCH_URL=$NASWATCH_URL"

cat > /etc/systemd/system/kv-pool-watchdog.service <<EOF
[Unit]
Description=KV disk cache watermark watchdog (OneCat Studio disk tier)
After=local-fs.target ${mount_unit}
Wants=${mount_unit}

[Service]
Type=simple
ExecStart=/usr/bin/python3 /usr/local/sbin/kv-pool-watchdog.py
Environment=MOUNT=${MOUNT}
Environment=ROOT=${KV_ROOT}
Environment=HIGH_PCT=${HIGH_PCT}
Environment=LOW_PCT=${LOW_PCT}
Environment=HEARTBEAT=${HEARTBEAT}
Environment=SNAP_INTERVAL=${SNAP_INTERVAL}
Environment=LOG=${LOG}
Environment=JLOG=${JLOG}
Environment=STATE_FILE=${STATE_FILE}
${extra_env}Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable --now kv-pool-watchdog.service

echo
echo "=== status ==="
systemctl --no-pager --full status kv-pool-watchdog.service 2>&1 | head -12 || true
echo
echo "=== log tail ==="
tail -6 "$LOG" 2>/dev/null || echo "(no log yet)"
echo
echo "=== first report ==="
python3 /usr/local/sbin/kv-pool-watchdog.py --report 2>/dev/null || true
echo
echo "=== doctor (run again any time: sudo python3 /usr/local/sbin/kv-pool-watchdog.py --doctor) ==="
python3 /usr/local/sbin/kv-pool-watchdog.py --doctor 2>/dev/null || true
echo
echo "Installed. Telemetry: $JLOG   Text log: $LOG   State: $STATE_FILE"
\n'
[[ -n "$NASWATCH_FALLBACK" ]] && extra_env+="Environment=NASWATCH_FALLBACK=$NASWATCH_FALLBACK"

cat > /etc/systemd/system/kv-pool-watchdog.service <<EOF
[Unit]
Description=KV disk cache watermark watchdog (OneCat Studio disk tier)
After=local-fs.target ${mount_unit}
Wants=${mount_unit}

[Service]
Type=simple
ExecStart=/usr/bin/python3 /usr/local/sbin/kv-pool-watchdog.py
Environment=MOUNT=${MOUNT}
Environment=ROOT=${KV_ROOT}
Environment=HIGH_PCT=${HIGH_PCT}
Environment=LOW_PCT=${LOW_PCT}
Environment=HEARTBEAT=${HEARTBEAT}
Environment=SNAP_INTERVAL=${SNAP_INTERVAL}
Environment=LOG=${LOG}
Environment=JLOG=${JLOG}
Environment=STATE_FILE=${STATE_FILE}
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable --now kv-pool-watchdog.service

echo
echo "=== status ==="
systemctl --no-pager --full status kv-pool-watchdog.service 2>&1 | head -12 || true
echo
echo "=== log tail ==="
tail -6 "$LOG" 2>/dev/null || echo "(no log yet)"
echo
echo "=== first report ==="
python3 /usr/local/sbin/kv-pool-watchdog.py --report 2>/dev/null || true
echo
echo "=== doctor (run again any time: sudo python3 /usr/local/sbin/kv-pool-watchdog.py --doctor) ==="
python3 /usr/local/sbin/kv-pool-watchdog.py --doctor 2>/dev/null || true
echo
echo "Installed. Telemetry: $JLOG   Text log: $LOG   State: $STATE_FILE"
\n'

install -m 755 "$SCRIPT_SRC" /usr/local/sbin/kv-pool-watchdog.py

cat > /etc/systemd/system/kv-pool-watchdog.service <<EOF
[Unit]
Description=KV disk cache watermark watchdog (OneCat Studio disk tier)
After=local-fs.target ${mount_unit}
Wants=${mount_unit}

[Service]
Type=simple
ExecStart=/usr/bin/python3 /usr/local/sbin/kv-pool-watchdog.py
Environment=MOUNT=${MOUNT}
Environment=ROOT=${KV_ROOT}
Environment=HIGH_PCT=${HIGH_PCT}
Environment=LOW_PCT=${LOW_PCT}
Environment=HEARTBEAT=${HEARTBEAT}
Environment=SNAP_INTERVAL=${SNAP_INTERVAL}
Environment=LOG=${LOG}
Environment=JLOG=${JLOG}
Environment=STATE_FILE=${STATE_FILE}
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable --now kv-pool-watchdog.service

echo
echo "=== status ==="
systemctl --no-pager --full status kv-pool-watchdog.service 2>&1 | head -12 || true
echo
echo "=== log tail ==="
tail -6 "$LOG" 2>/dev/null || echo "(no log yet)"
echo
echo "=== first report ==="
python3 /usr/local/sbin/kv-pool-watchdog.py --report 2>/dev/null || true
echo
echo "=== doctor (run again any time: sudo python3 /usr/local/sbin/kv-pool-watchdog.py --doctor) ==="
python3 /usr/local/sbin/kv-pool-watchdog.py --doctor 2>/dev/null || true
echo
echo "Installed. Telemetry: $JLOG   Text log: $LOG   State: $STATE_FILE"
