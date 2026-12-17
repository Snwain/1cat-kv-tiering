# patches/ — experimental KV-reuse patch set

These are **whole files**, copied out of a running OneCat Studio deployment
(runtime `mirror-1.6.1-cu128-d9e3736deb23`), plus the unified diffs against the
stock files of that same build. They are the *experimental* half of this
repository: see [docs/experimental-kv-reuse.md](../docs/experimental-kv-reuse.md)
for what they do, the numbers behind them, and how to size them.

| file in this repo | installs to `<site-packages>/vllm/` | diff vs stock | what it changes |
|---|---|---|---|
| `vllm/v1/kv_offload/tiering/manager.py` | `v1/kv_offload/tiering/manager.py` | 668 lines | write admission + score gate, Mamba state cascade + state mirror, chain-aware pin list |
| `vllm/v1/kv_offload/tiering/spec.py` | `v1/kv_offload/tiering/spec.py` | 10 lines | pass `group_idx` to each per-group manager |
| `vllm/v1/kv_offload/tiering/fs/manager.py` | `v1/kv_offload/tiering/fs/manager.py` | 56 lines | `touch()` — `os.utime` so the watchdog's atime LRU is real |
| `vllm/distributed/kv_transfer/kv_connector/v1/offloading/scheduler.py` | `distributed/kv_transfer/kv_connector/v1/offloading/scheduler.py` | 149 lines | **logging only**, no behaviour change |

Stock md5s (build `mirror-1.6.1-cu128-d9e3736deb23`):

```
60e8b8e8525d8be369d206d5dac69f4d  v1/kv_offload/tiering/manager.py
7a301a11a39ec16e7e8f342efae3588a  v1/kv_offload/tiering/spec.py
fa37c31035d4240c92458b4ba03096d2  v1/kv_offload/tiering/fs/manager.py
009ae344710f01e32914c3c1a90dd366  distributed/kv_transfer/kv_connector/v1/offloading/scheduler.py
```

## Install

```bash
# find the vllm package inside the runtime the engine uses
VLLM=$(ls -d /var/lib/onecat-studio-data/runtimes/*/env/lib/python3.12/site-packages/vllm | head -1)

sudo ./patches/apply-patches.sh --vllm "$VLLM"     # backs up to *.bak-exp, py_compile, chown
# ... restart the engine (1Cat Studio UI) ...
sudo ./patches/apply-patches.sh --vllm "$VLLM" --restore   # roll back
```

The script refuses to touch a build whose md5s do not match (pass `--force` to
override). If you are on a different vLLM build, port the changes from
`diffs/*.diff` instead of copying the files — line numbers will not match.

> File ownership matters: the engine runs as its own user (on our box
> `onecat`, uid 996 / gid 988). A patched file owned by `root` makes every
> worker die with `PermissionError: .../manager.py` and the model fails to
> load. `apply-patches.sh --owner user:group` sets it for you.

## Environment knobs

All of them are read once at manager construction, so a change needs an engine
restart. Everything is **off-by-default-safe**: set
`VLLM_KV_TIER_ADMIT_HITS=0` to get the stock "cascade everything" behaviour
back without touching code.

> OneCat Studio builds the engine environment from the runtime record and
> strips every variable that starts with `VLLM_` from the inherited
> environment. Exporting these in your shell (or in `/etc/default/onecat-studio`)
> does **not** reach the engine. Set them in the runtime record's `environment`
> map, or change the default in the file.

