# Architecture — the three-tier KV cache

This toolkit turns a spare disk (Optane PMem, NVMe SSD, or even a HDD array)
into the **disk tier** of OneCat Studio's KV cache, and keeps it healthy.

```
            ┌────────────────────────────────────────────────┐
            │                 vLLM engine                    │
 prompt ──▶ │  prefix matching ──▶ KV blocks load or recompute│
            └───────┬───────────────┬───────────────┬────────┘
              tier 1│         tier 2│         tier 3│
            ┌───────▼──────┐ ┌──────▼───────┐ ┌─────▼──────────────┐
            │ GPU VRAM     │ │ host RAM     │ │ disk (fs tier)     │
            │ gpu cache    │ │ --kv-offload-│ │ TieringOffloadingSpec│
            │ (fastest,    │ │   ing-size   │ │ fs root_dir=...    │
            │  smallest)   │ │  (native)    │ │ (biggest, slowest) │
            └──────────────┘ └──────────────┘ └────────┬───────────┘
                                              ┌────────▼───────────┐
                                              │ kv-pool-watchdog   │
                                              │ watermark eviction │
                                              │ + JSONL telemetry  │
                                              └────────────────────┘
```

## Why a disk tier matters

Time-to-first-token (TTFT) is dominated by **prefill**: the engine computes KV
blocks for the whole prompt before emitting the first token. For a repeated or
long prompt, that work is wasted if the blocks are gone.

On the reference deployment (Qwen4-35B-A3B-NVFP4 on 4×V100, disk tier on a
4×16 GB Optane PMem RAID-0, 53.6 GB usable), serving a repeated long-context
prompt:

| | cold (prefill) | warm (cached) |
|---|---|---|
| TTFT | ~1.1 s | ~0.35 s |
| cached tokens | 0% | ~98.7% |

Recomputing a 2k-token prefill takes far longer than reading its block files
from Optane-class media. The disk tier converts "recompute" into "load".

## How the tiers are configured

The engine's tiers come from **one profile configuration** (set by
`configure-kv-tiering.py` in the 1Cat Studio database):

| flag | tier | meaning |
|---|---|---|
| *(implicit)* | 1 — VRAM | vLLM GPU cache; sized by `--gpu-memory-utilization` and model weights |
| `--kv-offloading-size <GiB>` | 2 — host RAM | native offload pool, pinned in RAM |
| `--kv-offloading-backend native` | 2 | backend that owns the RAM pool |
| `--kv-transfer-config <JSON>` | 3 — disk | `TieringOffloadingSpec` + `secondary_tiers: [{type: fs, root_dir}]` |

The JSON transfer config also carries `kv_load_failure_policy: "recompute"`:
if a block cannot be loaded (evicted, torn, corrupt), the engine recomputes it
instead of failing the request. **Eviction can never break correctness** — it
only costs a re-prefill.

## Block layout on disk

The fs tier writes content-addressed block files:

```
<kv-root>/<model-hash>_r<rank>/<3-hex>/<NN>_g0/<40-hex>.bin
```

* blocks are large (tens of MiB each), so throughput matters more than IOPS;
* directories are sharded by hash to avoid huge single directories;
* `relatime` (not `noatime`) must be set on the filesystem — the watchdog
  evicts by `atime`, and `noatime` freezes it, making every block look cold.

## The watchdog's role

The disk tier is finite. Without supervision, one busy session with a long
context can fill a small array in minutes, after which cache writes stall.

`kv-pool-watchdog.py` (installed by `install.sh` as a systemd service):

* watches the cache root with inotify (plus a heartbeat fallback);
* at the **high watermark** (default 80% usage) deletes least-recently-used
  blocks by `atime` until the **low watermark** (default 60%);
* records one JSON line per event to `/var/log/kv-pool-watchdog.jsonl`
  (snapshot / eviction / startup) — see [telemetry.md](telemetry.md);
* `--report` summarizes refill rate, eviction history, and a churn verdict.

## Sizing guidance

| knob | rule of thumb |
|---|---|
| RAM tier (`--size-gib`) | start at 25–50% of free host RAM; the engine + model weights + OS need the rest |
| disk tier | ≥ 2–4× the RAM tier, so evicted blocks survive long enough to be reused |
| watermarks | 80/60 default; raise HIGH_PCT if eviction churns blocks that are reused within minutes (check `--report` churn verdict) |

## References

* [tuning.md](tuning.md) — watermark, interval, and RAM-tier tuning
* [telemetry.md](telemetry.md) — JSONL event schema
* [porting.md](porting.md) — installing this stack on another machine
