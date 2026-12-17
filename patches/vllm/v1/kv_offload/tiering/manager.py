# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: Copyright contributors to the vLLM project
"""
TieringOffloadingManager: Multi-tier KV cache offloading orchestrator.

This manager coordinates between a CPU primary tier (with direct GPU access)
and zero or more secondary tiers (Storage, Network, etc.) to provide
hierarchical KV cache offloading.

Key Design Principles:
1. Always offload to all tiers — When a block is stored to the primary tier,
   it is cascaded to ALL secondary tiers
2. Primary tier is the gateway — Secondary tiers cannot access GPU memory
   directly; all data flows through the CPU primary tier
3. Staged promotion — Blocks in secondary tiers must be promoted to the
   primary tier before GPU can access them
4. Transparent retry mechanism — Return None from lookup() to signal
   "data is being promoted, try later"
5. ref_cnt as eviction protection — primary.prepare_read() increments ref_cnt,
   protecting blocks from eviction until complete_read() is called
"""

import json
import os
import time
from collections import defaultdict
from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass, field

import numpy as np

from vllm.logger import init_logger
from vllm.v1.kv_offload.base import (
    LoadStoreSpec,
    get_offload_block_hash,
    make_offload_key,
    get_offload_group_idx,
    OffloadingEvent,
    OffloadingManager,
    OffloadKey,
    OffloadPolicy,
    PrepareStoreOutput,
    ReqContext,
    RequestOffloadingContext,
)
from vllm.v1.kv_offload.cpu.common import CPULoadStoreSpec
from vllm.v1.kv_offload.cpu.manager import CPUOffloadingManager
from vllm.v1.kv_offload.cpu.shared_offload_region import SharedOffloadRegion
from vllm.v1.kv_offload.tiering.base import (
    JobId,
    JobMetadata,
    SecondaryTierManager,
)

logger = init_logger(__name__)


@dataclass
class PendingPromotion:
    """Accumulator for blocks awaiting submit_load() for one (tier, request)."""

    req_context: ReqContext
    keys: list[OffloadKey] = field(default_factory=list)
    block_ids: list[int] = field(default_factory=list)


class CPUPrimaryTierOffloadingManager(CPUOffloadingManager):
    """CPUOffloadingManager with a primary/secondary transfer interface.

    The inherited prepare_store/complete_store/prepare_load/complete_load are the
    GPU-facing OffloadingManager interface. These aliases expose the same operations
    from the secondary tier perspective, where read/write refers to secondary
    accessing primary. This avoids confusion when reading TieringOffloadingManager
    code (e.g. calling prepare_load inside a cascade/store path would be misleading).
    """

    def __init__(
        self,
        num_blocks: int,
        mmap_region: SharedOffloadRegion,
        cache_policy: str = "lru",
        enable_events: bool = False,
    ):
        super().__init__(
            num_blocks=num_blocks,
            cache_policy=cache_policy,  # type: ignore[arg-type]
            enable_events=enable_events,
        )
        self._mmap_region = mmap_region
        # read/write is for CPU<->secondary transfers,
        # load/store is for CPU<->GPU transfers.
        # These aliases avoid calling prepare_load inside a store path.
        self.prepare_read = self.prepare_load
        self.complete_read = self.complete_load
        self.prepare_write = self.prepare_store
        self.complete_write = self.complete_store

        self._kv_memoryview = mmap_region.create_kv_memoryview()

    def get_kv_memoryview(self) -> memoryview:
        """Return the memoryview over the primary tier's KV cache buffer.

        The view has shape (num_blocks, row_stride_bytes) and is backed by the
        SharedOffloadRegion mmap.  Secondary tiers address block *b* as
        ``view[b]``.
        """
        return self._kv_memoryview

    def shutdown(self) -> None:
        super().shutdown()
        self._kv_memoryview.release()
        self._mmap_region.cleanup()


