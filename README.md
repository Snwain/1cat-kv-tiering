# onecat-kv-watchdog

A tiny, dependency-free daemon that keeps **OneCat Studio's disk KV-cache tier**
inside watermarks — plus structured telemetry so you can actually tune it.

[中文文档](README.zh.md)

## The problem

OneCat Studio caches KV blocks in three tiers: **GPU VRAM → host RAM → disk**.
On a host where the disk tier sits on fast-but-small media (e.g. a 2×16 GB Intel
Optane PMem RAID-0 array), one busy session with a long context can refill the
disk in **minutes**. Left unsupervised, the tier fills to 100% and the engine
starts stalling or erroring on cache writes.

On the reference deployment (Qwen4-35B-A3B-NVFP4, 4×V100), the disk tier cut
time-to-first-token from ~1.1 s to ~0.35 s with ~98.7% cached tokens. Keeping
that tier healthy is the whole point of this watchdog.

## What it does

`kv-pool-watchdog.py` watches the disk-tier directory. When usage crosses a
**high watermark** (default **80%**), it deletes the least-recently-used cache
blocks (by `atime`) until usage drops to a **low watermark** (default **60%**).

- **Event-driven** — an `inotify` watch on the cache tree fires an immediate
  check on every create/move/delete; a 30 s heartbeat is the fallback.
- **Eviction is safe** — these are pure cache blocks. The engine transparently
  recomputes anything evicted: you lose a re-prefill, never correctness.
- **Dry-run mode** — `DRY_RUN=1` previews exactly what would be deleted and
  touches nothing.
- **Zero dependencies** — Python 3 standard library only (`ctypes` for inotify,
  no pip packages). Works on any Python 3.8+.

## Telemetry

Every action is recorded as one JSON line in `/var/log/kv-pool-watchdog.jsonl`:

| event | when | what you learn |
|---|---|---|
| `startup` | service start | config echo, pid |
| `snapshot` | every 5 min | usage %, used GB, file count, refill rate (GB/h), ETA back to the high watermark |
| `eviction` | each eviction pass | before/after level, deleted count & GB, **age profile of the deleted files**, refill cycle since the last eviction, write rate, cumulative counters |

Summarize everything with:

```bash
kv-pool-watchdog.py --report
```

It prints the current level, average refill rate, full eviction history, the
average refill cycle, and a **churn verdict** — i.e. whether you are sweeping
cache that was written less than an hour ago (see [docs/tuning.md](docs/tuning.md)).

Full field-by-field schema: [docs/telemetry.md](docs/telemetry.md).

## Install

OneCat Studio defaults (disk tier at `/mnt/nvme-kv`, cache root
`/mnt/nvme-kv/kv-1cat`):

```bash
sudo ./install.sh
```

Override via environment variables:

```bash
sudo MOUNT=/data/kv KV_ROOT=/data/kv/kv-1cat HIGH_PCT=85 LOW_PCT=65 ./install.sh
```

Requirements: root, Python 3.8+, systemd, and OneCat Studio already configured
to use the watched directory as its disk KV tier.

`uninstall.sh` removes the service and script; logs and telemetry are kept.

## Configuration

| env | default | meaning |
|---|---|---|
| `MOUNT` | `/mnt/nvme-kv` | filesystem to watch (watermark is computed on this fs) |
| `ROOT` | `$MOUNT/kv-1cat` | cache root that gets evicted from |
| `HIGH_PCT` | `80` | usage % that triggers an eviction pass |
| `LOW_PCT` | `60` | usage % an eviction pass stops at |
| `HEARTBEAT` | `30` | fallback check interval, seconds |
| `SNAP_INTERVAL` | `300` | snapshot record interval, seconds |
| `DRY_RUN` | `0` | `1` = preview only, never delete |
| `LOG` | `/var/log/kv-pool-watchdog.log` | legacy human-readable text log |
| `JLOG` | `/var/log/kv-pool-watchdog.jsonl` | structured telemetry (JSONL) |
| `STATE_FILE` | `/var/lib/kv-pool-watchdog-state.json` | cumulative counters + refill-cycle bookkeeping |

CLI flags: `--once` (single check pass, for testing) and `--report`
(analyze the JSONL and print an optimization summary).

## How eviction picks victims

1. Walk `ROOT`, collect every regular file with its `atime` and size.
2. Sort oldest-`atime` first.
3. Walk the sorted list, accumulating freed bytes, and stop as soon as the
   *simulated* usage (using a constant denominator, so deleted bytes that move
   from "used" to "available" are counted correctly) reaches `LOW_PCT`.
4. Delete in that order, re-checking the live water level every 25 files so it
   never over-deletes. Empty directories are pruned afterward.

## License

MIT — see [LICENSE](LICENSE).