| variable | default | meaning |
|---|---|---|
| `VLLM_KV_TIER_ADMIT_HITS` | `1` | write admission: a block must have been hit in the RAM tier at least this many times before it is cascaded to disk. `0` = stock behaviour (cascade everything). |
| `VLLM_KV_TIER_ADMIT_SCORE` | `3.0` | **and** its decayed score must be at least this. `0` = count-only (the v2 rule). In our traffic 3.0 drops ~99 % of the writes: 82 % of hits are a session coming back a minute later for its own tail. |
| `VLLM_KV_TIER_HOT_MAX` | `200000` | size cap of the hit-counter dicts (`_hot_hits`, `_hot_hashes`) |
| `VLLM_KV_TIER_STATE_GROUP_MIN` | `1` | KV groups with `group_idx >= this` are *state* groups (Mamba/GDN). Set very large to disable state handling. |
| `VLLM_KV_TIER_STATE_HIT_GATE` | `0` | `1` = write a state page only if a block with the same hash was hit (the v7/v8 experiment). **Off by default** — it deadlocks (an unwritten state can never be hit). |
| `VLLM_KV_TIER_PIN_FILE` | `/mnt/nvme-kv/kv-1cat/_kv_pin.txt` | keep-list published for the evictor; per group it becomes `_kv_pin_g0.txt`, `_kv_pin_g2.txt`, … Groups `>= STATE_GROUP_MIN` mirror the group 0 list instead of building their own. |
| `VLLM_KV_TIER_PIN_STAT_FILE` | `/mnt/nvme-kv/kv-1cat/_kv_hitstat.json` | hit statistics + chain ids (`_kv_hitstat_g{N}.json`), so a restart does not forget the scores |
| `VLLM_KV_TIER_PIN_HALF_LIFE_S` | `86400` | decay half-life of the reuse score |
| `VLLM_KV_TIER_PIN_SCORE_MIN` | `3.0` | decayed score needed to enter the keep-list |
| `VLLM_KV_TIER_PIN_BUDGET_GB` | `12` | byte budget for the keep-list; chains are admitted whole |
| `VLLM_KV_TIER_PIN_GRACE_S` | `0` | "kept unconditionally if hit within N seconds". `0` = off — at 7200 it pinned 28 GB of a 53 GB pool (v6) |
| `VLLM_KV_TIER_PIN_CROSS_GAP_S` / `_CROSS_MIN` | `1800` / `1` | optional "cross-interval hit" counter (hit at least 30 min after the previous one). Recorded since v9, no longer used for admission. |
| `VLLM_KV_TIER_PIN_MAX_AGE_S` | `259200` | no hit for this long -> drop from the list (3 days) |
| `VLLM_KV_TIER_PIN_INTERVAL_S` | `300` | how often the keep-list is rewritten |
| `VLLM_KV_TIER_HIT_STAT_MAX` | `200000` | size cap of the hit-stat dict |
| `VLLM_KV_TIER_TOUCH_INTERVAL_S` | `300` | `fs/manager.py`: minimum interval between two `utime()` calls for the same block |

Watchdog side (`kv-pool-watchdog.py`, see its own `--help`): `PIN_FILE`
(extra pin file, glob `ROOT/_kv_pin*.txt` is always merged), `KEEP_STATE`
(default 24 — how many state files per Mamba group to keep regardless of the
pin list), `STATE_GROUP_MIN` (default 1 — which group directories count as
state files).

## Log lines to grep for

```
KV_LOOKUP_GROUPS   startup: the KV groups, block sizes, sliding-window sizes
KV_LOOKUP          per-group lookup result (hit blocks per group)
KV_LOOKUP_VETO     why a lookup was thrown away: group_zero | maxhit_lt_block | newhit_lt_block
KV_LOOKUP_DONE     a lookup that actually produced external hits
KV_ADMIT           a batch of hit blocks written to a secondary tier
KV_ADMIT_SCORE     how many candidate blocks the score gate dropped (every 60 s)
KV_STATE_CASCADE   a batch of Mamba state pages written to a secondary tier
KV_STATE_GATE      state pages dropped by VLLM_KV_TIER_STATE_HIT_GATE=1 (should be 0 when the gate is off)
KV_BSTATE_OFFER / KV_BSTATE_STORE / KV_BSTATE_SKIP   boundary-state store attempts
KV_PIN / KV_PIN_LOAD / KV_PIN_ERR   keep-list writes / restores / errors
```
