# 1cat-kv-tiering

A complete, portable **KV-cache tiering system for OneCat Studio (vLLM)**:
GPU VRAM → host RAM → spare disk (Optane / NVMe / SATA / HDD), with a
watermark watchdog, structured telemetry, and one-shot portability scripts.

[中文文档](README.zh.md)

> **Experimental (v0.3.0-exp, pre-release): KV reuse patch set.**
> The stock disk tier is write-only — it wrote 1187 GB in 24.7 h and read back
> 40 GB. `patches/` contains the vLLM changes we run to fix that (write
> admission, Mamba state cascade, a pin list for the evictor) plus the numbers
> behind them: [docs/experimental-kv-reuse.md](docs/experimental-kv-reuse.md).
> Latest measurement (v12, 96 min of live traffic): **10.6 % of external-tier
> lookups hit**, 3.2 % of prompt tokens served from the tiers, disk writes down
> from ~48 GB/h to 10 GB/h (≈8.4 years of Optane endurance instead of 1.7).
> It is **not** a supported release — it patches vLLM internals and only fits
> the build it was cut against. The rest of this README describes the stable
> toolkit (pool setup, watchdog, verification), which is unchanged.

## The problem

OneCat Studio's engine caches KV blocks in three tiers: **GPU VRAM → host RAM
→ disk**. VRAM is tiny and RAM is precious; a spare disk is usually free.
Without a disk tier, every repeated or long-context prompt pays full prefill
again. With a disk tier that nobody supervises, one busy session can fill the
tier in minutes and stall cache writes.

This toolkit gives you the whole loop in one place: **build the pool → wire
the tiers → keep it healthy → prove it works.**

## Measured results

Reference deployment: Qwen4-35B-A3B-NVFP4 on 4×V100, disk tier on a 4×16 GB
Intel Optane PMem RAID-0 (53.6 GB usable), 32 GiB RAM tier:

| | cold (prefill) | warm (cached) |
|---|---|---|
| TTFT | ~1.1 s | ~0.35 s |
| cached tokens | 0% | ~98.7% |

Recomputing prefill is orders of magnitude more expensive than loading the
same blocks from disk. That is the entire point.

## The system

```
 prompt ──▶ prefix match ──▶ tier 1: GPU VRAM   (fastest, smallest)
                          ──▶ tier 2: host RAM   (--kv-offloading-size, native)
                          ──▶ tier 3: disk       (TieringOffloadingSpec, fs root_dir)
                                    │
                          kv-pool-watchdog: watermark eviction + telemetry
```

Evicted blocks are simply recomputed — **eviction can never break
correctness**, it only costs a re-prefill. Full design:
[docs/architecture.md](docs/architecture.md).

## Components

| file | role |
|---|---|
| `setup-kv-pool.sh` | build the disk tier: RAID-0/1 or single device → ext4 (`relatime,nofail`) → fstab → mdadm persistence → cache root. Refuses root-chain devices, asks for `YES` |
| `configure-kv-tiering.py` | idempotently set the engine profile's three KV flags (RAM tier + disk tier), with backup, schema validation, `--list`, `--restore`, `--dry-run` |
| `kv-pool-watchdog.py` | dependency-free daemon: inotify + heartbeat, evict LRU blocks at 80% → 60%, JSONL telemetry, `--report` churn analysis, `--doctor` full-chain self-diagnosis, optional pool-health push (`NASWATCH_URL`) |
| `install.sh` / `uninstall.sh` | watchdog systemd service install/removal (env knobs: `MOUNT`, `KV_ROOT`, `HIGH_PCT`, `LOW_PCT`, ...) |
| `verify-kv-tier.py` | cold-vs-warm TTFT + cached-token measurement with PASS/PARTIAL/FAIL verdict |
| `patches/` | **experimental**: vLLM tiering patches (write admission, state cascade, pin list) + diffs + `apply-patches.sh` |
| `tools/kv-reuse-audit.py` | **experimental**: how much of the KV cache is actually reused (by_source split, external hits, disk read/write, pin list) |
| `docs/` | [architecture](docs/architecture.md) · [porting](docs/porting.md) · [tuning](docs/tuning.md) · [telemetry](docs/telemetry.md) · **[experimental KV reuse](docs/experimental-kv-reuse.md)** |

## Quickstart — port it to your machine in five commands

```bash
# 1. build the pool (RAID-0 by default; RAID_LEVEL=1 to mirror; MOUNT=... to move)
sudo DEVICES=/dev/nvme1n1 ./setup-kv-pool.sh

# 2. wire the engine profile to RAM + disk tiers
sudo python3 configure-kv-tiering.py --list
sudo python3 configure-kv-tiering.py --profile-id <ID> --size-gib 32

# 3. restart the engine (1Cat Studio UI), then check the log for
#    "Creating v1 connector with name: OffloadingConnector"

# 4. install the watchdog
sudo ./install.sh

# 5. prove the tiers work
python3 verify-kv-tier.py
```

Requirements: Linux + systemd, Python 3.8+ (stdlib only), OneCat Studio with a
runtime that accepts the `--kv-offloading-*` flags. **Any disk works** — Optane
is ideal, plain SSDs are fine, HDDs are usable (smaller gains). Details and
troubleshooting: [docs/porting.md](docs/porting.md).

## Safety notes

* `setup-kv-pool.sh` **wipes the devices you name** (typed confirmation, and
  it refuses anything on the root filesystem chain). The pool holds only cache.
* `configure-kv-tiering.py` backs up the profile record before every write and
  validates against the product schema; `--restore` rolls back.
* The watchdog deletes only cache blocks; the engine recomputes what it loses.
* The watchdog never fails silently — but logging is not alerting. A missing KV
  root puts it in monitor-only mode with a loud WARN (eviction resumes
  automatically when the directory appears), a full disk with nothing evictable
  gets an explicit warning, and `--doctor` verifies the whole chain (mount →
  root → engine `root_dir` → service → eviction history) with a PASS/FAIL
  verdict. If the *mount itself* is gone the watchdog exits `FATAL` and systemd
  restarts it every 5 s — nothing tells you unless you point `NASWATCH_URL` at a
  monitoring endpoint (see [docs/telemetry.md](docs/telemetry.md)).
* `nofail` in fstab keeps the machine booting when the pool fails to mount —
  which also means the mountpoint quietly degrades to an empty directory on the
  root filesystem and the engine keeps writing KV blocks there. Guard against
  it: see [docs/porting.md](docs/porting.md) → "Hardening against a silent mount
  failure".
* No credentials. No network calls unless you set `NASWATCH_URL` — then only
  pool health is POSTed, to the endpoint you name.

## License

MIT — see [LICENSE](LICENSE).
