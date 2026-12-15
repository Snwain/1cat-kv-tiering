# Telemetry schema (JSONL)

Every record is one JSON line in `$JLOG` (default `/var/log/kv-pool-watchdog.jsonl`),
written atomically per event. All examples below are **real records** from the
reference deployment.

Common fields on every record:

| field | type | meaning |
|---|---|---|
| `ts` | string | ISO-8601 with timezone, second precision, local time |
| `event` | string | `startup` \| `snapshot` \| `eviction` |

## `startup` — emitted once per service start

Echoes the effective configuration so you can always tell what a running
daemon was told to do.

```json
{"ts": "2026-12-10T10:18:26+08:00", "event": "startup", "mount": "/mnt/nvme-kv", "root": "/mnt/nvme-kv/kv-1cat", "high": 80.0, "low": 60.0, "dry": false, "heartbeat_s": 30.0, "snap_interval_s": 300.0, "pid": 134771}
```

| field | meaning |
|---|---|
| `mount`, `root` | watched filesystem and evicted cache root |
| `high`, `low` | watermarks in % |
| `dry` | `true` when `DRY_RUN=1` (preview only) |
| `heartbeat_s`, `snap_interval_s` | fallback check interval, snapshot interval |
| `pid` | daemon process id |

## `snapshot` — every `SNAP_INTERVAL` seconds (default 300)

A periodic heartbeat of the water level, plus refill-rate estimation.

```json
{"ts": "2026-12-10T10:48:52+08:00", "event": "snapshot", "pct": 79.63, "used_gb": 19.8, "files": 501, "rate_gb_per_h": 0.0, "gb_to_high": 0.09, "eta_high_h": null, "hours_since_last_evict": 0.49, "growth_since_last_evict_gb": 4.9}
```

| field | meaning |
|---|---|
| `pct` | usage %, computed as `used / (used + available)` — the fill of the space that is actually usable (excludes filesystem-reserved blocks). Can differ slightly from `df` output for this reason |
| `used_gb` | used bytes on the filesystem (GiB) |
| `files` | count of regular files under `ROOT` |
| `rate_gb_per_h` | refill rate since the previous snapshot. `null` on the first snapshot; can be **negative** if an eviction ran between snapshots |
| `gb_to_high` | GiB of headroom until `HIGH_PCT` |
| `eta_high_h` | hours until `HIGH_PCT` at the current rate; `null` when rate ≤ 0.001 GB/h (idle) |
| `hours_since_last_evict` | time since the last eviction pass finished |
| `growth_since_last_evict_gb` | GiB written since the last eviction pass |

> ⚠️ Snapshot rate **underestimates bursts**: snapshots sample every 5 minutes
> and mostly catch idle windows. The `write_rate_gb_per_h` field on `eviction`
> records (measured over the actual refill cycle) is the honest burst number.
> See `tuning.md`.

## `eviction` — one per eviction pass

Two shapes: a real pass (`dry: false`) and a preview pass (`dry: true`).

Real pass (reference deployment, burst window):

```json
{"ts": "2026-12-10T10:57:28+08:00", "event": "eviction", "reason": "event", "dry": false, "before_pct": 80.4, "before_used_gb": 20.0, "before_files": 510, "candidate_gb": 19.76, "cutoff_files": 128, "deleted": 128, "freed_gb": 5.1, "after_pct": 59.9, "after_used_gb": 14.9, "del_oldest_age_h": 0.69, "del_newest_age_h": 0.66, "del_age_buckets": {"lt1h": 128, "1to6h": 0, "6to24h": 0, "gt24h": 0}, "cycle_s_since_last_evict": 99, "write_rate_gb_per_h": 185.455, "duration_s": 0.06, "cum_evictions": 3, "cum_deleted": 372, "cum_freed_gb": 15.2}
```

