# Tuning guide

How to read the report, what the numbers mean, and which knobs actually move
the needle. All examples are from the reference deployment: OneCat Studio disk
KV tier on a 26 GB Optane PMem RAID-0 array (`/mnt/nvme-kv`), watermarks
80/60.

## 1. Read the report first

```bash
kv-pool-watchdog.py --report
```

Real output from the reference deployment:

```text
=== KV pool watchdog report (2026-12-10T10:57:49+08:00) ===
disk total: 26G
now: 79.6% used=19.8G files=501 (snapshot 2026-12-10T10:53:52+08:00)
refill rate: avg 12.05 GB/h (n=2, max 14.70) -> disk holds ~2 days of writes
evictions: 3 real, 0 dry-run
  #1 2026-12-10T10:19:22+08:00 before=80.4% del=121 freed=5.09G after=59.9% cycle=- rate=- newest_del_age=0.1h buckets={'lt1h': 121, ...}
  #2 2026-12-10T10:55:49+08:00 before=80.0% del=123 freed=5.01G after=59.9% cycle=0.6h rate=8.23 newest_del_age=0.66h buckets={'lt1h': 123, ...}
  #3 2026-12-10T10:57:28+08:00 before=80.4% del=128 freed=5.1G after=59.9% cycle=0.0h rate=185.455 newest_del_age=0.66h buckets={'lt1h': 128, ...}
avg refill cycle: 0.3 h
NOTE cycle<2h: evictions too frequent -> consider raising LOW or widening HIGH-LOW gap
newest-deleted age avg: 0.5 h (cache younger than this was swept at eviction)
deleted age mix: 372/372 files <1h old -> CHURN: young cache swept, CPU tier may be too small
cumulative: evictions=3 deleted=372 freed=15.2G
```

Line by line:

- **`disk total`** — filesystem size the watermark is computed on.
- **`now`** — latest snapshot: level, used, file count.
- **`refill rate`** — average of *positive* snapshot rates, and the naive
  "disk holds ~N days of writes" estimate derived from it. **Treat this line
  with suspicion** — see §2.
- **`evictions: N real, M dry-run`** — pass counts.
- **per-pass lines** — the full history: level before, files/GB deleted, level
  after, refill cycle (`cycle`), burst write rate (`rate`), age of the newest
  deleted file, age-bucket histogram.
- **`avg refill cycle`** — mean seconds between pass ends. This is how long
  the disk takes to refill from `LOW` back to `HIGH`.
- **`NOTE cycle<2h`** — the built-in flag: passes are frequent; see §4 for
  what that advice really trades.
- **`newest-deleted age avg`** — mean age of the *freshest* file each pass
  swept. Small = you are deleting cache that was just written.
- **`deleted age mix` verdict** — if >50% of all deleted files were <1 h old,
  the report says **CHURN**: the tier cannot hold cache long enough for it to
  be reused, so the engine keeps re-writing blocks it just evicted. The
  message "CPU tier may be too small" points at the RAM tier: when host RAM
  can't hold the hot blocks, everything spills to disk and the disk churns.
- **`cumulative`** — lifetime counters from the state file.

## 2. Two rates: snapshot average vs eviction burst

Snapshot rates sample every 5 minutes and mostly catch **idle** windows.
Eviction `write_rate_gb_per_h` measures the **actual refill cycle**. On the
reference deployment the same daemon reported:

| source | value | what it saw |
|---|---|---|
| snapshot avg | 12.05 GB/h | mostly-idle 5-min windows |
| eviction #2 rate | 8.23 GB/h | moderate session, 36-min cycle |
| eviction #3 rate | **185.455 GB/h** | active long-context session, 99-second cycle |

A burst session writes ~3 GB/min. Size everything against the **burst** rate,
not the snapshot average — the "disk holds ~2 days" line is off by ~15× during
active use. If your `--report` shows snapshot avg ≪ eviction rates, your
workload is bursty and the average is meaningless for sizing.

## 3. Watermark math

Each pass frees roughly:

```text
freed_per_pass ≈ (HIGH − LOW)% × denominator
cycle          ≈ freed_per_pass / write_rate
```

Reference deployment: (80−60)% × ~25 GB ≈ 5 GB per pass. At the burst rate of
185 GB/h that is a ~99-second cycle (observed: 99 s). At 8 GB/h it is ~36 min
(observed: 2187 s).

Sizing guidance:

