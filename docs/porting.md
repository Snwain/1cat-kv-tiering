# Porting guide — one-shot install on another machine

Everything this repo automates, in the order you run it. Target: any Linux
host running OneCat Studio (vLLM engine) with at least one spare disk.

## Requirements

* Linux + systemd, Python 3.8+ (stdlib only — no pip packages anywhere)
* OneCat Studio installed, with the vLLM engine able to accept
  `--kv-offloading-size` / `--kv-offloading-backend` / `--kv-transfer-config`
  (if the engine log says `Runtime does not support ...`, your runtime build
  predates these flags)
* root for the pool setup and watchdog install
* at least one spare block device (see hardware notes below)

## Hardware notes

**Any disk works.** The disk tier holds pure cache; loss = recompute, never
data loss.

| media | verdict |
|---|---|
| Intel/Micron Optane PMem or Optane SSD | ideal — low latency, endurance for constant cache churn |
| NVMe SSD | fine; watch TBW if churn is heavy (`kv-pool-watchdog.py --report` shows churn) |
| SATA SSD | fine; block files are tens of MiB, so sequential throughput is what matters |
| HDD (even RAID-0) | usable; expect smaller TTFT gains — random-ish loads get slow |

**RAID-0 is acceptable here** because the array contains only cache data. If a
device dies you lose the tier's contents and pay one re-prefill; you lose no
user data. Use RAID-1 or a single device if you prefer redundancy.

**Endurance:** cache churn writes continuously. Optane absorbs this without
care. For plain SSDs, run `kv-pool-watchdog.py --report` occasionally; if the
churn verdict says blocks are being evicted within minutes of being written,
raise the high watermark or add RAM tier (see [tuning.md](tuning.md)).

## Steps

### 0. Identify your devices

```bash
lsblk -o NAME,SIZE,MODEL,TYPE,MOUNTPOINT
```

Pick devices that are **not** part of your root filesystem or any data you
care about. The setup script refuses devices on the root chain, but double-check.

### 1. Create the KV pool

```bash
sudo DEVICES=/dev/nvme1n1 ./setup-kv-pool.sh              # single device
sudo DEVICES=/dev/nvme1n1 /dev/nvme2n1 ./setup-kv-pool.sh # RAID-0 (default)
sudo DEVICES=/dev/nvme1n1 RAID_LEVEL=1 ./setup-kv-pool.sh # RAID-1 mirror
```

The script wipes the chosen devices (it asks you to type `YES`), creates the
array, formats ext4 with `relatime,nofail`, mounts at `/mnt/nvme-kv`, writes
the fstab entry, persists the mdadm config, and creates the cache root owned
by the engine user. Override the mount point with `MOUNT=...`.

> `relatime` is mandatory: the watchdog evicts by access time. With `noatime`
> every block looks cold forever. The script enforces it and warns if it
> detects `noatime` anywhere.

### 2. Point the engine profile at the tiers

```bash
sudo python3 configure-kv-tiering.py --list        # find your profile id
sudo python3 configure-kv-tiering.py --profile-id <ID> --size-gib 32
```

This idempotently sets the three KV flags on the profile (RAM tier 32 GiB +
disk tier at `/mnt/nvme-kv/kv-1cat`), backs up the old record first, and
validates the result against the product's own schema when importable.
`--restore <backup.json>` rolls back.

### 3. Restart the engine and confirm

Restart the engine from the 1Cat Studio UI (or its inference-load API). The
profile identity hash includes `extra_args`, so the restart always picks the
new configuration up. In the engine log look for:

```
Creating v1 connector with name: OffloadingConnector
Creating offloading spec with name: TieringOffloadingSpec
```

If you see `Runtime does not support ...`, your runtime build lacks the flags
— update OneCat Studio or remove the flags (`configure-kv-tiering.py --restore`).

### 4. Install the watchdog

```bash
sudo ./install.sh
# or with custom paths/watermarks:
sudo MOUNT=/data/kv KV_ROOT=/data/kv/kv-1cat HIGH_PCT=85 LOW_PCT=65 ./install.sh
```

### 5. Verify the tiers actually work

```bash
python3 verify-kv-tier.py            # cold vs warm TTFT + cached-token ratio
```