class TieringOffloadingManager(OffloadingManager):
    """
    Orchestrates multi-tier KV cache offloading.

    This manager coordinates between a CPU primary tier (with direct GPU access)
    and zero or more secondary tiers (Storage, Network, etc.) to provide
    hierarchical KV cache offloading.

    Key internal state:
      - Minimal state tracking; relies on secondary tiers to report completion
        via get_finished_jobs()
      - Secondary tiers return JobResult objects containing all necessary
        information
      - job_id_counter: monotonically increasing counter for job IDs
    """

    def __init__(
        self,
        primary_tier: CPUPrimaryTierOffloadingManager,
        secondary_tiers: list[SecondaryTierManager] | None = None,
        enable_events: bool = False,
        group_idx: int | None = None,
    ):
        """
        Initialize the TieringOffloadingManager.

        Args:
            primary_tier: The primary tier manager (CPU-based).
            secondary_tiers: List of secondary tier managers (e.g., Storage,
                            Network). Can be None or empty list.
            enable_events: Whether to track offloading events
            group_idx: KV cache group this manager owns, when the offload pool is
                partitioned by group. Used to give every per-group manager its
                own pin/stat files instead of clobbering a single shared file.
        """
        self.primary_tier: CPUPrimaryTierOffloadingManager = primary_tier
        self.secondary_tiers = secondary_tiers or []

        self._job_id_counter: int = 0
        self.events: list[OffloadingEvent] | None = [] if enable_events else None

        # Job tracking: maps job_id to metadata for all in-flight transfers.
        # JobMetadata.is_promotion distinguishes direction:
        #   True:  secondary → primary (promotion)
        #   False: primary → secondary (cascade)
        self._transfer_jobs: dict[JobId, JobMetadata] = {}

        # Pending promotion requests accumulated during lookup() calls; flushed
        # as one batched submit_load() per (tier, request) in take_events().
        # Outer key: tier. Inner key: req_context.req_id — the same ReqContext
        # object is reused for all block lookups of a given request per engine step.
        self._pending_load_submissions: dict[
            SecondaryTierManager, dict[str, PendingPromotion]
        ] = {}

        # Gate for once-per-step execution of _maybe_process_finished_jobs().
        # Reset at the end of each step in take_events().
        self._processed_jobs_this_step: bool = False

        # Per-request set of secondary tiers that requested REQUEST_LEVEL
        # policy. Populated in on_new_request(),
        # cleaned up in on_request_finished().
        self._request_level_tiers: defaultdict[str, set[SecondaryTierManager]] = (
            defaultdict(set)
        )

        # --- write admission for secondary tiers (patch, 2026-12-16) ---
        # By default every block evicted from GPU is cascaded to ALL secondary
        # tiers, so the write stream equals the whole GPU->CPU offload volume.
        # With a disk tier that is only ~2x the GPU pool this collapses the
        # retention window to minutes and turns the disk into a write-only
        # device. Instead, only persist blocks that have proven to be reused:
        # a block is admitted to the secondary tiers after it has been looked
        # up and found ready in the primary tier (_admit_min_hits times).
        self._admit_min_hits: int = int(os.environ.get("VLLM_KV_TIER_ADMIT_HITS", "1"))
        # v11 (2026-12-17): attention-block write admission now uses the same
        # decayed reuse score as the pin list (self._hit_stat, see _note_hit)
        # instead of the raw _hot_hits counter.  Measured 12-17 17:00: 806 blocks
        # admitted in 38 min, 82% of the hit-stat keys had been hit exactly once
        # (a same-session continuation, never reused again) -> 40 GB written in
        # 38 min for nothing.  With score >= 3 only ~18% of them qualify.
        # Mamba state pages are NOT affected (they keep the _state_hit_gate
        # rule -- the state page must be pre-placed, see the v7 note below).
        # Set VLLM_KV_TIER_ADMIT_SCORE=0 to fall back to VLLM_KV_TIER_ADMIT_HITS.
        self._admit_score: float = float(
            os.environ.get("VLLM_KV_TIER_ADMIT_SCORE", "3.0")
        )
        self._admit_score_dropped: int = 0
        self._admit_log_ts: float = 0.0
        # v4 (2026-12-17): Mamba state pages (group_idx >= this value) are
        # always cascaded to the secondary tiers, even with the write-admission
        # gate on. They are rare (a handful per request) and are the only way
        # an external prefix hit can ever succeed: without the junction state
        # the sparse-group lookup returns 0 and the whole lookup is vetoed.
        # Set VLLM_KV_TIER_STATE_GROUP_MIN to a huge value to disable.
        self._state_group_min: int = int(
            os.environ.get("VLLM_KV_TIER_STATE_GROUP_MIN", "1")
        )
        # v7 (2026-12-17): gate the state-page cascade on reuse as well. Before
        # this the state pages cascaded unconditionally and were 57% of all
        # disk writes (23.75 of 41.9 GiB in a 64 min sample) while only a
        # handful of chains were ever hit. With the gate a state page is
        # persisted only after it has been reused from the primary tier (same
        # _hot_hits counter as the attention blocks). The hit path already
        # persists it via _note_primary_hit()/_flush_pending_cascade(), so no
        # state is lost. Set VLLM_KV_TIER_STATE_HIT_GATE=0 to restore the
        # unconditional state-page cascade (v4 behaviour).
        # v12 (2026-12-17): default OFF.  With the gate on, the disk tier got
        # no new state pages at all (12-17 17:22-17:47: 52 offers, 0 kept, newest
        # state file 16:40) while the lookup needs one at the exact junction --
        # 22 of 35 vetoes were group_zero for that reason.
        self._state_hit_gate: bool = os.environ.get(
            "VLLM_KV_TIER_STATE_HIT_GATE", "0"
        ).strip().lower() not in ("0", "false", "no", "off", "")
        self._gate_dropped: int = 0
        self._gate_log_ts: float = 0.0
        self._hot_hits: dict[OffloadKey, int] = {}
        self._hot_hits_max: int = int(os.environ.get("VLLM_KV_TIER_HOT_MAX", "200000"))
        # v8 (2026-12-17): the reuse proof for a Mamba state page is "some
        # block with the same block hash was hit in the primary tier" (usually
        # the full-attention block of the same chain), not "the state key
        # itself was hit". A state page is the single point of failure for a
        # prefix hit and only 1-2 exist per chain, so gating it on its own hit
        # never fires: state never written -> never hit -> never written.
        self._hot_hashes: dict[bytes, None] = {}
        self._pending_cascade: dict[OffloadKey, ReqContext] = {}
        self._cascade_inflight: set[OffloadKey] = set()

        # --- pin list: decaying reuse score -> keep-list for the evictor ---
        # (2026-12-17) The disk tier is only ~2x the GPU pool, so the evictor
        # keeps the most recent traffic and every reused chain is gone before
        # it comes back. Publish a keep-list instead: blocks that proved to be
        # reused are ranked by a decaying score and the evictor never touches
        # them.
        #   score += 1 per distinct-request hit, halved every _pin_half_life_s
        #   cross += 1 when a hit lands >= _pin_cross_gap_s after the previous
        #              one (a "came back later" hit)                     [v9]
        #   cross >= _pin_cross_min   -> long-term memory region, ranked by
        #                                score, budget capped             [v9]
        #   hit within _pin_grace_s   -> always kept (default 0 = off)    [v9]
        #   no hit for _pin_max_age_s -> dropped from the list
        self._pin_file: str = os.environ.get(
            "VLLM_KV_TIER_PIN_FILE", "/mnt/nvme-kv/kv-1cat/_kv_pin.txt"
        )
        self._pin_enabled: bool = bool(self._pin_file)
        self._pin_half_life_s: float = float(
            os.environ.get("VLLM_KV_TIER_PIN_HALF_LIFE_S", "86400")
        )
        self._pin_grace_s: float = float(
            os.environ.get("VLLM_KV_TIER_PIN_GRACE_S", "0")
        )
        # v9: the long-term-memory signal.  A hit that lands at least
        # _pin_cross_gap_s after the previous hit on the same block counts as
        # a "cross-gap" hit -- that is what a session coming back later looks
        # like (measured p95 revisit gap = 101 min, only ~5% of revisits cross
        # 30 min).  Blocks with cross >= _pin_cross_min go into the long-term
        # region; everything else stays in the turnover region and is left to
        # the atime LRU.
        self._pin_cross_gap_s: float = float(
            os.environ.get("VLLM_KV_TIER_PIN_CROSS_GAP_S", "1800")
        )
        self._pin_cross_min: float = float(
            os.environ.get("VLLM_KV_TIER_PIN_CROSS_MIN", "1")
        )
        # v10: long-term-memory admission switched from the cross-gap counter
        # to the decayed score itself (score >= _pin_score_min).  The cross-gap
        # rule required a block to survive >= 30 min to ever fire, but the 32 GB
        # host pool churns in ~21 min at today's write rate, so it never fired
        # (measured: 0 keys with cross > 0 after 5 h of traffic).  score >= 2
        # means "hit by >= 2 distinct requests and not decayed away yet" and
        # needs no time window.
        self._pin_score_min: float = float(
            os.environ.get("VLLM_KV_TIER_PIN_SCORE_MIN", "3.0")
        )
        self._pin_max_age_s: float = float(
            os.environ.get("VLLM_KV_TIER_PIN_MAX_AGE_S", "259200")
        )
        self._pin_budget_bytes: float = (
            float(os.environ.get("VLLM_KV_TIER_PIN_BUDGET_GB", "12")) * 2**30
        )
        self._pin_interval_s: float = float(
            os.environ.get("VLLM_KV_TIER_PIN_INTERVAL_S", "300")
        )
        self._hit_stat: dict[OffloadKey, list] = {}
        self._hit_stat_max: int = int(
            os.environ.get("VLLM_KV_TIER_HIT_STAT_MAX", "200000")
        )
        self._req_hit_keys: dict[str, set] = {}
        self._req_hit_keys_max: int = 4096
        self._pin_stat_file: str = os.environ.get(
            "VLLM_KV_TIER_PIN_STAT_FILE", "/mnt/nvme-kv/kv-1cat/_kv_hitstat.json"
        )
        self._last_pin_write: float = 0.0
        self._pin_last_set: set[str] = set()
        # The offload pool is partitioned per KV group, so several
        # TieringOffloadingManager instances live in the same process. Each one
        # writes its own pin list; a shared file would be clobbered by whichever
        # group happens to write last (and groups without hits would erase it).
        self._group_idx: int | None = group_idx
        if self._group_idx is not None:
            base, ext = os.path.splitext(self._pin_file)
            self._pin_file = "%s_g%d%s" % (base, self._group_idx, ext)
            base, ext = os.path.splitext(self._pin_stat_file)
            self._pin_stat_file = "%s_g%d%s" % (base, self._group_idx, ext)
        # v12 (2026-12-17): chain-aware pin selection.  Blocks reused together
        # by one request belong to the same prefix chain; a chain is admitted
        # to (or dropped from) the pin list as a whole -- a half-pinned prefix
        # is worth nothing because the lookup needs every block from block 0.
        self._chain_of: dict[bytes, int] = {}
        self._chain_next: int = 1
        self._load_hit_stat()

    def _next_job_id(self) -> JobId:
        """Generate a unique job ID for async transfer tracking."""
        job_id = self._job_id_counter
        self._job_id_counter += 1
        return job_id

    def _maybe_process_finished_jobs(self):
        """
        Poll secondary tiers for completed jobs (at most once per step).

        Guarded by _processed_jobs_this_step: the first call in an engine step
        does the actual polling; subsequent calls are no-ops. The flag is reset
        in take_events() at the end of each step.
        """
        if self._processed_jobs_this_step:
            return
        self._processed_jobs_this_step = True
        self._process_finished_jobs()

    def _process_finished_jobs(self):
        """
        Unconditionally poll all secondary tiers for completed jobs.

        This method:
        1. Calls get_finished_jobs() on each secondary tier
        2. For completed stores (primary→secondary): calls primary.complete_read()
           to decrement ref_cnt
        3. For completed loads (secondary→primary): calls primary.complete_write()
           to make blocks available
        """
        for i, tier in enumerate(self.secondary_tiers):
            for completed_job in tier.get_finished_jobs():
                job_id = completed_job.job_id
                job_metadata = self._transfer_jobs.pop(job_id, None)
                assert job_metadata is not None, (
                    f"Finished job_id {job_id} from tier #{i}"
                    f" ({tier.tier_type}) not in _transfer_jobs"
                )

                if job_metadata.is_promotion:
                    # secondary→primary transfer (promotion) completed.
                    # Make blocks available in primary tier.
                    self.primary_tier.complete_write(
                        job_metadata.keys,
                        job_metadata.req_context,
                        completed_job.success,
                    )
                else:
                    # primary→secondary transfer completed.
                    # Decrement ref_cnt on primary blocks.
                    self.primary_tier.complete_read(
                        job_metadata.keys, job_metadata.req_context
                    )
                    if self._cascade_inflight:
                        self._cascade_inflight.difference_update(job_metadata.keys)

    def lookup(self, key: OffloadKey, req_context: ReqContext) -> bool | None:
        """
        Check whether a single block is offloaded and ready.

        Algorithm:
            1. Process any completed async jobs first.
            2. Query primary tier — short-circuit on hit or in-flight.
            3. On primary miss, query secondary tiers — stop on first
               hit and initiate promotion.

        Args:
            key: Block hash to look up.
            req_context: Per-request context.

        Returns:
            True  — block is ready in the primary tier.
            None  — block found but not yet ready (primary in-flight,
                    promotion started, or a secondary tier is busy).
            False — block not found in any tier, or primary is full
                    and cannot accept a promotion.
        """
        self._maybe_process_finished_jobs()

        primary_hit = self.primary_tier.lookup(key, req_context)
        if primary_hit is True:
            # v11: score first, so the admission gate in _note_primary_hit
            # sees this hit.
            self._note_hit(key, req_context)
            self._note_primary_hit(key, req_context)
            return True
        if primary_hit is None:
            return None

        any_none = False
        for tier in self.secondary_tiers:
            result = tier.lookup(key, req_context)
            if result is True:
                if not self._initiate_promotion(tier, key, req_context):
                    return False  # primary full, block unavailable
                return None  # promotion started, retry later
            if result is None:
                any_none = True

        if any_none:
            return None
        return False

    def _initiate_promotion(
        self,
        tier: SecondaryTierManager,
        key: OffloadKey,
        req_context: ReqContext,
    ) -> bool:
        """
        Queue a block for promotion from a secondary tier to the primary tier.

        Allocates space in the primary tier immediately (sets ref_cnt=-1 so
        subsequent lookups within the same step see the slot as in-flight),
        then defers the actual submit_load() call to _flush_pending_promotions()
        so all blocks queued during one engine step are submitted as a single
        batched job.

        Args:
            tier: The secondary tier to promote from
            key: Block to promote
            req_context: Per-request context forwarded to primary.prepare_write().

        Returns:
            True if promotion was initiated, False if primary tier is full.
        """
        # Allocate space in primary tier for promoted block.
        # Must happen immediately so primary.lookup() returns None (in-flight)
        # for this key on any subsequent lookup() call within the same step,
        # preventing duplicate promotion attempts.
        primary_write_result = self.primary_tier.prepare_write([key], req_context)

        if primary_write_result is None:
            # Primary tier is full; caller should treat the block as unavailable
            # rather than retrying indefinitely.
            return False

        # a block found on disk is a reuse hit for the pin ranking
        self._note_hit(key, req_context)

        store_spec = primary_write_result.store_spec
        assert isinstance(store_spec, CPULoadStoreSpec)
        # Defer submit_load to take_events(). Group by (tier, request) so each
        # request's blocks are submitted as one batched job per tier.
        tier_pending = self._pending_load_submissions.setdefault(tier, {})
        ctx_id = req_context.req_id
        if ctx_id not in tier_pending:
            tier_pending[ctx_id] = PendingPromotion(
                keys=[], block_ids=[], req_context=req_context
            )
        entry = tier_pending[ctx_id]
        entry.keys.extend(primary_write_result.keys_to_store)
        entry.block_ids.extend(store_spec.block_ids)
        return True

    def _note_primary_hit(self, key: OffloadKey, req_context: ReqContext) -> None:
        """Record a primary-tier hit and queue the block for persistence.

        Called from lookup() when the primary tier answers True. Blocks that
        are never hit are never written to the secondary tiers.
        """
        hits = self._hot_hits.get(key)
        if hits is None:
            if len(self._hot_hits) >= self._hot_hits_max:
                # bounded bookkeeping: drop the oldest entry
                self._hot_hits.pop(next(iter(self._hot_hits)))
            hits = 1
        else:
            hits += 1
        self._hot_hits[key] = hits
        block_hash = get_offload_block_hash(key)
        if block_hash not in self._hot_hashes:
            if len(self._hot_hashes) >= self._hot_hits_max:
                self._hot_hashes.pop(next(iter(self._hot_hashes)))
            self._hot_hashes[block_hash] = None
        admit = hits >= self._admit_min_hits
        if self._admit_score > 0.0:
            # v11: only persist blocks whose decayed reuse score has reached
            # _admit_score (same metric the pin list ranks by).
            st = self._hit_stat.get(key)
            score = (
                st[0] * 0.5 ** ((time.time() - st[1]) / self._pin_half_life_s)
                if st is not None
                else 0.0
            )
            admit = score >= self._admit_score
            if not admit:
                self._admit_score_dropped += 1
                now_m = time.monotonic()
                if now_m - self._admit_log_ts >= 60.0:
                    logger.info(
                        "KV_ADMIT_SCORE dropped_total=%d last_score=%.2f min=%.1f",
                        self._admit_score_dropped,
                        score,
                        self._admit_score,
                    )
                    self._admit_log_ts = now_m
        if (
            admit
            and key not in self._pending_cascade
            and key not in self._cascade_inflight
        ):
            self._pending_cascade[key] = req_context

    def _flush_pending_cascade(self) -> None:
        """Persist reused blocks to the secondary tiers (write admission).

        Called once per engine step from take_events(). Only blocks that were
        hit in the primary tier are copied; blocks that were merely evicted
        from GPU are dropped from the primary tier without touching the disk.
        """
        if not self._pending_cascade:
            return
        pending = self._pending_cascade
        self._pending_cascade = {}
        if not self.secondary_tiers:
            return

        for tier in self.secondary_tiers:
            keys: list[OffloadKey] = []
            req_context: ReqContext | None = None
            for key, ctx in pending.items():
                # the block must still be ready in the primary tier
                if self.primary_tier.lookup(key, ctx) is not True:
                    continue
                # and must not already be present in this tier
                if tier.lookup(key, ctx) is True:
                    continue
                keys.append(key)
                req_context = ctx
            if not keys or req_context is None:
                continue

            primary_blocks_spec = self.primary_tier.prepare_read(keys, req_context)
            assert isinstance(primary_blocks_spec, CPULoadStoreSpec)
            job_id = self._next_job_id()
            job_metadata = JobMetadata(
                job_id=job_id,
                keys=keys,
                block_ids=primary_blocks_spec.block_ids,
                is_promotion=False,
                req_context=req_context,
            )
            self._transfer_jobs[job_id] = job_metadata
            self._cascade_inflight.update(keys)
            logger.info(
                "KV_ADMIT tier=%s keys=%d pending=%d req=%s",
                type(tier).__name__,
                len(keys),
                len(pending),
                getattr(req_context, "req_id", "?"),
            )
            tier.submit_store(job_metadata)

    # --- pin list (2026-12-17) ------------------------------------------
    def _note_hit(self, key: OffloadKey, req_context: ReqContext) -> None:
        """Record one reuse hit for the pin ranking (deduped per request).

        The score decays exponentially (half-life _pin_half_life_s) instead of
        counting inside a fixed window, so a chain that stops being reused
        sinks gradually rather than falling off a cliff at some hour mark.
        """
        req_id = getattr(req_context, "req_id", None)
        if req_id is not None:
            seen = self._req_hit_keys.get(req_id)
            if seen is None:
                if len(self._req_hit_keys) >= self._req_hit_keys_max:
                    self._req_hit_keys.pop(next(iter(self._req_hit_keys)))
                seen = self._req_hit_keys[req_id] = set()
            if key in seen:
                return
            seen.add(key)
        now = time.time()
        st = self._hit_stat.get(key)
        if st is None:
            if len(self._hit_stat) >= self._hit_stat_max:
                self._hit_stat.pop(next(iter(self._hit_stat)))
            self._hit_stat[key] = [1.0, now, now, 0.0]
        else:
            while len(st) < 4:
                st.append(0.0)
            gap = now - st[2]
            st[0] = st[0] * 0.5 ** ((now - st[1]) / self._pin_half_life_s) + 1.0
            st[1] = now
            st[2] = now
            # v9: only a hit that comes back after a gap counts as long-term
            if gap >= self._pin_cross_gap_s:
                st[3] += 1.0

    def _record_chain(self, keys) -> None:
        """[v12] Remember which blocks one request reused together."""
        if len(keys) < 2:
            return
        hashes = [get_offload_block_hash(k) for k in keys]
        cid = 0
        for h in hashes:
            c = self._chain_of.get(h)
            if c:
                cid = c
                break
        if not cid:
            cid = self._chain_next
            self._chain_next += 1
        for h in hashes:
            self._chain_of[h] = cid

    def _load_hit_stat(self) -> None:
        """Restore the hit ranking from the previous engine run."""
        if not self._pin_enabled:
            return
        try:
            with open(self._pin_stat_file, "r") as f:
                raw = json.load(f)
        except (OSError, ValueError):
            return
        for k, v in raw.items():
            try:
                h, g = k.rsplit(":", 1)
                key = make_offload_key(bytes.fromhex(h), int(g))
                st = [float(v[0]), float(v[1]), float(v[2])]
                st.append(float(v[3]) if len(v) > 3 else 0.0)
                self._hit_stat[key] = st
                if len(v) > 4 and v[4]:
                    cid = int(v[4])
                    self._chain_of[bytes.fromhex(h)] = cid
                    if cid >= self._chain_next:
                        self._chain_next = cid + 1
            except Exception:
                continue
        logger.info("KV_PIN_LOAD grp=%s n=%d", self._group_idx, len(self._hit_stat))

    def _save_hit_stat(self, now: float) -> None:
        raw = {}
        for key, st in self._hit_stat.items():
            if now - st[2] > self._pin_max_age_s:
                continue
            raw["%s:%d" % (get_offload_block_hash(key).hex(),
                           get_offload_group_idx(key))] = [
                round(st[0], 4), round(st[1], 3), round(st[2], 3),
                round(st[3] if len(st) > 3 else 0.0, 1),
                self._chain_of.get(get_offload_block_hash(key), 0),
            ]
        tmp = self._pin_stat_file + ".tmp"
        with open(tmp, "w") as f:
            json.dump(raw, f)
        os.replace(tmp, self._pin_stat_file)

    def _maybe_write_pin_list(self) -> None:
        """Periodically publish the keep-list for the disk evictor."""
        if not self._pin_enabled or not self.secondary_tiers:
            return
        now = time.time()
        if now - self._last_pin_write < self._pin_interval_s:
            return
        self._last_pin_write = now
        try:
            self._write_pin_list(now)
        except Exception as exc:  # bookkeeping must never break the engine
            logger.info("KV_PIN_ERR %s", exc)

    def _write_state_pin_list(self, now: float) -> None:
        """[v12] A Mamba state pin list is a copy of the full-attention one.

        A state page is pinned whenever the attention blocks of the same chain
        are pinned, regardless of its own score: the junction state is what the
        sparse-group lookup needs, and a chain pinned without it is vetoed by
        the group_zero rule (12-17 17:47 run: 162 attention blocks pinned, the
        only state page above the score threshold belonged to another chain).
        """
        base, ext = os.path.splitext(self._pin_file)
        tail = "_g%d" % (self._group_idx or 0)
        g0_file = (
            base[: -len(tail)] + "_g0" + ext
            if base.endswith(tail)
            else self._pin_file
        )
        hashes: list[str] = []
        try:
            with open(g0_file, "r") as f:
                for ln in f:
                    ln = ln.strip()
                    if ln and not ln.startswith("#"):
                        hashes.append(ln)
        except OSError:
            hashes = []
        tmp = self._pin_file + ".tmp"
        with open(tmp, "w") as f:
            f.write(
                "# kv pin list ts=%s longterm=%d grace=0 pinned=%d"
                " pinned_gb=0.00 total=%d\n"
                % (time.strftime("%Y-%m-%dT%H:%M:%S"), len(hashes),
                   len(hashes), len(hashes))
            )
            for h in hashes:
                f.write(h + "\n")
        os.replace(tmp, self._pin_file)
        self._save_hit_stat(now)
        logger.info(
            "KV_PIN grp=%s longterm=%d grace=%d pinned=%d pinned_gb=%.2f"
            " total=%d",
            self._group_idx, len(hashes), 0, len(hashes), 0.0, len(hashes),
        )

    def _write_pin_list(self, now: float) -> None:
        tier = self.secondary_tiers[0]
        fm = getattr(tier, "file_mapper", None)
        if fm is None:
            return

        # [v12] Mamba state groups follow their chain instead of the score.
        if self._group_idx is not None and self._group_idx >= self._state_group_min:
            self._write_state_pin_list(now)
            return

        dead = [k for k, st in self._hit_stat.items()
                if now - st[2] > self._pin_max_age_s]
        for k in dead:
            self._hit_stat.pop(k, None)

        half = self._pin_half_life_s
        rows: list[tuple[float, float, str, int, float]] = []
        seen_hash: set[str] = set()
        for key, st in self._hit_stat.items():
            age = now - st[2]
            h = get_offload_block_hash(key).hex()
            if h in seen_hash:
                continue
            seen_hash.add(h)
            score = st[0] * 0.5 ** ((now - st[1]) / half)
            cross = st[3] if len(st) > 3 else 0.0
            try:
                size = os.stat(fm.get_file_name(key)).st_size
            except OSError:
                continue  # not on disk (never written, or already evicted)
            rows.append((score, age, h, size, cross))
        rows.sort(key=lambda r: r[0], reverse=True)

        keep: set[str] = set()
        grace_n = 0
        longterm_n = 0
        cand: list[tuple[float, str, int]] = []
        for score, age, h, size, cross in rows:
            if self._pin_grace_s > 0 and age <= self._pin_grace_s:
                keep.add(h)
                grace_n += 1
            elif score >= self._pin_score_min:            # [v10]
                longterm_n += 1
                cand.append((score, h, size))

        # [v12] admit whole chains instead of whole equal-score groups: a
        # prefix chain is worthless when only part of it is pinned, and an
        # equal score is not a chain (12-17 17:47: 143 blocks tied at exactly
        # 3.0 were skipped as one group, pin used 7.4 of 12 GB).
        chains: dict[str, list] = {}
        for score, h, size in cand:
            cid = self._chain_of.get(bytes.fromhex(h))
            ckey = ("c%d" % cid) if cid else ("s" + h)
            chains.setdefault(ckey, []).append((score, h, size))
        order = sorted(
            chains.values(), key=lambda m: sum(x[0] for x in m), reverse=True
        )
        pin_n = 0
        pin_bytes = 0
        for members in order:
            gsize = sum(m[2] for m in members)
            if pin_bytes + gsize > self._pin_budget_bytes:
                continue
            pin_bytes += gsize
            pin_n += len(members)
            keep.update(m[1] for m in members)

        tmp = self._pin_file + ".tmp"
        with open(tmp, "w") as f:
            f.write(
                "# kv pin list ts=%s longterm=%d grace=%d pinned=%d"
                " pinned_gb=%.2f total=%d\n"
                % (time.strftime("%Y-%m-%dT%H:%M:%S"), longterm_n, grace_n,
                   pin_n, pin_bytes / 2**30, len(keep))
            )
            for h in sorted(keep):
                f.write(h + "\n")
        os.replace(tmp, self._pin_file)

        self._save_hit_stat(now)

        if keep != self._pin_last_set:
            self._pin_last_set = keep
        logger.info("KV_PIN grp=%s longterm=%d grace=%d pinned=%d pinned_gb=%.2f"
                    " total=%d", self._group_idx, longterm_n, grace_n, pin_n,
                    pin_bytes / 2**30, len(keep))

    def _flush_pending_promotions(self) -> None:
        """Submit one batched submit_load() per (tier, request).

        Called from take_events() at the end of each engine step, flushing
        all promotion requests deferred during lookup().
        """
        if not self._pending_load_submissions:
            return

        for tier, pending_by_ctx in self._pending_load_submissions.items():
            for entry in pending_by_ctx.values():
                job_id = self._next_job_id()
                job_metadata = JobMetadata(
                    job_id=job_id,
                    keys=entry.keys,
                    block_ids=np.array(entry.block_ids, dtype=np.int64),
                    is_promotion=True,
                    req_context=entry.req_context,
                )
                self._transfer_jobs[job_id] = job_metadata
                tier.submit_load(job_metadata)

        self._pending_load_submissions.clear()

    def prepare_load(
        self, keys: Collection[OffloadKey], req_context: ReqContext
    ) -> LoadStoreSpec:
        """
        Prepare blocks to be loaded from primary tier to GPU.

        CRITICAL: This method calls _maybe_process_finished_jobs() FIRST to ensure
        that any completed promotions have been finalized and blocks are ready.

        This increments ref_cnt on the blocks in the primary tier, protecting
        them from eviction during the transfer.

        Args:
            keys: Blocks to prepare for loading.
            req_context: Per-request context.

        Returns:
            LoadStoreSpec for reading from primary tier.
        """
        # Process completed promotions to ensure blocks are ready
        self._maybe_process_finished_jobs()

        return self.primary_tier.prepare_load(keys, req_context)

    def touch(self, keys: Collection[OffloadKey], req_context: ReqContext):
        """
        Mark blocks as recently used in all tiers.

        Args:
            keys: Blocks to mark as recently used.
            req_context: Per-request context.
        """
        self.primary_tier.touch(keys, req_context)
        for tier in self.secondary_tiers:
            tier.touch(keys, req_context)

    def demote(self, keys: Collection[OffloadKey], req_context: ReqContext):
        """Demote in the CPU tier; secondary tiers keep their own policy."""
        self.primary_tier.demote(keys, req_context)

    def complete_load(self, keys: Collection[OffloadKey], req_context: ReqContext):
        """
        Mark blocks as done loading from primary tier to GPU.

        This decrements ref_cnt on the blocks in the primary tier, allowing
        them to be evicted again.

        Args:
            keys: Blocks that finished loading.
            req_context: Per-request context.
        """
        self.primary_tier.complete_load(keys, req_context)

    def prepare_store(
        self, keys: Collection[OffloadKey], req_context: ReqContext
    ) -> PrepareStoreOutput | None:
        """
        Prepare blocks to be stored from GPU to primary tier.

        CRITICAL: This method calls _maybe_process_finished_jobs() FIRST to ensure
        that any completed async transfers have their ref_cnt decremented
        before the primary tier makes eviction decisions.

        For request-level tiers, blocks already present in the primary tier
        are immediately cascaded via submit_store().

        Args:
            keys: Blocks to prepare for storing.
            req_context: Per-request context.

        Returns:
            PrepareStoreOutput describing where to store blocks and what was
            evicted, or None if store cannot proceed.
        """
        # Step 1: Poll for completed async jobs FIRST
        # This decrements ref_cnt on primary blocks that have been
        # successfully transferred to secondary tiers.
        self._maybe_process_finished_jobs()

        # Step 2: Store to primary tier (new blocks only).
        # Cascading of these newly-stored blocks to ALL secondary tiers
        # happens later in complete_store(), after the GPU→Primary transfer
        # completes.
        primary_result = self.primary_tier.prepare_store(keys, req_context)

        if primary_result is None:
            return None

        # Step 3: For request-level tiers, cascade blocks already in primary
        request_level_tiers = self._request_level_tiers.get(req_context.req_id)
        if request_level_tiers is not None:
            keys_to_store_set = set(primary_result.keys_to_store)
            keys_already_in_primary = tuple(
                k for k in keys if k not in keys_to_store_set
            )
            if keys_already_in_primary:
                self._cascade_existing_blocks_to_request_level_tiers(
                    keys_already_in_primary, req_context, request_level_tiers
                )

        return primary_result

    def _cascade_existing_blocks_to_request_level_tiers(
        self,
        keys: Sequence[OffloadKey],
        req_context: ReqContext,
        request_level_tiers: set[SecondaryTierManager],
    ) -> None:
        """
        For tiers that requested request-level policy, submit_store() for
        blocks that are already present in the primary tier.
        """
        # Filter out keys that are not ready in primary (e.g. in-flight)
        ready_keys = tuple(
            k for k in keys if self.primary_tier.lookup(k, req_context) is True
        )
        if not ready_keys:
            return

        for tier in request_level_tiers:
            primary_blocks_spec = self.primary_tier.prepare_read(
                ready_keys, req_context
            )

            job_id = self._next_job_id()
            assert isinstance(primary_blocks_spec, CPULoadStoreSpec)
            job_metadata = JobMetadata(
                job_id=job_id,
                keys=ready_keys,
                block_ids=primary_blocks_spec.block_ids,
                is_promotion=False,
                req_context=req_context,
            )
            self._transfer_jobs[job_id] = job_metadata
            tier.submit_store(job_metadata)

    def complete_store(
        self,
        keys: Collection[OffloadKey],
        req_context: ReqContext,
        success: bool = True,
    ):
        """
        Mark blocks as done storing from GPU to primary tier.

        This is where secondary tier cascading happens — after blocks are
        confirmed to be in the primary tier, they are cascaded to ALL
        secondary tiers.

        For each secondary tier:
        1. Call primary.prepare_read() to get LoadStoreSpec AND increment
           ref_cnt (protecting blocks during async transfer)
        2. Call tier.submit_store() to start async transfer: primary→secondary
        3. Track the job in _store_jobs dictionary

        Args:
            keys: Blocks that finished storing.
            success: Whether the GPU→primary transfer succeeded.
            req_context: Per-request context forwarded to primary.prepare_read().
        """
        # Step 1: Complete store in primary tier (makes blocks loadable)
        self.primary_tier.complete_store(keys, req_context, success)

        if not success:
            # If GPU→Primary transfer failed, don't cascade to secondary tiers
            return

        if self._admit_min_hits > 0:
            # Write admission (patch, 2026-12-16): attention blocks are
            # persisted to the secondary tiers only after they have been
            # looked up and reused from the primary tier — see
            # _note_primary_hit() / _flush_pending_cascade().
            # v4 (2026-12-17): Mamba state pages (group_idx >= _state_group_min)
            # always cascade. Without the junction state in the secondary tiers
            # the sparse groups return 0 hits and the whole external lookup is
            # vetoed, so attention blocks already on disk can never be used.
            # Set VLLM_KV_TIER_ADMIT_HITS=0 to restore the stock behaviour
            # (cascade every evicted block to all secondary tiers).
            state_keys = [
                k for k in keys if get_offload_group_idx(k) >= self._state_group_min
            ]
            dropped = 0
            if self._state_hit_gate:
                # v7/v8 (2026-12-17): Mamba state pages are gated on reuse too,
                # but the proof is the block hash (see _hot_hashes), not the
                # state key itself — gating on the state key's own hit never
                # fires and freezes the disk tier.
                keys = [
                    k
                    for k in state_keys
                    if get_offload_block_hash(k) in self._hot_hashes
                ]
                dropped = len(state_keys) - len(keys)
            else:
                keys = state_keys
            if dropped:
                self._gate_dropped += dropped
                now = time.monotonic()
                if now - self._gate_log_ts >= 60.0:
                    logger.info(
                        "KV_STATE_GATE dropped=%d total_dropped=%d kept=%d",
                        dropped,
                        self._gate_dropped,
                        len(keys),
                    )
                    self._gate_log_ts = now
            if not keys:
                return

        # Step 2: Cascade to ALL secondary tiers
        # For each secondary tier, call primary.prepare_read() to get the
        # LoadStoreSpec AND to increment ref_cnt (protecting blocks from
        # eviction during the async transfer). One prepare_read() call per
        # secondary tier.
        for tier in self.secondary_tiers:
            tier_keys = [k for k in keys if tier.lookup(k, req_context) is not True]
            if not tier_keys:
                continue
            primary_blocks_spec = self.primary_tier.prepare_read(
                tier_keys, req_context
            )

            # Submit async store job: primary→secondary
            job_id = self._next_job_id()

            # Track this store job
            assert isinstance(primary_blocks_spec, CPULoadStoreSpec)
            job_metadata = JobMetadata(
                job_id=job_id,
                keys=tier_keys,
                block_ids=primary_blocks_spec.block_ids,
                is_promotion=False,
                req_context=req_context,
            )
            self._transfer_jobs[job_id] = job_metadata

            logger.info(
                "KV_STATE_CASCADE tier=%s keys=%d groups=%s",
                type(tier).__name__,
                len(tier_keys),
                sorted({get_offload_group_idx(k) for k in tier_keys}),
            )
            tier.submit_store(job_metadata)

        # Note: The async transfers are now in flight. Their completion is
        # tracked via get_finished_jobs() / _maybe_process_finished_jobs().

    def on_new_request(self, req_context: ReqContext) -> RequestOffloadingContext:
        """
        Query each secondary tier for its offload policy preference.

        Returns REQUEST_LEVEL if ANY secondary tier wants request-level.
        Only stores REQUEST_LEVEL tier decisions for use in prepare_store.
        """
        for tier in self.secondary_tiers:
            tier_ctx = tier.on_new_request(req_context)
            if tier_ctx.policy == OffloadPolicy.REQUEST_LEVEL:
                self._request_level_tiers[req_context.req_id].add(tier)

        policy = (
            OffloadPolicy.REQUEST_LEVEL
            if req_context.req_id in self._request_level_tiers
            else OffloadPolicy.BLOCK_LEVEL
        )
        return RequestOffloadingContext(policy=policy)

    def on_request_finished(self, req_context: ReqContext) -> None:
        self.primary_tier.on_request_finished(req_context)
        for tier in self.secondary_tiers:
            tier.on_request_finished(req_context)
        self._request_level_tiers.pop(req_context.req_id, None)
        hit_keys = self._req_hit_keys.pop(req_context.req_id, None)
        if hit_keys:
            self._record_chain(hit_keys)

    def take_events(self) -> Iterable[OffloadingEvent]:
        """
        End-of-step hook: flush deferred work, yield events, reset per-step state.

        Called once per engine step from Scheduler.update_from_output() →
        connector.take_events(). Ensures _maybe_process_finished_jobs() has run
        at least once this step, flushes pending promotions, yields collected
        events, and resets the per-step flag.

        Yields:
            New OffloadingEvents collected since the last call.
        """
        # TODO: Move _flush_pending_promotions() to a dedicated end_of_batch()
        # hook once one exists. For now, take_events() serves as the flush
        # point under the assumption that it is called at the end of each
        # engine step (Scheduler.update_from_output() → connector.take_events()).
        # When the dedicated hook is added, update tests that rely on
        # take_events() to signal end of step.

        self._maybe_process_finished_jobs()

        self._flush_pending_promotions()
        self._flush_pending_cascade()
        self._maybe_write_pin_list()

        # Reset the per-step gate so next step's first call does real work.
        self._processed_jobs_this_step = False

        if self.events is not None:
            yield from self.events
            self.events.clear()

        yield from self.primary_tier.take_events()

    def shutdown(self) -> None:
        """Shutdown all tiers and release resources."""
        for tier in self.secondary_tiers:
            tier.shutdown()
        self.primary_tier.shutdown()