| field | meaning |
|---|---|
| `reason` | what triggered the pass: `startup` \| `event` (inotify) \| `heartbeat` \| `once` (CLI `--once`) |
| `dry` | `true` = preview only, nothing deleted |
| `before_pct`, `before_used_gb`, `before_files` | water level and file count when the pass started |
| `candidate_gb` | total GiB of all cache files found |
| `cutoff_files` | how many oldest-atime files the simulation says to delete (`would_delete` in dry runs) |
| `deleted`, `freed_gb` | actually deleted count and GiB (real passes only) |
| `after_pct`, `after_used_gb` | water level after the pass (real passes; dry runs report `would_after_pct`) |
| `del_oldest_age_h`, `del_newest_age_h` | age (hours, by `atime`) of the oldest / newest deleted file. The **newest** age is the churn signal: if it is small, you are sweeping cache that was just written |
| `del_age_buckets` | count of deleted files per age band: `lt1h`, `1to6h`, `6to24h`, `gt24h` |
| `cycle_s_since_last_evict` | seconds since the previous pass **ended**. `null` on the first pass, and not computed when the gap is ≤ 60 s (rate would be meaningless) |
| `write_rate_gb_per_h` | `growth / cycle` over that window — the burst write rate. `null` when cycle is unknown or ≤ 60 s |
| `duration_s` | wall-clock time the pass took (walk + delete) |
| `cum_evictions`, `cum_deleted`, `cum_freed_gb` | cumulative counters, persisted in the state file |

Dry-run passes carry the same shape with `would_delete` / `would_free_gb` /
`would_after_pct` instead of `deleted` / `freed_gb` / `after_pct`, and no
`cum_*` fields.

A pass that finds no candidates records `deleted: 0, freed_gb: 0` plus
`note: "no_candidates"`.

## State file (`$STATE_FILE`)

Persisted between restarts so cumulative counters and cycle bookkeeping survive
service reloads:

```json
{
  "last_snap": {"ts": 1733796832.5, "used_gb": 19.8, "pct": 79.6},
  "last_evict_end": {"ts": 1733797048.1, "used_gb": 14.9, "pct": 59.9},
  "cum_evictions": 3,
  "cum_deleted": 372,
  "cum_freed_gb": 15.2
}
```

(`ts` values are epoch seconds.)

## Text log (`$LOG`) — continuity lines

The legacy human-readable log keeps the original `PASS_*` lines alongside the
JSONL: `STARTUP`, `WATCH_ADDED dirs=N`, `PASS_START`, `PASS_COLLECT`,
`PASS_END`, `DRY_RUN` samples, `EVICT_ERR`, `INOTIFY_ERR`, `WATCH_WARN`,
`FATAL`. Useful when the JSONL is unavailable (e.g. disk full elsewhere).

## Consuming the telemetry

```bash
# last 5 evictions, one line each
jq -c 'select(.event=="eviction") | {ts, before_pct, deleted, freed_gb, cycle_s_since_last_evict, write_rate_gb_per_h, del_newest_age_h}' \
  /var/log/kv-pool-watchdog.jsonl | tail -5

# all dry-run previews
jq -c 'select(.event=="eviction" and .dry)' /var/log/kv-pool-watchdog.jsonl

# churn signal over time: newest-deleted age per pass
jq -r 'select(.event=="eviction" and (.dry|not)) | "\(.ts) newest_del_age=\(.del_newest_age_h)h cycle=\(.cycle_s_since_last_evict)s"' \
  /var/log/kv-pool-watchdog.jsonl
```

Or just run the built-in analyzer: `kv-pool-watchdog.py --report`
(see `tuning.md`).

## Optional: pool-health push (`NASWATCH_URL`)

Off by default. Set `NASWATCH_URL` (one or more comma-separated base URLs, e.g.
`http://monitor.example:8790`) and every check pass POSTs a small JSON record
to `<base>/api/ingest/kvpool`:

```json
{
  "ts": 1797262448, "mounted": true, "mount": "/mnt/nvme-kv",
  "md_state": "md127:active", "host": "gpu-box",
  "pct": 12.3, "used_gb": 6.44, "total_gb": 52.5,
  "disks": [{"dev": "nvme0n1", "controller": "nvme0", "temp_c": 29.9,
             "serial": "…", "model": "INTEL MEMPEK1J016GA", "size_gb": 13.4}]
}
```

* when the mount is missing the same record is sent with `"mounted": false`
  (and no `pct`), right before the watchdog exits `FATAL` — that is the one
  worth alerting on;
* `md_state` is the condensed `/proc/mdstat` state (`md127:active`, …);
* `disks` is a per-disk temperature/serial list read from `/sys/class/hwmon` +
  `/sys/block` (no smartctl needed);
* delivery is best-effort: a failure is logged at most once per 30 min and never
  blocks eviction. `NASWATCH_FALLBACK` takes extra base URLs to try.
