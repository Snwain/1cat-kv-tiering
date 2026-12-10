#!/usr/bin/env bash
# setup-kv-pool.sh — create the disk KV tier filesystem for 1Cat / vLLM.
#
# Builds a dedicated filesystem on spare Optane / NVMe / SSD / HDD devices
# (optionally RAID-0 or RAID-1 via mdadm), mounts it persistently via fstab,
# and creates the cache root that the 1Cat disk KV tier writes into.
#
# Usage (as root):
#   sudo DEVICES="/dev/nvme0n1 /dev/nvme1n1" RAID_LEVEL=0 ./setup-kv-pool.sh
#   sudo DEVICES="/dev/sdb" RAID_LEVEL=none ./setup-kv-pool.sh
#
# Env knobs:
#   DEVICES       (required) space-separated block devices to consume.
#                 ALL DATA ON THEM IS DESTROYED (wipefs + mkfs).
#   RAID_LEVEL    0 | 1 | none   (default 0; "none" = single device, no mdadm)
#   MOUNT         mount point                       (default /mnt/nvme-kv)
#   KV_ROOT_NAME  cache subdir created under MOUNT  (default kv-1cat)
#   FS_LABEL      filesystem label                  (default kv-pool)
#   MD_DEV        md device name for RAID levels    (default /dev/md0)
#   ENGINE_USER   chown target: the user that runs 1Cat Studio (default onecat)
#   FORCE=1       skip the interactive "yes" confirmation
#
# Mount options are fixed to:
#   defaults,relatime,nofail,x-systemd.device-timeout=10s 0 2
# `relatime` is REQUIRED: the bundled kv-pool-watchdog evicts blocks by atime.
# With `noatime` the kernel freezes atime and the watchdog would delete hot
# blocks it believes are cold. `nofail` + device-timeout keep boot healthy if
# the pool is ever removed.
set -euo pipefail

DEVICES="${DEVICES:-}"
RAID_LEVEL="${RAID_LEVEL:-0}"
MOUNT="${MOUNT:-/mnt/nvme-kv}"
KV_ROOT_NAME="${KV_ROOT_NAME:-kv-1cat}"
FS_LABEL="${FS_LABEL:-kv-pool}"
MD_DEV="${MD_DEV:-/dev/md0}"
ENGINE_USER="${ENGINE_USER:-onecat}"
FORCE="${FORCE:-0}"

die() { echo "ERROR: $*" >&2; exit 1; }
warn() { echo "WARN: $*" >&2; }

[[ $EUID -eq 0 ]] || die "run as root (sudo ./setup-kv-pool.sh)"
[[ -n "$DEVICES" ]] || die "DEVICES is required, e.g. DEVICES=\"/dev/nvme0n1 /dev/nvme1n1\""

