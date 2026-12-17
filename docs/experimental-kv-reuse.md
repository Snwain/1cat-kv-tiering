# Experimental: making the disk tier actually reuse KV

> **Status: experimental / pre-release (v0.3.0-exp).** These are patches to
> vLLM's tiering offload manager, cut against the OneCat Studio runtime
> `mirror-1.6.1-cu128-d9e3736deb23`. They are not upstream, not a release, and
> not a supported configuration. Read [What can still go wrong](#what-can-still-go-wrong)
> before you run them on anything you care about.

Everything below is measured on one machine: 4×V100-SXM2 16 GB (TP=4),
Qwen4-35B-A3B-NVFP4 (a hybrid model: 1 full-attention KV group + 4 Mamba/GDN
groups), 32 GiB RAM tier, 53.6 GiB Optane PMem RAID-0 disk tier. Your Optane
and RAM will be a different size — [Sizing it to your machine](#sizing-it-to-your-machine)
is written for that case.

---

## TL;DR

The stock disk tier was **write-only**: in 24.7 h it wrote 1187 GB to disk and
read back 40 GB (3.4%), and the disk tier contributed about **0.9 % of prompt
tokens** — roughly 50 seconds of prefill a day. The reason is not the hardware.
It is five specific behaviours in vLLM's tiering manager, all of which this
patch set changes:

1. **No write admission** — every block stored to the RAM tier is cascaded to
   every secondary tier, unconditionally.
2. **Mamba boundary states were never cascaded** — so the disk had attention
   blocks and no states, and a prefix match on a hybrid model is impossible
   without the state.
3. **The host tier only had 12 Mamba state slots** — one config knob
   (`mamba_state_slots_reference_tokens`) turns that into 54.
4. **`_lookup()` has a one-vote veto** — if any KV group finds 0 hit blocks,
   the whole lookup is discarded, so a full-attention hit + Mamba miss costs
   everything.
5. **The evictor is FIFO, not LRU** — it sorts by `atime`, and the mount is
   `relatime`, so atime never updates.

After twelve iterations (v12, 96 minutes of live traffic on the reference
machine): **10.6 % of external-tier lookups hit** (214,016 / 2,017,991 tokens)
= **3.2 % of all prompt tokens**, hit depth 65,536–80,896 tokens per lookup,
and the disk write rate fell from ~48 GB/h (stock) to **10 GB/h** — roughly
**8.4 years** of write endurance on the 4-disk Optane pool instead of 1.7.
The RAM tier's Mamba state slots went 12 → 54.

Twelve builds were needed to get there, and the ones that scored 0 % are the
most instructive. The whole table is in [Measured results](#measured-results).

---

## Why the disk tier was write-only

Reference numbers, 24.7 h of production traffic on the stock engine
(961 requests, mixed 2–4 concurrent agent sessions, prompts 80k–165k):

| metric | value |
|---|---|
| `prompt_tokens_total` | 94.59 M |
| — `local_cache_hit` (GPU prefix cache) | 71.03 M (75.1 %) |
| — `local_compute` (recomputed) | 19.12 M (20.2 %) |
| — `external_kv_transfer` (RAM + disk tiers) | 4.44 M (4.7 %) |
| `external_prefix_cache_queries` / `hits` | 23.01 M / 4.41 M (19.2 %) |
| `kv_offload_total_bytes` GPU→CPU | 858.5 GB |
| `kv_offload_total_bytes` CPU→GPU | 217.5 GB |
| disk `sectors_written` | **1187 GB** (~48 GB/h) |
| disk `sectors_read` | **40.4 GB** (3.4 % of writes) |

Splitting the 4.7 % external hit by tier: the RAM tier accounts for ~3.8 % of
prompt tokens, the disk tier for ~0.9 % (~840k tokens ≈ 50 s of prefill at the
measured 16,383 tok/s). The whole day's prefill is 1167 s, so the disk tier was
worth **~4 % of a 19-minute prefill budget** — while burning 1187 GB of writes.

The disk tier is also *small* relative to the traffic: 53.6 GiB holds ~1100
attention blocks, and the engine stores ~90k blocks/day. A disk tier that keeps
"the most recent traffic" therefore keeps about **1 % of a day** — the chain you
need is gone long before the session comes back. So the disk tier has to keep
the *reused* subset, not the recent one. That is the whole design.

## The five root causes

**1. No write admission.**
`TieringOffloadingManager.complete_store()` cascades every stored block to
*every* secondary tier:

```python
for tier in self.secondary_tiers:
    primary_blocks_spec = self.primary_tier.prepare_read(keys, req_context)
    ...
    tier.submit_store(job_metadata)
```

There is no admission control and no per-tier eviction policy (the
`TieringOffloadingSpec` only exposes `cpu_bytes_to_use`, `block_size`,
`eviction_policy` and `secondary_tiers`). Result: ~48 GB/h written for ~50 s
of saved prefill a day.

**2. Mamba boundary states were never cascaded.**
In `align` mode a hybrid model can only resume a prefix at a block that has a
recurrent state. `prefix_cache_retention_interval=0` means a request keeps only
its replay boundary, its extension boundary and the shared-prefix junction —
2–3 states per request. Those state pages go through a separate path
(`boundary_state_offloads` → `prepare_store`), and the admission gate we added
in step 1 stops exactly that path: the disk got attention blocks, never the
states, and a prefix match without the state is a miss. That is why the first
"write only what was reused" version scored *worse* than stock.

**3. Only 12 state slots in the host tier.**
The RAM tier's state slot count comes from
`mamba_state_slots_reference_tokens` (default: `max_model_len` = 196608):

```
Grouped CPU offload pool: 669 token slots, 12 state slots per Mamba group
  ... state reference tokens=196608
```

12 slots = 4 requests × 3 states — zero headroom. Setting the knob to 32768
gives 54 slots (18 requests × 3 states) at the cost of 112 token slots
(669 → 557):

```
Grouped CPU offload pool: 557 token slots, 54 state slots per Mamba group
  ... state reference tokens=32768
```

**4. `_lookup()` has a one-vote veto.**
`OffloadingConnectorScheduler._lookup()` asks every KV group in turn and then:

```python
if num_hit_blocks == 0:
    return 0        # the whole lookup is discarded
```

Group 0 (full attention) can hit 40 blocks while the Mamba groups hit 0 (their
state was evicted), and the answer is 0 external tokens. Our logs show this
happening 21–27 times per hour: `KV_LOOKUP_VETO ... why=group_zero`. The
same veto fires when the hit is smaller than one block
(`why=maxhit_lt_block`) or when the new hit tokens are
(`why=newhit_lt_block`).

**5. The evictor is FIFO, not LRU.**
`kv-pool-watchdog.py` sorts candidates by `st_atime`, but the pool is mounted
`relatime` — atime is only updated when it is older than mtime or older than
24 h. A scan of the pool found 23 of 1127 files with `atime > mtime`. So
"least recently used" was really "oldest written", and the state files (written
once, read rarely) were the first thing to go.

## What the patches do

| file | change |
|---|---|
| `v1/kv_offload/tiering/manager.py` | write admission + state cascade + pin list |
| `v1/kv_offload/tiering/spec.py` | pass `group_idx` into each per-group manager |
| `v1/kv_offload/tiering/fs/manager.py` | `touch()` → `os.utime` (throttled) |
| `.../offloading/scheduler.py` | logging only (`KV_LOOKUP*`, `KV_BSTATE*`) |
| `kv-pool-watchdog.py` (v2) | pin-aware eviction + keep N state files per group |

### A. Write admission (fix for #1)

`complete_store()` only cascades blocks that were **hit** in the primary (RAM)
tier. `lookup()` records the key in `_hot_hits` (counted per hit); once the
count reaches `VLLM_KV_TIER_ADMIT_HITS` (default 1) the key is queued in
`_pending_cascade` and `take_events()` flushes a `submit_store` for it.
`VLLM_KV_TIER_ADMIT_HITS=0` restores the stock unconditional cascade — a
one-variable rollback.

### B. State cascade (fix for #2)

Blocks whose KV group index is `>= VLLM_KV_TIER_STATE_GROUP_MIN` (default 1 —
i.e. every Mamba/GDN group, since group 0 is full attention) **bypass** the
admission gate and are always written to the secondary tier. State pages are
small next to attention blocks in aggregate (see [sizing](#sizing-it-to-your-machine))
and without them the attention blocks on disk are worthless.

Since v12 the state groups do **not** keep a keep-list of their own: they copy
group 0's pin file verbatim (`_kv_pin_g2.txt` … `_kv_pin_g5.txt` are line-for-line
copies of `_kv_pin_g0.txt`). A state page is only useful together with the
attention chain it belongs to, and the two are ranked by *different* managers —
ranking them separately is what produced "attention hits 65 blocks, state hits
0" (the v11 row in Measured results). `VLLM_KV_TIER_STATE_HIT_GATE=1` restores
the earlier experiment (write a state page only if a block with the same hash
was hit). It is **off by default** because it deadlocks: a state that is never
written can never be hit, so the gate drops everything.

### C. Pin list (fix for #5)

The manager publishes a keep-list that the watchdog honours:

* one point of **decaying score** per hit by a *distinct request*:
  `score = score * 0.5 ** (dt / half_life) + 1` (`half_life` = 24 h)
* a block becomes a candidate once its decayed score is
  `>= VLLM_KV_TIER_PIN_SCORE_MIN` (default **3.0** — roughly "used once every
  12 hours");
* candidates are grouped **by chain** (the block hashes that were hit together
  by one request; the chain id is a 5th field in the hit statistics) and
  admitted **whole**: chains are ranked by the sum of their scores and taken
  until `VLLM_KV_TIER_PIN_BUDGET_GB` (default **12 GiB**) is spent. A chain
  that does not fit is skipped and the next one is tried — the pool is never
  filled with a half prefix;
* `VLLM_KV_TIER_PIN_GRACE_S` (unconditional "kept if hit within N seconds")
  still exists but defaults to **0**: at 7200 s it pinned 28 GB of the 53 GB
  pool in v6 and the watchdog could no longer evict anything;
* a key with no hit for `VLLM_KV_TIER_PIN_MAX_AGE_S` (3 days) is dropped;
* the file is `_kv_pin_g{N}.txt` per KV group (see "one file per group"
  below), rewritten every `VLLM_KV_TIER_PIN_INTERVAL_S` (300 s) via
  `tmp + os.replace`, and the hit statistics survive restarts in
  `_kv_hitstat_g{N}.json`.

Why decayed score instead of "hits in the last 24 h": a hard window has a
cliff. A system-prompt chain used 20× yesterday and 0× today would drop to
zero and be evicted, even though it is exactly the long-lived shared prefix you
want to keep. With a 24 h half-life the ordering is
12 h/1 hit = 3.4, daily/1 hit = 2, every 2 days = 1.3, 20×/day = 29, 3 days
silent = 0.125. The only hard deadline is the 3-day drop.

### D. `touch()` (fix for #5, other half)

`fs/manager.py` now implements `touch()`: on a hit, `os.utime()` the block
file (throttled to one call per block per `VLLM_KV_TIER_TOUCH_INTERVAL_S`,
default 300 s). The watchdog's atime sort becomes a real LRU again, and
`KEEP_STATE` (default 24 state files per Mamba group, oldest-atime first) stops
the evictor from eating the states that make the chain valid.

### E. One pin file per KV group

The offload pool is partitioned per KV group, so a single process runs **five**
`TieringOffloadingManager` instances. All five used to write the same
`_kv_pin.txt` — the last writer won, and a group with no hits would erase the
list. `spec.py` now passes `group_idx` and each manager writes its own file;
the watchdog merges every `_kv_pin*.txt`.

### F. Chain-aware pinning + state mirror (v12)

Two changes on top of C, both forced by the measurements:

1. **The keep-list is built per chain, not per block.** `on_request_finished()`
   hands the block hashes that were hit during a request to `_record_chain()`,
   which stamps them with one chain id (stored as the 5th element of the hit
   record, so it survives a restart). `_write_pin_list()` then ranks chains by
   the sum of their members' scores and admits them whole. Equal-score blocks
   used to be admitted as a group — which, in the worst case, skipped a whole
   score-3.0 tier and left 4.6 of the 12 GiB budget unused.
2. **The state groups mirror group 0.** `_write_state_pin_list()` copies
   `_kv_pin_g0.txt` line by line into `_kv_pin_g2..g5.txt`. A prefix hit needs
   the attention blocks *and* the boundary state; the state key and the
   attention key share the same block hash but live in different managers with
   different scores, so ranking them separately meant the chain on disk was
   always missing one half.

In the 96 minutes after v12: 360 state pages written (`KV_STATE_CASCADE 360`
= `KV_BSTATE_STORE 360`, previously 0), pin list 230 blocks / 10.5 GiB, and the
state groups finally hit (`grp=2/3/4/5 hit=64`, `grp=5 hit=79`).
## Sizing it to your machine

### Step 1 — read your own numbers from the engine log

At startup the engine prints everything you need:

```
Grouped CPU offload pool: 557 token slots, 54 state slots per Mamba group;
  per-worker token page 12255232 B, state page 32505856 B (4 Mamba groups),
  budget 8589934592 B per worker, retention=0, state reference tokens=32768
```

and, with the patch set installed:

```
KV_LOOKUP_GROUPS cfg=[(0, 1024, None), (2, 1024, 1), (3, 1024, 1), (4, 1024, 1), (5, 1024, 1)]
  align=1024 eagle_shift=1024 lookup_groups=(0, 2, 3, 4, 5)
```

`sliding_window_size_in_blocks = None` is the full-attention group; `1` means a
Mamba/GDN group (it depends on a single state). `align` is the Mamba block
alignment and `eagle_shift` is the MTP state shift (one block).

### Step 2 — the RAM tier math

```
budget_per_worker = kv_offloading_size / TP

bytes_per_worker(n) = n * token_page + state_slots(n) * state_page
state_slots(n)      = min(n, ceil(n / blocks_per_request) * states_per_request)
blocks_per_request  = ceil(mamba_state_slots_reference_tokens / block_size)
states_per_request  = 2   (+1 shared-prefix junction)
```

The engine solves this for the largest `n` that fits. Our numbers, 32 GiB
total / TP 4 → 8 GiB per worker, `token_page` 12,255,232 B, `state_page`
32,505,856 B:

| `mamba_state_slots_reference_tokens` | `blocks_per_request` | token slots | state slots / group |
|---|---|---|---|
| 196608 (default = max_model_len) | 192 | 669 | 12 |
| 32768 | 32 | 557 | 54 |

Set it in the profile's `--kv-transfer-config` → `kv_connector_extra_config`,
next to `spec_name` / `secondary_tiers`:

```json
{"kv_connector_extra_config": {
   "spec_name": "TieringOffloadingSpec",
   "secondary_tiers": [{"type": "fs", "root_dir": "/mnt/nvme-kv/kv-1cat"}],
   "mamba_state_slots_reference_tokens": 32768}}
```

Rule of thumb: `state slots ≈ 3 × (token slots / (ref/block_size))`. Lowering
the reference buys state slots with token slots (12→54 cost us 112 token slots,
−17 %). Do it when your sessions are 2–4 concurrent and each one wants its own
boundary; do **not** set it below ~2× your typical prompt.

### Step 3 — the disk tier math

Per block on disk (our model, TP=4, block 1024 tokens):

```
attention block  = token_page * TP = 12,255,232 * 4 = 49,020,928 B  (~48 KB/token)
boundary state   = sum of the state-group pages = 3*41,943,040 + 4,194,304 = 130,023,424 B
a chain of K blocks = K * 49,020,928 + 130,023,424
```

So a 43-block shared prefix = 2.1 GB of attention blocks + 0.13 GB of state
= **~2.2 GB**, and a 15 GiB pin budget holds **~6 such chains**.

Pick the knobs from your own revisit distribution, not from ours:

* `VLLM_KV_TIER_PIN_GRACE_S` = your p90–p95 revisit interval. Ours (1752
  requests): p50 31 s, p75 165 s, p90 1104 s, p95 6073 s; ≤2 h covers 95.3 %,
  ≤6 h covers 97.3 %. 6 h would have eaten 43 GB of a 53 GB pool, so we took
  2 h.
* `VLLM_KV_TIER_PIN_BUDGET_GB` ≤ 1/3 of the pool. The rest is the rotation
  area; if you pin too much the rotation area thrashes and every write is
  wasted.
* `KEEP_STATE` (watchdog) = at least the number of concurrent sessions × 3
  states; 24 per group is comfortable.

**Small pool (≤ 20 GB)?** Pin budget 5 GiB, grace 1 h, and accept that you can
only hold 1–2 chains. **Large pool (≥ 200 GB)?** You can raise the pin budget to
a third and the grace window to your p99; the math is the same.

### Step 4 — our worked example (the reference deployment)

| layer | size | what it holds |
|---|---|---|
| GPU KV cache | 5.94 GiB / worker, 508,637 tokens (496 blocks) | 4 agents × ~127k tokens |
| RAM tier (`--kv-offloading-size 32`) | 8 GiB / worker → 557 token slots + 54 state slots / group | ~18 request boundaries |
| disk tier | 4×13.4 GiB Optane PMem RAID-0 = 53.6 GiB ext4 (`relatime,nofail`) | ~1100 attention blocks = ~1 % of a day's traffic |
| watchdog | `HIGH_PCT=92`, `LOW_PCT=80`, `KEEP_STATE=24`, `STATE_GROUP_MIN=1` | evicts 6–7 GB per pass |

Engine: `gpu_memory_utilization 0.95`, `max_model_len 196608`,
`max_num_seqs 4`, `max_num_batched_tokens 8192`, `block_size 1024`,
`mamba_cache_mode=align`, `prefix_cache_retention_interval=0`,
speculative MTP 4 tokens.

## Measured results

All numbers are from the `kv-reuse-audit` tool (`tools/kv-reuse-audit.py`),
which reads the engine's `/metrics` and `/proc/diskstats`.

### Iterations (same machine, same traffic)

Twelve builds, one idea each, all measured on the same box. The columns that
travel are the normalised ones: **KB/token** is disk bytes written per prompt
token (independent of traffic), and **window** is how long the pool would hold
*all* the traffic at that rate (43 GB usable ÷ (KB/token × 13.5 M tok/h)).
**Life** is the 182.5 TBW Optane budget ÷ the write rate at the traffic of the
day.

| build | idea | external hit % | writes GB/h | KB/token | window | life | verdict |
|---|---|---|---|---|---|---|---|
| stock | cascade everything, FIFO evict | 19.2 % | 48 | 12.5 | 15 min | 1.7 y | works, eats the disk |
| v2 | write admission (hit → write) | 4.2 % | 24 | ~6 | 0.5 h | 3.5 y | chains break |
| v3 | "hot chain" admission | 0 % | 73 | — | — | 1.1 y | rejected |
| v4 | + unconditional state cascade | 3.9 % | 17 | 2.8 | 1.1 h | 4.9 y | states land, no pin |
| v6 | v4 + pin list (2 h grace, 15 GiB) | 16.5 % | 64 | 4.7 | 0.7 h | 1.3 y | grace pins 28 GB → pool full in 1 h |
| v7 | state write gate (hit → write) | 0 % | 15.3 | 1.9 | 1.6 h | 5.5 y | deadlock |
| v8 | state gate keyed on block hash | 4.4 % | 34.7 | 3.5 | 0.9 h | 2.4 y | gate never fires |
| v9 | no grace, "cross-interval" hits | 0 % | 17.7 | 2.25 | 1.4 h | 4.7 y | threshold below block lifetime |
| v10 | pin by decayed score ≥ 2 | 14.6 % | 63 | 3.0 | 1.1 h | 2.4 y | admission still writes 87 % one-shot blocks |
| v11 | + write admission by score ≥ 3 | 0 % | 0.33 | 0.04 | — | — | writes 0.3 GB/h, hits 0 |
| **v12** | **state mirror + chain pin, state gate off** | **10.6 %** | **10** | **2.1** | **1.5 h** | **8.4 y** | **this release** |

The failures are the useful part:

* **v3** — marking a whole 120-block chain hot after one hit made the engine
  rewrite 30 GB every ~20 minutes (30 GB hot set against a 53 GB pool).
* **v7 / v11** — "only write a state page once it has been hit" is a deadlock:
  an unwritten state can never be hit. Both scored 0 %.
* **v9** — "a hit at least 30 min after the previous one" sounds right, but the
  RAM tier holds ~21 minutes of traffic and the rotation area ~50 minutes, so
  nothing lived long enough to cross the threshold (cross-interval count was 0
  for all 3,504 keys).
* **v10 / v11** — the write-admission gate (score ≥ 3) dropped 364 of 367
  blocks in 25 minutes: 82 % of hits are a session coming back a minute later
  for its own tail, which is not what the disk should be spent on.
* **v6** — the only build that beat v12 on hit rate (16.5 %), and it could not
  stay up: 64 GB/h plus a 2 h unconditional grace window pinned 28 GB of the
  53 GB pool, the watchdog could no longer evict, and it had to be pulled after
  64 minutes.

### After the patch set (v12) — 96 minutes of live traffic

| metric | value |
|---|---|
| `external_prefix_cache_queries` / `hits` | 2,017,991 / **214,016 = 10.61 %** |
| `external_kv_transfer` / `prompt_tokens_total` | 214,016 / 6.61 M = **3.2 %** |
| `local_cache_hit` (GPU prefix cache) | 4.59 M = 69.4 % |
| `local_compute` (recomputed) | 1.80 M = 27.3 % |
| successful lookups | 3 — hit = 65,536 / 67,584 / 80,896 tokens |
| lookups vetoed | 55 (`group_zero` 40, `maxhit_lt_block` 24, `newhit_lt_block` 1) |
| state pages | `KV_STATE_CASCADE` 360 = `KV_BSTATE_STORE` 360 (was 0) |
| pin list | 230 blocks / 10.5 GiB on group 0; groups 2–5 mirror it (230 lines each) |
| disk writes | 10 GB/h (EngineCore `write_bytes` 14.0 GiB / 96 min) |
| disk reads | 381 MB — about 3 Mamba boundary state sets |
| watchdog | `pin_kept` 237, `state_kept` 96, evicts 6.3 GB per pass down to 80 % |
| TTFT (58 requests) | p50 3.8 s, p90 17.6 s, max 27.1 s |

Splitting the 214,016 external tokens: CPU→GPU moved 10.45 GB in 12 transfers
(≈ 214 attention blocks × 49 MB) while the engine read only **381 MB** from
disk. 381 MB ≈ 3 × 130 MB (one boundary state set = 3 × 41.9 MB + 4.2 MB), so
**the attention blocks were still in the 32 GiB RAM tier and the disk supplied
the boundary state**. That is the split v12 was built for — and it is why the
state pages had to be pinned together with the chain.

### What 10 % external reuse is worth over a month

At the traffic we actually see (1,142 requests/day, 120 M prompt tokens/day):

| | per month |
|---|---|
| prompt tokens | 3.6 B |
| served by the external tier (3.24 %) | **117 M tokens** |
| hit requests (71 k tokens each on average) | **~1,640** (54/day, 4.8 % of requests) |
| prefill avoided (at 4,000 tok/s uncached) | **8.1 h** |
| TTFT gain per hit request | **~18 s** (cold 48–66 s → 14 s with a hit) |
| overall cache hit rate | 79.1 % → 82.3 % |
| disk writes | 7.2 TB/month → **~8.4 years** |

If reuse doubles (21 % of external lookups) it becomes 16 h/month and 85.6 %
overall; tripling gives 88.8 %. The remaining 27.3 % of prompt tokens is mostly
the first prompt of a new session, which is not reusable — so ~88–90 % is the
ceiling.

**Read this honestly:** 10.61 % rests on **three** successful lookups in 96
minutes of single-stream traffic. v6 also looked great for 64 minutes and had
to be stopped. Whether v12 holds is only visible after the pool has rotated a
few times (53 GB ÷ 10 GB/h = 5.3 h per pass) and the watchdog has evicted a few
rounds.

### The mechanism that makes it work: "one miss buys one hit"

On a miss the connector still sets `request.shared_prefix_boundary` to the
deepest full-attention hit (even a vetoed lookup returns "not None"). The next
request with the same prefix therefore stores a Mamba boundary state at that
junction, and the *following* lookup can hit there. This is why the numbers
lag: the first request of a session teaches the tier where the junction is.

## What can still go wrong

* **It is a patch to vLLM internals.** Line numbers, signatures and even the
  existence of `_lookup` / `complete_store` change between builds. Check the
  md5s, and re-port from `patches/diffs/` if they differ.
* **The write-admission gate can still write a lot** if your hit pattern is
  dense (every block hit → every block written). The pin list is what bounds
  the pool; the admission gate only removes the "written once, never read"
  traffic.
* **Pinning can starve the rotation area.** If `PIN_BUDGET_GB` is too large
  the unpinned part of the pool becomes smaller than the working set, and you
  are back to thrashing. Keep it ≤ 1/3 of the pool.
* **State slots are the real ceiling.** 54 slots / 4 groups is 18 concurrent
  request boundaries. More concurrency → more `group_zero` vetoes, and the fix
  is a smaller `mamba_state_slots_reference_tokens` (at the cost of token
  slots), not more patches.
* **`touch()` writes atime on every hit** (throttled to one `utime` per block
  per 300 s). On a busy pool that is a few hundred syscalls per minute — fine,
  but it is a write to the filesystem metadata.
* **Restart forgets nothing but the counters.** The pin list and hit stats
  survive a restart; `/metrics` counters do not, so measure deltas.
* **We only tested this on a hybrid Mamba model.** For a dense (full-attention
  only) model the state cascade is a no-op (`VLLM_KV_TIER_STATE_GROUP_MIN`
  never matches) and the admission + pin list still apply, but we have not
  measured that case.
* **We have not run it for weeks.** The longest run so far is hours. Treat the
  numbers above as a first result, not a benchmark.

## How to apply and roll back

```bash
# 1. patch the vllm package the engine loads (backs up to *.bak-exp)
sudo ./patches/apply-patches.sh --vllm <.../site-packages/vllm>

# 2. swap in the pin-aware watchdog
sudo cp kv-pool-watchdog.py /usr/local/sbin/kv-pool-watchdog.py
sudo systemctl restart kv-pool-watchdog

# 3. restart the engine (1Cat Studio: unload → load-model), then
#    check the log for KV_LOOKUP_GROUPS / KV_PIN / KV_ADMIT
grep -a "KV_LOOKUP_GROUPS" /var/lib/onecat-studio-data/logs/engine.log | tail -1

# 4. measure
sudo python3 tools/kv-reuse-audit.py
```

Roll back: `sudo ./patches/apply-patches.sh --vllm <path> --restore`, restart the
engine, restore the old watchdog (or set `KEEP_STATE=0` and remove
`VLLM_KV_TIER_PIN_FILE`).

Set `VLLM_KV_TIER_ADMIT_HITS=0` for a code-free rollback of the admission gate
(stock cascade, patched logging stays).

---

*All measurements: 2026-12-15 → 2026-12-17, one machine. Numbers were taken
from the engine's own Prometheus counters, `/proc/diskstats` and the
`/var/lib/onecat-studio-data/onecat.db` request log.*