- **Headroom against overshoot.** Under active writes, inotify fires an
  immediate check, so overshoot past `HIGH` is negligible. But if inotify
  degrades (watch limit reached → `WATCH_WARN` in the text log → heartbeat-only
  mode), the gap between checks is `HEARTBEAT × write_rate`: 30 s × 185 GB/h
  ≈ 1.5 GB ≈ 6% of a 26 GB pool. Keep `HIGH` ≤ ~85% so a degraded heartbeat
  can't push the tier to 100% between checks.
- **Don't set `LOW` too close to `HIGH`.** A 1-point gap means a pass frees
  almost nothing, the cycle collapses to seconds, and the daemon spends its
  life deleting. 15–25 points is a sane band.
- **Don't set `HIGH` too low.** Every point of `HIGH` you give up is cache you
  never get to keep. 80% is a good default; 85% is the practical ceiling
  (overshoot headroom, §3 above).

## 4. What the `cycle<2h` advice really trades

The report suggests "raising LOW or widening the HIGH−LOW gap" when cycles are
short. Both **reduce eviction frequency** (more GB freed per pass → longer
cycle → less time deleting), but they also **leave less cache behind** after
each pass, so the next hit on an evicted block pays a re-prefill.

- Longer cycles, less cache retained → fewer deletions, more recomputation.
- Shorter cycles, more cache retained → more deletions, better hit rate.

There is no free lunch here: **watermarks only shape how eviction is paced,
not how much cache fits.** If the pool cannot hold your write volume for a
useful window, no pair of watermarks stops the churn — they only choose
whether you delete often a little or rarely a lot.

## 5. The CHURN verdict — what actually fixes it

`372/372 files <1h old -> CHURN` means every byte the daemon deleted was
written within the last hour: the disk tier is a write-through buffer, not a
cache, for this workload. Real fixes, in order of effectiveness:

1. **More disk-tier capacity** (bigger/faster media). The pool must hold at
   least one eviction cycle's worth of *useful* reuse, not just one cycle of
   writes.
2. **Shrink the pressure source**: shorter effective contexts, smaller
   `--max-model-len`, or fewer concurrent long sessions — less KV written per
   hour.
3. **Bigger RAM tier**: the more hot blocks stay in host RAM, the less spills
   to the disk tier at all.
4. **Accept it, knowingly.** Eviction is safe (the engine recomputes), and the
   RAM tier still absorbs hot blocks. If TTFT stays acceptable and the tier
   never reaches 100%, churn is a performance characteristic, not a fault.
   The watchdog's job in this regime is to keep the tier functional and
   *measure it honestly* — which is exactly what the telemetry is for.

What watermarks **cannot** do: stop churn (§4). What they always do: keep the
tier below `HIGH` so engine cache writes never fail.

## 6. Safe testing workflow

```bash
# preview what a pass would delete, touch nothing
sudo MOUNT=/mnt/nvme-kv ROOT=/mnt/nvme-kv/kv-1cat DRY_RUN=1 \
  python3 /usr/local/sbin/kv-pool-watchdog.py --once

# single real check pass (for cron-style or manual use)
sudo python3 /usr/local/sbin/kv-pool-watchdog.py --once

# full summary of all recorded telemetry
python3 /usr/local/sbin/kv-pool-watchdog.py --report
```

`DRY_RUN=1 --once` records a `dry: true` eviction line (visible in `--report`
as `(dry)`) without deleting anything — use it after any watermark change to
sanity-check the new cutoff before letting the daemon run.

## 7. Reference deployment baseline (2026-12-10)

| metric | value |
|---|---|
| pool | 26 GB Optane PMem RAID-0, `/mnt/nvme-kv` |
| watermarks | HIGH 80 / LOW 60 |
| idle write rate | ~0–8 GB/h |
| burst write rate | ~185 GB/h (active long-context session) |
| freed per pass | ~5 GB (~125 files) |
| observed cycles | 99 s (peak burst) … 36 min (moderate) |
| deleted age mix | 100% <1 h → CHURN regime |
| pass duration | 0.05–0.06 s |

In this regime the tier behaves as a write-through buffer; see §5 item 4.

> Note (2026-12-15): the table above was measured on the original 2-disk 26 GB
> pool. The deployment now runs 4 disks (53.6 GB usable, RAID-0) on the same
> workload. Pool-wide write volume from the watchdog's eviction telemetry
> averaged ~870 GB/day over four days of real use (peak ~1.9 TB in a day, quiet
> days ~16 GB), i.e. ~220 GB/day per disk at the average and ~480 GB/day per
> disk on a burst day once split across the four devices.