# --- collect + validate devices -------------------------------------------
read -r -a DEVS <<< "$DEVICES"
[[ ${#DEVS[@]} -ge 1 ]] || die "no devices parsed from DEVICES"

if [[ "$RAID_LEVEL" == "none" ]]; then
  [[ ${#DEVS[@]} -eq 1 ]] || die "RAID_LEVEL=none needs exactly one device (got ${#DEVS[@]})"
else
  [[ "$RAID_LEVEL" =~ ^[01]$ ]] || die "RAID_LEVEL must be 0, 1 or none (got '$RAID_LEVEL')"
  [[ ${#DEVS[@]} -ge 2 ]] || die "RAID_LEVEL=$RAID_LEVEL needs at least two devices"
fi

# never touch a device that backs the running system
root_src="$(findmnt -n -o SOURCE / 2>/dev/null || echo /)"
root_chain=""
src="$root_src"
while [[ "$src" == /dev/* ]]; do
  root_chain="$root_chain $(basename "$src")"
  parent="$(lsblk -no PKNAME "$src" 2>/dev/null | head -1 | xargs || true)"
  if [[ -z "$parent" || "$parent" == "$(basename "$src")" ]]; then break; fi
  src="/dev/$parent"
done
for d in "${DEVS[@]}"; do
  [[ -b "$d" ]] || die "$d is not a block device"
  name="$(basename "$d")"
  if [[ " $root_chain " == *" $name "* ]]; then
    die "$d is part of the root filesystem chain (root is $root_src) — refusing"
  fi
  # refuse if the device itself or any partition is mounted somewhere
  if lsblk -r -n -o NAME,MOUNTPOINT "$d" 2>/dev/null | awk '$2 != "" {found=1} END {exit !found}'; then
    mounted="$(lsblk -r -n -o NAME,MOUNTPOINT "$d" 2>/dev/null | awk '$2 != "" {printf "%s@%s ", $1, $2}')"
    die "$d has mounted partitions ($mounted) — unmount them first or pick different devices"
  fi
done

# --- show what will be destroyed, confirm ----------------------------------
echo "Devices to consume (ALL DATA WILL BE DESTROYED):"
total_bytes=0
for d in "${DEVS[@]}"; do
  sz=$(blockdev --getsize64 "$d" 2>/dev/null || echo 0)
  sig=$(blkid -o value -s TYPE "$d" 2>/dev/null || true)
  model=$(lsblk -d -o MODEL "$d" 2>/dev/null | tail -1 | xargs || true)
  printf '  %-16s %6s GiB  %-10s %s\n' "$d" "$((sz / 1024 / 1024 / 1024))" "${sig:--}" "$model"
  total_bytes=$((total_bytes + sz))
done
if [[ "$RAID_LEVEL" == "0" ]]; then
  echo "  -> RAID-0 stripe: capacity ~ sum, NO redundancy (fine: this is pure cache)"
elif [[ "$RAID_LEVEL" == "1" ]]; then
  echo "  -> RAID-1 mirror: capacity = smallest device"
else
  echo "  -> single device, no mdadm"
fi
echo "  -> mount: $MOUNT (ext4, label $FS_LABEL, relatime,nofail)"
echo "  -> cache root: $MOUNT/$KV_ROOT_NAME (chown $ENGINE_USER)"

if [[ "$FORCE" != "1" ]]; then
  printf 'Type YES to continue: '
  read -r ans
  [[ "$ans" == "YES" ]] || die "aborted by user"
fi

# --- tear down anything in the way -----------------------------------------
if mountpoint -q "$MOUNT" 2>/dev/null; then
  umount "$MOUNT" || die "could not unmount $MOUNT"
fi
if [[ "$RAID_LEVEL" != "none" ]]; then
  if [[ -e "$MD_DEV" ]]; then
    if mdadm --detail "$MD_DEV" >/dev/null 2>&1; then
      warn "$MD_DEV already exists as an md array — stopping it"
      mdadm --stop "$MD_DEV" || die "could not stop $MD_DEV"
      sleep 1
    else
      die "$MD_DEV exists but is not an md array — pick another MD_DEV"
    fi
  fi
fi

for d in "${DEVS[@]}"; do
  wipefs -a "$d" >/dev/null
done

# --- build the pool ---------------------------------------------------------
if [[ "$RAID_LEVEL" == "none" ]]; then
  target="${DEVS[0]}"
else
  command -v mdadm >/dev/null 2>&1 || die "mdadm not found — install it (apt install mdadm / dnf install mdadm) or use RAID_LEVEL=none"
  mdadm --create "$MD_DEV" --level="$RAID_LEVEL" --raid-devices="${#DEVS[@]}" "${DEVS[@]}" --run
  udevadm settle 2>/dev/null || sleep 3
  target="$MD_DEV"
fi

mkfs.ext4 -F -L "$FS_LABEL" "$target" >/dev/null

# --- persistent mount -------------------------------------------------------
uuid=$(blkid -s UUID -o value "$target")
[[ -n "$uuid" ]] || die "could not read UUID of $target"
cp -a /etc/fstab "/etc/fstab.bak-kvpool-$(date +%Y%m%d%H%M%S)"
awk -v m="$MOUNT" '$2 != m' /etc/fstab > /etc/fstab.kvpool.tmp
cat /etc/fstab.kvpool.tmp > /etc/fstab   # preserve inode/permissions
rm -f /etc/fstab.kvpool.tmp
echo "UUID=$uuid $MOUNT ext4 defaults,relatime,nofail,x-systemd.device-timeout=10s 0 2" >> /etc/fstab

mkdir -p "$MOUNT"
mount "$MOUNT" || die "mount $MOUNT failed — check the fstab line and dmesg"

mkdir -p "$MOUNT/$KV_ROOT_NAME"
chmod 755 "$MOUNT/$KV_ROOT_NAME"
if id "$ENGINE_USER" >/dev/null 2>&1; then
  chown "$ENGINE_USER:$ENGINE_USER" "$MOUNT" "$MOUNT/$KV_ROOT_NAME"
else
  warn "user '$ENGINE_USER' not found — set ENGINE_USER=<the user running 1Cat Studio> or chown manually"
fi

# --- RAID boot persistence --------------------------------------------------
if [[ "$RAID_LEVEL" != "none" ]]; then
  if [[ -f /etc/mdadm/mdadm.conf ]]; then
    cp -a /etc/mdadm/mdadm.conf "/etc/mdadm/mdadm.conf.bak-kvpool-$(date +%Y%m%d%H%M%S)"
  fi
  mdadm --detail --scan > /etc/mdadm/mdadm.conf
  if command -v update-initramfs >/dev/null 2>&1; then
    update-initramfs -u >/dev/null
  elif command -v dracut >/dev/null 2>&1; then
    dracut -f >/dev/null 2>&1 || warn "dracut failed — assemble the array manually if it does not appear after reboot"
  else
    warn "neither update-initramfs nor dracut found — verify the array assembles at boot"
  fi
fi

# --- verify -----------------------------------------------------------------
echo
echo "=== verification ==="
findmnt -no SOURCE,FSTYPE,OPTIONS,TARGET "$MOUNT" || true
df -h "$MOUNT" | tail -1
ls -ld "$MOUNT" "$MOUNT/$KV_ROOT_NAME"
if grep -q "relatime" /proc/mounts && mountpoint -q "$MOUNT"; then
  opts="$(findmnt -n -o OPTIONS "$MOUNT")"
  [[ "$opts" == *noatime* ]] && warn "mount options contain noatime — atime-based eviction will not work; fix the fstab line"
else
  grep "$MOUNT" /proc/mounts || warn "$MOUNT not in /proc/mounts"
fi
if [[ "$RAID_LEVEL" != "none" ]]; then
  mdadm --detail "$MD_DEV" 2>/dev/null | sed -n '1,8p' || true
fi
cap_gib=$(( $(df -B1 --output=avail "$MOUNT" | tail -1) / 1024 / 1024 / 1024 ))
echo
echo "Pool ready: $MOUNT (${cap_gib} GiB usable)."
echo "Next: configure the engine tiers, e.g."
echo "  sudo python3 configure-kv-tiering.py --list          # find your profile id"
echo "  sudo python3 configure-kv-tiering.py --profile-id <ID> --size-gib 32 --kv-root $MOUNT/$KV_ROOT_NAME"
echo "Then restart the engine and run: python3 verify-kv-tier.py"
