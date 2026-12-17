#!/usr/bin/env python3
"""kv-reuse-audit -- how much of your KV cache is actually being reused?

Reads the OneCat Studio (vLLM) engine /metrics endpoint plus a few local
sources and prints the numbers that matter when you run a 3-tier KV cache
(GPU VRAM -> host RAM -> disk):

  * prompt_tokens_by_source_total  -- the *authoritative* split of prompt
    tokens into local_compute / local_cache_hit / external_kv_transfer.
    The three are mutually exclusive and add up to prompt_tokens_total.
    "external_kv_transfer" already includes blocks that came from disk via a
    promotion through the RAM tier -- there is no separate disk counter.
  * external_prefix_cache_queries/hits -- how often the external tiers were
    asked and how often they answered.
  * kv_offload_total_bytes_total GPU_to_CPU / CPU_to_GPU -- the write and read
    volume of the offload tiers (RAM + disk together).
  * /proc/diskstats for the RAID device -- the only hard evidence of how much
    was really written to / read from the disk tier (page cache can hide
    reads, it cannot hide writes).
  * the on-disk block count, plus optional engine-log counters written by the
    experimental patch set (KV_ADMIT / KV_STATE_CASCADE / KV_PIN /
    KV_LOOKUP_DONE / KV_LOOKUP_VETO).

Run it on the machine that runs the engine, as root (the engine DB and the
KV root are usually root/onecat-only):

    sudo python3 kv-reuse-audit.py
    sudo KV_ROOT=/mnt/nvme-kv/kv-1cat MD_DEV=md127 python3 kv-reuse-audit.py

Everything is read-only. No network calls except 127.0.0.1.
"""
import json, os, re, sqlite3, time, urllib.request
from collections import Counter

DB = os.environ.get("ONECAT_DB", "/var/lib/onecat-studio-data/onecat.db")
KV_ROOT = os.environ.get("KV_ROOT", "/mnt/nvme-kv/kv-1cat")
MD_DEV = os.environ.get("MD_DEV", "md127")
ENGINE_LOG = os.environ.get("ENGINE_LOG", "/var/lib/onecat-studio-data/logs/engine.log")

eng = json.loads(sqlite3.connect("file:%s?mode=ro" % DB, uri=True)
                 .execute("select data from records where bucket='engine' and id='active'").fetchone()[0])
port, key = eng["port"], eng["api_key"]
req = urllib.request.Request("http://127.0.0.1:%d/metrics" % port,
                             headers={"Authorization": "Bearer " + key})
txt = urllib.request.urlopen(req, timeout=30).read().decode()


def g(name, label=None):
    for l in txt.splitlines():
        if l.startswith("#") or not l.startswith("vllm:"):
            continue
        if name in l and (label is None or label in l):
            try:
                return float(l.rsplit(" ", 1)[1])
            except Exception:
                pass
    return 0.0


total = g("prompt_tokens_total")
lc = g("prompt_tokens_by_source_total", "local_compute")
lh = g("prompt_tokens_by_source_total", "local_cache_hit")
ext = g("prompt_tokens_by_source_total", "external_kv_transfer")
q = g("external_prefix_cache_queries_total")
h = g("external_prefix_cache_hits_total")
g2c = g("kv_offload_total_bytes_total", "GPU_to_CPU")
c2g = g("kv_offload_total_bytes_total", "CPU_to_GPU")
n2c = g("kv_offload_size_count", "GPU_to_CPU")
nc2 = g("kv_offload_size_count", "CPU_to_GPU")

print("ENGINE state=%s pid=%s port=%s  t=%s" % (eng["state"], eng["pid"], port, time.strftime("%H:%M:%S")))
print("prompt_tokens_total       %14.0f" % total)
print("  local_cache_hit         %14.0f  %5.1f%%" % (lh, 100 * lh / max(total, 1)))
print("  local_compute           %14.0f  %5.1f%%" % (lc, 100 * lc / max(total, 1)))
print("  external_kv_transfer    %14.0f  %5.1f%%" % (ext, 100 * ext / max(total, 1)))
print("external queries / hits   %14.0f / %.0f = %.2f%%" % (q, h, 100 * h / max(q, 1)))
print("GPU_to_CPU %8.1f GB in %d jobs | CPU_to_GPU %8.1f GB in %d jobs"
      % (g2c / 2**30, n2c, c2g / 2**30, nc2))
print("write per 1k prompt tokens: %.1f KB   read/write ratio %.2f%%"
      % (g2c / max(total, 1) * 1000 / 1024, 100 * c2g / max(g2c, 1)))

rd = wr = 0
for line in open("/proc/diskstats"):
    p = line.split()
    if len(p) > 10 and p[2] == MD_DEV:
        rd, wr = int(p[5]), int(p[9])
print("%s  read %.1f GB   written %.1f GB" % (MD_DEV, rd * 512 / 2**30, wr * 512 / 2**30))

n = sz = 0
for root, ds, fs_ in os.walk(KV_ROOT):
    for f in fs_:
        try:
            n += 1
            sz += os.path.getsize(os.path.join(root, f))
        except OSError:
            pass
print("kv root files %d  %.1f GB" % (n, sz / 2**30))

# --- engine-log counters (only present with the experimental patch set) ---
counts = Counter()
adm = []
if os.path.exists(ENGINE_LOG):
    for l in open(ENGINE_LOG, errors="ignore"):
        if "KV_ADMIT" in l:
            m = re.search(r"keys=(\d+)", l)
            if m:
                adm.append(int(m.group(1)))
        for tag in ("KV_STATE_CASCADE", "KV_PIN ", "KV_LOOKUP_DONE", "KV_LOOKUP_VETO", "KV_BSTATE_STORE"):
            if tag in l:
                counts[tag.strip()] += 1
if adm:
    print("KV_ADMIT events %d blocks %d single %d max %d"
          % (len(adm), sum(adm), sum(1 for a in adm if a == 1), max(adm)))
    print("DIST", sorted(Counter(adm).items(), reverse=True)[:8])
if counts:
    print("log counters", dict(counts))