Expect a large TTFT drop and a high cached ratio on the warm run. The script
prints a PASS / PARTIAL / FAIL verdict with the exact things to check when it
fails.

## Sizing cheat-sheet

| thing | value |
|---|---|
| RAM tier | 25–50% of free host RAM to start |
| disk tier | ≥ 2–4× the RAM tier |
| watermarks | 80/60 default; adjust per [tuning.md](tuning.md) |

## Troubleshooting

| symptom | check |
|---|---|
| verify script 401 | `ONECAT_API_KEY` env or `--api-key` (the Studio proxy usually injects it) |
| verify FAIL, 0% cached | engine restarted? connector/spec lines in log? `--kv-root` mounted and writable by engine user? |
| engine won't start after config | `configure-kv-tiering.py --restore <backup>` and inspect |
| watchdog FATAL at startup | mount missing — `findmnt /mnt/nvme-kv`; fstab entry written by setup script uses UUID + nofail. A *missing KV root directory* no longer kills the watchdog — it stays monitor-only and resumes eviction the moment the directory appears. |
| disk full but nothing gets deleted | run `sudo python3 /usr/local/sbin/kv-pool-watchdog.py --doctor`. It checks mount, KV root, the engine process's `root_dir` vs the watchdog's `ROOT`, service state and eviction history, and prints a verdict with fixes. The classic cause is an engine writing KV to a directory the watchdog does not watch — set `KV_ROOT` (or the `ROOT=` unit env) to the engine's `root_dir` and reinstall. The log also gets an explicit `WARN ... MONITOR-ONLY` / no-candidates warning (with the mount's top-level listing) instead of failing silently. |
| blocks never evicted | filesystem mounted `noatime` — remount with `relatime` |
| churn verdict: evicting <1 h old blocks | raise HIGH_PCT or grow the RAM tier ([tuning.md](tuning.md)) |
| mount silently gone, KV landing on the root filesystem | `findmnt /mnt/nvme-kv` shows `/` — see "Hardening against a silent mount failure" below |
| watchdog `FATAL` every 5 s in the log | pool not mounted: `mdadm --detail /dev/mdX`, `journalctl -u mnt-nvme\\x2dkv.mount` |

## Hardening against a silent mount failure

`setup-kv-pool.sh` writes the fstab entry with `nofail`, so a dead pool never
blocks boot. The flip side is a failure mode worth knowing about:

* if the array/filesystem does not come up (a member disk dropped, a PCIe
  address changed after adding hardware, a controller reset), the mountpoint
  stays an empty directory **on the root filesystem**;
* the engine only sees a path — it writes KV blocks there, and nothing inside
  the engine notices that the "disk tier" is now eating the system disk;
* the watchdog exits with `FATAL` and systemd restarts it every 5 s, so the only
  trace is a line in `$LOG` every few seconds.

Measured on the reference deployment: one hour and fourteen minutes in that
state wrote 59 GB of KV blocks onto the root filesystem.

Checks and mitigations:

* watch the mount, not just the process — `findmnt /mnt/nvme-kv` must show the
  array device, not the root filesystem;
* set `NASWATCH_URL` so the watchdog POSTs `{mounted, md_state, ...}` to your
  monitoring endpoint and alert when `mounted` goes false (see
  [telemetry.md](telemetry.md));
* the mount unit is loud when it fails: `journalctl -u mnt-nvme\\x2dkv.mount`
  shows `Dependency failed for mnt-nvme-kv.mount` when a member is missing;
* if the pool lives on passthrough (vfio) devices inside a VM, pin those PCI
  addresses by **device serial**, not by slot: adding or removing any PCIe
  device can shift every bus number, and the VM then boots with the wrong disks
  attached;
* do not let the host auto-assemble an array made of disks you pass through:
  add `ARRAY <ignore> UUID=<array uuid>` to `/etc/mdadm/mdadm.conf` **and
  rebuild the initramfs** (`update-initramfs -u`) — assembly happens there.

## Uninstall

```bash
sudo ./uninstall.sh        # removes watchdog service + script; logs kept
```

The pool itself (fstab entry, array, filesystem) is left in place — it is
general-purpose storage. Remove it manually with `mdadm --stop` + fstab edit if
you want the devices back.
