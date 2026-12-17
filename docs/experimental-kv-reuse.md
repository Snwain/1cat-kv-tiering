# Experimental: making the disk tier actually reuse KV

> **Status: experimental / pre-release (v0.2.0-exp).** These are patches to
> vLLM's tiering offload manager, cut against the OneCat Studio runtime
> \`mirror-1.6.1-cu128-d9e3736deb23\`. They are not upstream, not a release, and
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
   (\`mamba_state_slots_reference_tokens\`) turns that into 54.
4. **\`_lookup()\` has a one-vote veto** — if any KV group finds 0 hit blocks,
   the whole lookup is discarded, so a full-attention hit + Mamba miss costs
   everything.
5. **The evictor is FIFO, not LRU** — it sorts by \`atime\`, and the mount is
   \`relatime\`, so atime never updates.

After the patch set (measured 15 minutes after a restart, with live traffic):
**17.8 % of external-tier lookups hit** (378,880 / 2,130,655 tokens), hit depth
growing 37,888 → 98,304 tokens in six successful lookups, and the RAM tier's
Mamba state slots went 12 → 54.

---

## Why the disk tier was write-only

Reference numbers, 24.7 h of production traffic on the stock engine
(961 requests, mixed 2–4 concurrent agent sessions, prompts 80k–165k):

| metric | value |
|---|---|
| \`prompt_tokens_total\` | 94.59 M |
| — \`local_cache_hit\` (GPU prefix cache) | 71.03 M (75.1 %) |
| — \`local_compute\` (recomputed) | 19.12 M (20.2 %) |
| — \`external_kv_transfer\` (RAM + disk tiers) | 4.44 M (4.7 %) |
| \`external_prefix_cache_queries\` / \`hits\` | 23.01 M / 4.41 M (19.2 %) |
| \`kv_offload_total_bytes\` GPU→CPU | 858.5 GB |
| \`kv_offload_total_bytes\` CPU→GPU | 217.5 GB |
| disk \`sectors_written\` | **1187 GB** (~48 GB/h) |
| disk \`sectors_read\` | **40.4 GB** (3.4 % of writes) |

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
\`TieringOffloadingManager.complete_store()\` cascades every stored block to
*every* secondary tier:

\`\`\`python
for tier in self.secondary_tiers:
    primary_blocks_spec = self.primary_tier.prepare_read(keys, req_context)
    ...
    tier.submit_store(job_metadata)
\`\`\`

There is no admission control and no per-tier eviction policy (the
\`TieringOffloadingSpec\` only exposes \`cpu_bytes_to_use\`, \`block_size\`,
\`eviction_policy\` and \`secondary_tiers\`). Result: ~48 GB/h written for ~50 s
of saved prefill a day.

**2. Mamba boundary states were never cascaded.**
In \`align\` mode a hybrid model can only resume a prefix at a block that has a
recurrent state. \`prefix_cache_retention_interval=0\` means a request keeps only
its replay boundary, its extension boundary and the shared-prefix junction —
2–3 states per request. Those state pages go through a separate path
(\`boundary_state_offloads\` → \`prepare_store\`), and the admission gate we added
in step 1 stops exactly that path: the disk got attention blocks, never the
states, and a prefix match without the state is a miss. That is why the first
"write only what was reused" version scored *worse* than stock.

**3. Only 12 state slots in the host tier.**
The RAM tier's state slot count comes from
\`mamba_state_slots_reference_tokens\` (default: \`max_model_len\` = 196608):

\`\`\`
Grouped CPU offload pool: 669 token slots, 12 state slots per Mamba group
  ... state reference tokens=196608
\`\`\`

12 slots = 4 requests × 3 states — zero headroom. Setting the knob to 32768
gives 54 slots (18 requests × 3 states) at the cost of 112 token slots
(669 → 557):

\`\`\`
Grouped CPU offload pool: 557 token slots, 54 state slots per Mamba group
  ... state reference tokens=32768
\`\`\`

**4. \`_lookup()\` has a one-vote veto.**
\`OffloadingConnectorScheduler._lookup()\` asks every KV group in turn and then:

\`\`\`python
if num_hit_blocks == 0:
    return 0        # the whole lookup is discarded
\`\`\`

Group 0 (full attention) can hit 40 blocks while the Mamba groups hit 0 (their
state was evicted), and the answer is 0 external tokens. Our logs show this
happening 21–27 times per hour: \`KV_LOOKUP_VETO ... why=group_zero\`. The
same veto fires when the hit is smaller than one block
(\`why=maxhit_lt_block\`) or when the new hit tokens are
(\`why=newhit_lt_block\`).

**5. The evictor is FIFO, not LRU.**
\`kv-pool-watchdog.py\` sorts candidates by \`st_atime\`, but the pool is mounted
\`relatime\` — atime is only updated when it is older than mtime or older than
24 h. A scan of the pool found 23 of 1127 files with \`atime > mtime\`. So
"least recently used" was really "oldest written", and the state files (written
once, read rarely) were the first thing to go.

## What the patches do

| file | change |
|---|---|
| \`v1/kv_offload/tiering/manager.py\` | write admission + state cascade + pin list |
| \`v1/kv_offload/tiering/spec.py\` | pass \`group_idx\` into each per-group manager |
| \`v1/kv_offload/tiering/fs/manager.py\` | \`touch()\` → \`os.utime\` (throttled) |
| \`.../offloading/scheduler.py\` | logging only (\`KV_LOOKUP*\`, \`KV_BSTATE*\`) |
| \`kv-pool-watchdog.py\` (v2) | pin-aware eviction + keep N state files per group |

### A. Write admission (fix for #1)

\`complete_store()\` only cascades blocks that were **hit** in the primary (RAM)
tier. \`lookup()\` records the key in \`_hot_hits\` (counted per hit); once the
count reaches \`VLLM_KV_TIER_ADMIT_HITS\` (default 1) the key is queued in
\`_pending_cascade\` and \`take_events()\` flushes a \`submit_store\` for it.
\`VLLM_KV_TIER_ADMIT_HITS=0\` restores the stock unconditional cascade — a
one-variable rollback.

### B. State cascade (fix for #2)

Blocks whose KV group index is \`>= VLLM_KV_TIER_STATE_GROUP_MIN\` (default 1 —
i.e. every Mamba/GDN group, since group 0 is full attention) **bypass** the
admission gate and are always written to the secondary tier. State pages are
small next to attention blocks in aggregate (see [sizing](#sizing-it-to-your-machine))
and without them the attention blocks on disk are worthless.

### C. Pin list (fix for #5)

The manager publishes a keep-list that the watchdog honours:

* one point of **decaying score** per hit by a *distinct request*:
  \`score = score * 0.5 ** (dt / half_life) + 1\` (\`half_life\` = 24 h)
* a block hit within \`VLLM_KV_TIER_PIN_GRACE_S\` (2 h) is kept
  **unconditionally** — no budget involved;
* everything else is ranked by score and kept until
  \`VLLM_KV_TIER_PIN_BUDGET_GB\` (15 GiB) is spent, **whole equal-score groups
  at a time** so a prefix chain is never split;
* a key with no hit for \`VLLM_KV_TIER_PIN_MAX_AGE_S\` (3 days) is dropped;
* the file is \`_kv_pin_g{N}.txt\` per KV group (see "one file per group"
  below), rewritten every \`VLLM_KV_TIER_PIN_INTERVAL_S\` (300 s) via
  \`tmp + os.replace\`, and the hit statistics survive restarts in
  \`_kv_hitstat_g{N}.json\`.

Why decayed score instead of "hits in the last 24 h": a hard window has a
cliff. A system-prompt chain used 20× yesterday and 0× today would drop to
zero and be evicted, even though it is exactly the long-lived shared prefix you
want to keep. With a 24 h half-life the ordering is
12 h/1 hit = 3.4, daily/1 hit = 2, every 2 days = 1.3, 20×/day = 29, 3 days
silent = 0.125. The only hard deadline is the 3-day drop.

### D. \`touch()\` (fix for #5, other half)

\`fs/manager.py\` now implements \`touch()\`: on a hit, \`os.utime()\` the block
file (throttled to one call per block per \`VLLM_KV_TIER_TOUCH_INTERVAL_S\`,
default 300 s). The watchdog's atime sort becomes a real LRU again, and
\`KEEP_STATE\` (default 24 state files per Mamba group, oldest-atime first) stops
the evictor from eating the states that make the chain valid.

### E. One pin file per KV group

The offload pool is partitioned per KV group, so a single process runs **five**
\`TieringOffloadingManager\` instances. All five used to write the same
\`_kv_pin.txt\` — the last writer won, and a group with no hits would erase the
list. \`spec.py\` now passes \`group_idx\` and each manager writes its own file;
the watchdog merges every \`_kv_pin*.txt\`.

## Sizing it to your machine

### Step 1 — read your own numbers from the engine log

At startup the engine prints everything you need:

\`\`\`
Grouped CPU offload pool: 557 token slots, 54 state slots per Mamba group;
  per-worker token page 12255232 B, state page 32505856 B (4 Mamba groups),
  budget 8589934592 B per worker, retention=0, state reference tokens=32768
\`\`\`

and, with the patch set installed:

\`\`\`
KV_LOOKUP_GROUPS cfg=[(0, 1024, None), (2, 1024, 1), (3, 1024, 1), (4, 1024, 1), (5, 1024, 1)]
  align=1024 eagle_shift=1024 lookup_groups=(0, 2, 3, 4, 5)
\`\`\`

\`sliding_window_size_in_blocks = None\` is the full-attention group; \`1\` means a
Mamba/GDN group (it depends on a single state). \`align\` is the Mamba block
alignment and \`eagle_shift\` is the MTP state shift (one block).

### Step 2 — the RAM tier math

\`\`\`
budget_per_worker = kv_offloading_size / TP

bytes_per_worker(n) = n * token_page + state_slots(n) * state_page
state_slots(n)      = min(n, ceil(n / blocks_per_request) * states_per_request)
blocks_per_request  = ceil(mamba_state_slots_reference_tokens / block_size)
states_per_request  = 2   (+1 shared-prefix junction)
\`\`\`

The engine solves this for the largest \`n\` that fits. Our numbers, 32 GiB
total / TP 4 → 8 GiB per worker, \`token_page\` 12,255,232 B, \`state_page\`
32,505,856 B:

| \`mamba_state_slots_reference_tokens\` | \`blocks_per_request\` | token slots | state slots / group |
|---|---|---|---|
| 196608 (default = max_model_len) | 192 | 669 | 12 |
| 32768 | 32 | 557 | 54 |

Set it in the profile's \`--kv-transfer-config\` → \`kv_connector_extra_config\`,
next to \`spec_name\` / \`secondary_tiers\`:

\`\`\`json
{"kv_connector_extra_config": {
   "spec_name": "TieringOffloadingSpec",
   "secondary_tiers": [{"type": "fs", "root_dir": "/mnt/nvme-kv/kv-1cat"}],
   "mamba_state_slots_reference_tokens": 32768}}
\`\`\`

Rule of thumb: \`state slots ≈ 3 × (token slots / (ref/block_size))\`. Lowering
the reference buys state slots with token slots (12→54 cost us 112 token slots,
−17 %). Do it when your sessions are 2–4 concurrent and each one wants its own
boundary; do **not** set it below ~2× your typical prompt.

### Step 3 — the disk tier math

Per block on disk (our model, TP=4, block 1024 tokens):

\`\`\`
attention block  = token_page * TP = 12,255,232 * 4 = 49,020,928 B  (~48 KB/token)
boundary state   = sum of the state-group pages = 3*41,943,040 + 4,194,304 = 130,023,424 B
a chain of K blocks = K * 49,020,928 + 130,023,424
\`\`\`

So a 43-block shared prefix = 2.1 GB of attention blocks + 0.13 GB of state
= **~2.2 GB**, and a 15 GiB pin budget holds **~6 such chains**.

Pick the knobs from your own revisit distribution, not from ours:

* \`VLLM_KV_TIER_PIN_GRACE_S\` = your p90–p95 revisit interval. Ours (1752
  requests): p50 31 s, p75 165 s, p90 1104 s, p95 6073 s; ≤2 h covers 95.3 %,
  ≤6 h covers 97.3 %. 6 h would have eaten 43 GB of a 53 GB pool, so we took
  2 h.
* \`VLLM_KV_TIER_PIN_BUDGET_GB\` ≤ 1/3 of the pool. The rest is the rotation
  area; if you pin too much the rotation area thrashes and every write is
  wasted.
* \`KEEP_STATE\` (watchdog) = at least the number of concurrent sessions × 3
  states; 24 per group is comfortable.

**Small pool (≤ 20 GB)?** Pin budget 5 GiB, grace 1 h, and accept that you can
only hold 1–2 chains. **Large pool (≥ 200 GB)?** You can raise the pin budget to
a third and the grace window to your p99; the math is the same.

### Step 4 — our worked example (the reference deployment)

| layer | size | what it holds |
|---|---|---|
| GPU KV cache | 5.94 GiB / worker, 508,637 tokens (496 blocks) | 4 agents × ~127k tokens |
| RAM tier (\`--kv-offloading-size 32\`) | 8 GiB / worker → 557 token slots + 54 state slots / group | ~18 request boundaries |
| disk tier | 4×13.4 GiB Optane PMem RAID-0 = 53.6 GiB ext4 (\`relatime,nofail\`) | ~1100 attention blocks = ~1 % of a day's traffic |
| watchdog | \`HIGH_PCT=92\`, \`LOW_PCT=80\`, \`KEEP_STATE=24\`, \`STATE_GROUP_MIN=1\` | evicts 6–7 GB per pass |

Engine: \`gpu_memory_utilization 0.95\`, \`max_model_len 196608\`,
\`max_num_seqs 4\`, \`max_num_batched_tokens 8192\`, \`block_size 1024\`,
\`mamba_cache_mode=align\`, \`prefix_cache_retention_interval=0\`,
speculative MTP 4 tokens.

## Measured results

All numbers are from the \`kv-reuse-audit\` tool (\`tools/kv-reuse-audit.py\`),
which reads the engine's \`/metrics\` and \`/proc/diskstats\`.

### Iterations (same machine, same traffic)

| build | writes to disk | external tier share of prompt tokens |
|---|---|---|
| stock | ~48 GB/h | 4.7 % (disk ≈ 0.9 %, RAM ≈ 3.8 %) |
| A only (write admission) | 24 GB/h | 1.1 % (all RAM; disk reads ≈ 0) |
| A + "hot chain" admission (rejected) | 73 GB/h | 0 % |
| A + B (state cascade) | ~17 GB/h | 0.47 % |
| **A + B + C + D (this release)** | not yet measured over a long window | **see below** |

The "hot chain" variant is not shipped: it marked a whole 120-block chain as hot
after a single hit and then rewrote it every time it was evicted (30 GB hot set
against a 53 GB pool → rewrite every ~20 min). It is the reason the admission
rule is "the block was hit", not "the chain was touched".

### After the patch set — 15 minutes of live traffic

| metric | value |
|---|---|
| \`external_prefix_cache_queries\` / \`hits\` | 2,130,655 / **378,880 = 17.8 %** |
| \`external_kv_transfer\` / \`prompt_tokens_total\` | 378,880 / 6.82 M = 5.6 % |
| successful lookups | 6, hit depth 37,888 → 45,056 → 45,056 → 64,512 → 88,064 → **98,304** |
| lookups vetoed | 49 (\`group_zero\` 21, \`maxhit_lt_block\` 28) |
| pin list | 275 blocks on group 0 (≈13.5 GB) + 2 state entries per Mamba group |
| watchdog | \`pin_kept\` 265 → 327, still evicts 141–210 files / 6.4 GB per pass to 80 % |
| TTFT (122 requests) | p50 2.5 s, p90 10.6 s, max 61.2 s |

For comparison, the same engine 24 h earlier (stock): external 4.7 % of prompt
tokens, TTFT p90 19.5 s with 32 requests over 20 s in a 4-hour window.

**Read this honestly:** 15 minutes is not a steady-state measurement, and the
traffic was a few long agent sessions that kept coming back to the same prefix
— the best case for the pin list. The depth progression (37k → 98k tokens) is
the meaningful part: the tier now *deepens* as the chain gets reused, instead
of returning 0.

### The mechanism that makes it work: "one miss buys one hit"

On a miss the connector still sets \`request.shared_prefix_boundary\` to the
deepest full-attention hit (even a vetoed lookup returns "not None"). The next
request with the same prefix therefore stores a Mamba boundary state at that
junction, and the *following* lookup can hit there. This is why the numbers
lag: the first request of a session teaches the tier where the junction is.

## What can still go wrong

* **It is a patch to vLLM internals.** Line numbers, signatures and even the
  existence of \`_lookup\` / \`complete_store\` change between builds. Check the
  md5s, and re-port from \`patches/diffs/\` if they differ.
* **The write-admission gate can still write a lot** if your hit pattern is
  dense (every block hit → every block written). The pin list is what bounds
  the pool; the admission gate only removes the "written once, never read"
  traffic.
* **Pinning can starve the rotation area.** If \`PIN_BUDGET_GB\` is too large
  the unpinned part of the pool becomes smaller than the working set, and you
  are back to thrashing. Keep it ≤ 1/3 of the pool.
* **State slots are the real ceiling.** 54 slots / 4 groups is 18 concurrent
  request boundaries. More concurrency → more \`group_zero\` vetoes, and the fix
  is a smaller \`mamba_state_slots_reference_tokens\` (at the cost of token
  slots), not more patches.
* **\`touch()\` writes atime on every hit** (throttled to one \`utime\` per block
  per 300 s). On a busy pool that is a few hundred syscalls per minute — fine,
  but it is a write to the filesystem metadata.
* **Restart forgets nothing but the counters.** The pin list and hit stats
  survive a restart; \`/metrics\` counters do not, so measure deltas.
* **We only tested this on a hybrid Mamba model.** For a dense (full-attention
  only) model the state cascade is a no-op (\`VLLM_KV_TIER_STATE_GROUP_MIN\`
  never matches) and the admission + pin list still apply, but we have not
  measured that case.
* **We have not run it for weeks.** The longest run so far is hours. Treat the
  numbers above as a first result, not a benchmark.

## How to apply and roll back

\`\`\`bash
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
\`\`\`

Roll back: \`sudo ./patches/apply-patches.sh --vllm <path> --restore\`, restart the
engine, restore the old watchdog (or set \`KEEP_STATE=0\` and remove
\`VLLM_KV_TIER_PIN_FILE\`).

Set \`VLLM_KV_TIER_ADMIT_HITS=0\` for a code-free rollback of the admission gate
(stock cascade, patched logging stays).

---

*All measurements: 2026-12-15 → 2026-12-17, one machine. Numbers were taken
from the engine's own Prometheus counters, \`/proc/diskstats\` and the
\`/var/lib/onecat-studio-data/onecat.db\` request log.*
