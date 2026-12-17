#!/usr/bin/env python3
"""KV Optane pool watermark watchdog (telemetry v2).

Event-driven (inotify) + heartbeat fallback. When /mnt/nvme-kv usage
crosses HIGH_PCT, evict oldest-atime files under kv-1cat until usage
drops to LOW_PCT. Deletion is safe: engine falls back to recompute.

Telemetry (structured JSONL, default /var/log/kv-pool-watchdog.jsonl):
  startup   config echo at service start
  snapshot  periodic (SNAP_INTERVAL) usage, refill rate, ETA to HIGH
  eviction  per-pass detail: before/after water level, deleted count/GB,
            age profile of deleted files, refill cycle since last
            eviction, write rate, cumulative counters
  text LOG keeps legacy PASS_* lines for continuity.

Env: MOUNT ROOT HIGH_PCT LOW_PCT LOG JLOG STATE_FILE DRY_RUN HEARTBEAT SNAP_INTERVAL
     NASWATCH_URL NASWATCH_FALLBACK (optional health push, off by default)
     KEEP_STATE STATE_GROUP_MIN PIN_FILE (v2, experimental tiering patches:
       never evict blocks the engine's pin list asks us to keep; and keep the
       KEEP_STATE most recent state files per Mamba group directory; set
       KEEP_STATE=0 to disable the state-file protection)
CLI: --once   single check pass then exit (preview/testing)
     --report analyze the JSONL and print an optimization summary
     --doctor self-diagnosis: mount, ROOT, engine root_dir match, service,
            eviction history — run this first when "disk full but nothing
            gets deleted"

Optional monitoring push (off by default): set NASWATCH_URL to one or more
comma-separated base URLs and every check pass POSTs pool health
{ts, mounted, mount, md_state, host, pct, used_gb, total_gb, disks[]} to
<url>/api/ingest/kvpool. A watcher on the other end can then alert when the
pool mount disappears — the failure mode where the engine silently writes KV
blocks onto the root filesystem.
"""
import glob
import argparse
import ctypes
import datetime
import json
import os
import select
import stat as statmod
import struct
import subprocess
import sys
import time

MOUNT = os.environ.get("MOUNT", "/mnt/nvme-kv")
ROOT = os.environ.get("ROOT", MOUNT + "/kv-1cat")
HIGH = float(os.environ.get("HIGH_PCT", "80"))
LOW = float(os.environ.get("LOW_PCT", "60"))
LOG = os.environ.get("LOG", "/var/log/kv-pool-watchdog.log")
JLOG = os.environ.get("JLOG", "/var/log/kv-pool-watchdog.jsonl")
STATE_FILE = os.environ.get("STATE_FILE", "/var/lib/kv-pool-watchdog-state.json")
DRY = os.environ.get("DRY_RUN", "") == "1"
HB = float(os.environ.get("HEARTBEAT", "30"))
SNAP = float(os.environ.get("SNAP_INTERVAL", "300"))

# Protect Mamba/linear-attention boundary-state files (any KV group other than
# the full-attention group 0) from LRU eviction: keep the KEEP_STATE most
# recently used state files per group, and evict attention blocks first.
# A boundary state is the key to a whole chain of blocks -- dropping it makes
# every block behind it unhittable. KEEP_STATE=0 restores the old behaviour.
KEEP_STATE = int(os.environ.get("KEEP_STATE", "24"))
STATE_GROUP_MIN = int(os.environ.get("STATE_GROUP_MIN", "1"))
# Keep-list published by the vLLM tiering manager (one block hash per line):
# blocks that proved to be reused, ranked by a decaying score (2h grace,
# 3-day drop, 15GB budget). Pinned files are never eviction candidates.
# PIN_FILE="" disables the feature.
PIN_FILE = os.environ.get("PIN_FILE", ROOT + "/_kv_pin.txt")
# Optional pool-health push (off unless NASWATCH_URL is set): comma-separated base URLs.
NASWATCH_URL = os.environ.get("NASWATCH_URL", "")
NASWATCH_FALLBACK = tuple(u.strip() for u in os.environ.get("NASWATCH_FALLBACK", "").split(",") if u.strip())
_REP_ERR = {"msg": None, "ts": 0.0}

IN_CLOEXEC, IN_NONBLOCK = 0o2000000, 0o4000  # O_CLOEXEC=2^19, O_NONBLOCK=2^11
IN_CREATE, IN_MOVED_TO, IN_DELETE = 0x100, 0x80, 0x200
IN_DELETE_SELF, IN_MOVE_SELF = 0x400, 0x800
DIR_MASK = IN_CREATE | IN_MOVED_TO | IN_DELETE | IN_DELETE_SELF | IN_MOVE_SELF

libc = ctypes.CDLL(None, use_errno=True)  # process already has glibc loaded
libc.inotify_add_watch.restype = ctypes.c_int
libc.inotify_add_watch.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32]
libc.inotify_init1.restype = ctypes.c_int
libc.inotify_init1.argtypes = [ctypes.c_int]
WATCHES_DEGRADED = False


def now_iso():
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


def log(msg):
    line = "%s %s" % (now_iso(), msg)
    print(line, flush=True)
    try:
        with open(LOG, "a") as f:
            f.write(line + "\n")
    except OSError as e:
        print("log write failed: %s" % e, flush=True)


def jlog(event, **fields):
    rec = {"ts": now_iso(), "event": event}
    rec.update(fields)
    try:
        with open(JLOG, "a") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except OSError as e:
        print("jlog write failed: %s" % e, flush=True)


def md_states():
    """把 /proc/mdstat 里的 md 设备状态压成 md127:active 之类，给 naswatch 告警用。"""
    out = []
    try:
        with open("/proc/mdstat") as f:
            for line in f:
                if line.startswith("md"):
                    dev, _, rest = line.partition(":")
                    toks = rest.split()
                    out.append("%s:%s" % (dev.strip(), toks[0] if toks else "unknown"))
    except OSError:
        pass
    return ",".join(out) or "none"


def disk_temps():
    """KV 池盘（4 块傲腾）的温度：/sys/class/hwmon 里 name==nvme 的 temp1，按控制器名对到块设备。"""
    temps = {}
    try:
        for h in sorted(os.listdir("/sys/class/hwmon")):
            base = os.path.join("/sys/class/hwmon", h)
            try:
                with open(os.path.join(base, "name")) as f:
                    if f.read().strip() != "nvme":
                        continue
                ctl = os.path.basename(os.readlink(os.path.join(base, "device")))
                with open(os.path.join(base, "temp1_input")) as f:
                    temps[ctl] = round(int(f.read().strip()) / 1000.0, 1)
            except (OSError, ValueError):
                continue
    except OSError:
        pass
    out = []
    try:
        blocks = sorted(n for n in os.listdir("/sys/block") if n.startswith("nvme"))
    except OSError:
        blocks = []
    for n in blocks:
        i = n.find("n", 4)
        if i < 0:
            continue
        ctl = n[:i]
        if ctl not in temps:
            continue
        rec = {"dev": n, "temp_c": temps[ctl], "controller": ctl}
        for key, path in (("serial", "device/serial"), ("model", "device/model")):
            try:
                with open("/sys/block/%s/%s" % (n, path)) as f:
                    rec[key] = f.read().strip()
            except OSError:
                pass
        try:
            with open("/sys/block/%s/size" % n) as f:
                rec["size_gb"] = round(int(f.read().strip()) * 512 / 2**30, 1)
        except (OSError, ValueError):
            pass
        out.append(rec)
    return out


def report_state(mounted=None):
    """把 KV 池挂载状态推给 naswatch（告警出口，走 QQ）。上报失败绝不影响驱逐。"""
    import urllib.request
    if mounted is None:
        mounted = os.path.ismount(MOUNT)
    rec = {"ts": int(time.time()), "mounted": bool(mounted), "mount": MOUNT,
           "md_state": md_states(), "host": os.uname()[1]}
    rec["disks"] = disk_temps()
    if mounted:
        try:
            pct, used, avail = usage_pct()
            rec["pct"] = round(pct, 1)
            rec["used_gb"] = round(used / 2**30, 2)
            rec["total_gb"] = round((used + avail) / 2**30, 1)
        except OSError as e:
            rec["err"] = str(e)[:200]
    bases = [u.strip().rstrip("/") for u in NASWATCH_URL.split(",") if u.strip()]
    for b in NASWATCH_FALLBACK:
        if b not in bases:
            bases.append(b)
    if not bases:
        return
    body = json.dumps(rec).encode()
    last = None
    for base in bases:
        try:
            req = urllib.request.Request(
                base + "/api/ingest/kvpool", data=body,
                headers={"Content-Type": "application/json"})
            urllib.request.urlopen(req, timeout=5).read()
            _REP_ERR["msg"] = None
            return
        except Exception as e:
            last = e
    msg = str(last)[:200]
    if msg != _REP_ERR["msg"] or time.time() - _REP_ERR["ts"] > 1800:
        _REP_ERR["msg"] = msg
        _REP_ERR["ts"] = time.time()
        log("WARN naswatch report failed: %s" % msg)


def load_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_state():
    try:
        with open(STATE_FILE, "w") as f:
            json.dump(STATE, f)
    except OSError as e:
        print("state save failed: %s" % e, flush=True)


def usage_pct():
    st = os.statvfs(MOUNT)
    total = st.f_blocks * st.f_frsize
    free = st.f_bfree * st.f_frsize
    avail = st.f_bavail * st.f_frsize
    used = total - free
    denom = used + avail
    return (100.0 * used / denom if denom else 0.0), used, avail


def collect():
    out = []
    for dirpath, _dirs, files in os.walk(ROOT):
        for fn in files:
            p = os.path.join(dirpath, fn)
            try:
                st = os.stat(p, follow_symlinks=False)
            except OSError:
                continue
            # only block files: skip _kv_pin.txt, *.tmp and config.json
            if fn.endswith(".bin") and statmod.S_ISREG(st.st_mode):
                out.append((st.st_atime, st.st_size, p))
    out.sort()
    return out


def group_of(path):
    """KV group index parsed from the ..._g<N>/ directory name, -1 if unknown."""
    b = os.path.basename(os.path.dirname(path))
    i = b.rfind("_g")
    if i < 0:
        return -1
    try:
        return int(b[i + 2:])
    except ValueError:
        return -1


def load_pin_hashes():
    """Block hashes the manager asked us to keep (empty set if unavailable).

    The tiering manager runs one instance per KV group and each writes its own
    list (_kv_pin_g0.txt, _kv_pin_g2.txt, ...), so merge every pin file found
    under ROOT. PIN_FILE is kept for the single-list case.
    """
    paths = []
    if PIN_FILE:
        paths.append(PIN_FILE)
    try:
        paths.extend(sorted(glob.glob(ROOT + "/_kv_pin*.txt")))
    except Exception:
        pass
    pins = set()
    for p in paths:
        try:
            with open(p, "r") as f:
                pins.update(ln.strip() for ln in f
                            if ln.strip() and not ln.startswith("#"))
        except OSError:
            continue
    return pins


def apply_pins(cands):
    """Drop pinned files from the eviction candidates.

    The pin list is written by the vLLM tiering manager: blocks that were
    actually reused (decaying score, 2h grace, 3-day drop, byte budget).
    They stay on disk until the manager unpins them.
    """
    pins = load_pin_hashes()
    if not pins:
        return cands, 0
    out, kept = [], 0
    for c in cands:
        if os.path.basename(c[2])[:-4] in pins:
            kept += 1
        else:
            out.append(c)
    return out, kept


def partition(cands):
    """Eviction order: attention blocks first (oldest atime first), then state
    files -- and only those beyond the KEEP_STATE most recently used per group."""
    if KEEP_STATE <= 0:
        return cands, 0
    first, states = [], []
    for c in cands:
        (states if group_of(c[2]) >= STATE_GROUP_MIN else first).append(c)
    states.sort(key=lambda c: c[0], reverse=True)
    kept, evictable = {}, []
    for c in states:
        g = group_of(c[2])
        n = kept.get(g, 0)
        if n < KEEP_STATE:
            kept[g] = n + 1
        else:
            evictable.append(c)
    evictable.sort(key=lambda c: c[0])
    return first + evictable, len(states) - len(evictable)


def prune_empty_dirs():
    for dirpath, dirnames, _files in os.walk(ROOT, topdown=False):
        for d in dirnames:
            try:
                os.rmdir(os.path.join(dirpath, d))
            except OSError:
                pass


def age_buckets(ages):
    b = {"lt1h": 0, "1to6h": 0, "6to24h": 0, "gt24h": 0}
    for a in ages:
        if a < 1:
            b["lt1h"] += 1
        elif a < 6:
            b["1to6h"] += 1
        elif a < 24:
            b["6to24h"] += 1
        else:
            b["gt24h"] += 1
    return b


STATE = load_state()
MONITOR_ONLY = False      # True when ROOT was missing at startup: track usage, evict nothing
LAST_NC_WARN = 0.0        # rate-limit for the loud no-candidates warning
NC_WARN_COOLDOWN = 300.0  # seconds between full loud warnings


def loud_no_candidates(pct, used_gb, reason):
    """Disk is above HIGH but ROOT holds nothing evictable — almost always a
    ROOT/engine mismatch (engine writes KV somewhere else) or the engine not
    writing here at all. Make it LOUD instead of an INFO line nobody reads."""
    global LAST_NC_WARN
    root_exists = os.path.isdir(ROOT)
    try:
        top = sorted(os.listdir(MOUNT))[:40]
    except OSError as e:
        top = ["<listdir failed: %s>" % e]
    if time.time() - LAST_NC_WARN < NC_WARN_COOLDOWN:
        log("WARN no_candidates_high_usage pct=%.1f%% root=%s exists=%s (repeat suppressed, full WARN every %ds)" % (
            pct, ROOT, root_exists, int(NC_WARN_COOLDOWN)))
        return
    LAST_NC_WARN = time.time()
    log("WARN no_candidates_high_usage: %.1f%% used (threshold %.0f%%) but %s has ZERO evictable files" % (
        pct, HIGH, ROOT))
    log("WARN root_exists=%s mount_top_level=%s" % (root_exists, top))
    log("WARN the engine is NOT writing KV under ROOT (or writes elsewhere): run 'sudo python3 kv-pool-watchdog.py --doctor' to compare the engine's --kv-transfer-config root_dir with ROOT, point ROOT at the engine's directory, and restart the watchdog")
    jlog("no_candidates_high_usage", pct=round(pct, 1), used_gb=round(used_gb, 2),
         root=ROOT, root_exists=root_exists, mount_top_level=top, reason=reason,
         hint="engine root_dir mismatch or engine not writing here; run --doctor")


def evict(reason):
    t0 = time.time()
    now = time.time()
    pct, used, avail = usage_pct()
    denom = used + avail
    raw = collect()
    cands0, pin_kept = apply_pins(raw)
    cands, state_kept = partition(cands0)
    last_ev = STATE.get("last_evict_end")
    cycle_s = round(now - last_ev["ts"]) if last_ev else None
    growth_gb = round(used / 2**30 - last_ev["used_gb"], 2) if last_ev else None
    rate = None
    if cycle_s and cycle_s > 60 and growth_gb is not None:
        rate = round(growth_gb / (cycle_s / 3600.0), 3)

    if not cands:
        log("PASS_START reason=%s before=%.1f%% used=%.1fG" % (reason, pct, used / 2**30))
        if pin_kept:
            log("PASS_PIN pin_kept=%d note=all_remaining_files_are_pinned" % pin_kept)
        if pct > HIGH:
            loud_no_candidates(pct, used / 2**30, reason)
        else:
            log("PASS_END deleted=0 note=no_candidates")
        jlog("eviction", reason=reason, dry=DRY, before_pct=round(pct, 1),
             before_used_gb=round(used / 2**30, 2), before_files=0,
             deleted=0, freed_gb=0, after_pct=round(pct, 1),
             note="no_candidates_high_usage" if pct > HIGH else "no_candidates",
             cycle_s_since_last_evict=cycle_s, write_rate_gb_per_h=rate)
        return

    log("PASS_START reason=%s before=%.1f%% used=%.1fG" % (reason, pct, used / 2**30))
    log("PASS_COLLECT candidates=%d total=%.1fG oldest_atime=%s state_kept=%d pin_kept=%d" % (
        len(cands), sum(c[1] for c in cands) / 2**30,
        datetime.datetime.fromtimestamp(cands[0][0]).isoformat(timespec="seconds"),
        state_kept, pin_kept))

    # simulate cutoff with CONSTANT denominator (deleted bytes move used->avail)
    cutoff, cum, sim_used = len(cands), 0, used
    for i, (at, sz, p) in enumerate(cands, 1):
        sim_used -= sz
        cum += sz
        if 100.0 * sim_used / denom <= LOW:
            cutoff = i
            break

    if DRY:
        k = min(cutoff, len(cands))
        dry_ages = [(now - cands[i][0]) / 3600.0 for i in range(k)]
        log("DRY_RUN would_delete=%d freed~=%.1fG after~=%.1f%%" % (
            k, cum / 2**30, 100.0 * (used - cum) / denom))
        for at, sz, p in cands[:min(k, 3)] + cands[max(k - 3, 0):k]:
            log("DRY_RUN sample atime=%s size=%.1fM path=%s" % (
                datetime.datetime.fromtimestamp(at).isoformat(timespec="seconds"),
                sz / 2**20, p))
        log("DRY_RUN_END nothing_deleted=true")
        jlog("eviction", reason=reason, dry=True, before_pct=round(pct, 1),
             before_used_gb=round(used / 2**30, 2), before_files=len(cands),
             candidate_gb=round(sum(c[1] for c in cands) / 2**30, 2),
             cutoff_files=k, would_delete=k, would_free_gb=round(cum / 2**30, 2),
             would_after_pct=round(100.0 * (used - cum) / denom, 1),
             del_oldest_age_h=round(max(dry_ages), 2) if dry_ages else None,
             del_newest_age_h=round(min(dry_ages), 2) if dry_ages else None,
             del_age_buckets=age_buckets(dry_ages),
             cycle_s_since_last_evict=cycle_s, write_rate_gb_per_h=rate,
             duration_s=round(time.time() - t0, 2))
        return

    deleted = freed = 0
    del_ages = []
    for at, sz, p in cands:
        if deleted >= cutoff:
            break
        try:
            os.remove(p)
            deleted += 1
            freed += sz
            del_ages.append((now - at) / 3600.0)
        except OSError as e:
            log("EVICT_ERR path=%s err=%s" % (p, e))
        if deleted % 25 == 0:
            nowp, _, _ = usage_pct()
            if nowp <= LOW:
                break
    prune_empty_dirs()
    after, after_used, _ = usage_pct()

    STATE["cum_evictions"] = STATE.get("cum_evictions", 0) + 1
    STATE["cum_deleted"] = STATE.get("cum_deleted", 0) + deleted
    STATE["cum_freed_gb"] = round(STATE.get("cum_freed_gb", 0.0) + freed / 2**30, 2)
    STATE["last_evict_end"] = {"ts": now, "used_gb": round(after_used / 2**30, 2),
                               "pct": round(after, 1)}
    save_state()

    log("PASS_END deleted=%d freed=%.1fG after=%.1f%% dry=%s" % (
        deleted, freed / 2**30, after, DRY))
    jlog("eviction", reason=reason, dry=False,
         before_pct=round(pct, 1), before_used_gb=round(used / 2**30, 2),
         before_files=len(cands),
         candidate_gb=round(sum(c[1] for c in cands) / 2**30, 2),
         cutoff_files=cutoff, deleted=deleted, freed_gb=round(freed / 2**30, 2),
         after_pct=round(after, 1), after_used_gb=round(after_used / 2**30, 2),
         del_oldest_age_h=round(max(del_ages), 2) if del_ages else None,
         del_newest_age_h=round(min(del_ages), 2) if del_ages else None,
         del_age_buckets=age_buckets(del_ages),
         cycle_s_since_last_evict=cycle_s, write_rate_gb_per_h=rate,
         duration_s=round(time.time() - t0, 2),
         cum_evictions=STATE["cum_evictions"], cum_deleted=STATE["cum_deleted"],
         cum_freed_gb=STATE["cum_freed_gb"])


def maybe_snapshot():
    now = time.time()
    ls = STATE.get("last_snap")
    if ls and now - ls.get("ts", 0) < SNAP:
        return
    pct, used, avail = usage_pct()
    denom = used + avail
    nfiles = len(collect())
    used_gb = used / 2**30
    rate = None
    if ls and ls.get("ts"):
        dt_h = (now - ls["ts"]) / 3600.0
        if dt_h > 0:
            rate = round((used_gb - ls.get("used_gb", used_gb)) / dt_h, 3)
    gb_to_high = round(max(0.0, (HIGH / 100.0 * denom - used)) / 2**30, 2)
    eta_h = round(gb_to_high / rate, 1) if (rate and rate > 0.001) else None
    ev = STATE.get("last_evict_end")
    jlog("snapshot", pct=round(pct, 2), used_gb=round(used_gb, 2), files=nfiles,
         rate_gb_per_h=rate, gb_to_high=gb_to_high, eta_high_h=eta_h,
         hours_since_last_evict=round((now - ev["ts"]) / 3600.0, 2) if ev else None,
         growth_since_last_evict_gb=round(used_gb - ev["used_gb"], 2) if ev else None)
    STATE["last_snap"] = {"ts": now, "used_gb": used_gb, "pct": round(pct, 1)}
    save_state()


def check(reason):
    global MONITOR_ONLY
    if MONITOR_ONLY and os.path.isdir(ROOT):
        MONITOR_ONLY = False
        log("ROOT %s appeared — resuming eviction" % ROOT)
        jlog("root_appeared", root=ROOT)
    pct, _, _ = usage_pct()
    if pct > HIGH:
        evict(reason)


def report():
    evs, snaps, starts, ncs = [], [], [], []
    try:
        with open(JLOG) as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if rec.get("event") == "eviction":
                    evs.append(rec)
                elif rec.get("event") == "snapshot":
                    snaps.append(rec)
                elif rec.get("event") == "startup":
                    starts.append(rec)
                elif rec.get("event") == "no_candidates_high_usage":
                    ncs.append(rec)
    except OSError as err:
        print("cannot read %s: %s" % (JLOG, err))
        return
    st = os.statvfs(MOUNT)
    total_gb = st.f_blocks * st.f_frsize / 2**30
    print("=== KV pool watchdog report (%s) ===" % now_iso())
    print("disk total: %.0fG" % total_gb)
    if starts and starts[-1].get("monitor_only"):
        print("WARNING: last startup was MONITOR-ONLY (ROOT %s missing at startup) — "
              "watchdog is NOT evicting; fix ROOT and restart (see --doctor)" % starts[-1].get("root"))
    if ncs:
        last_nc = ncs[-1]
        print("WARNING: %d no_candidates_high_usage events — disk exceeded HIGH with "
              "nothing evictable under ROOT (last %s, root_exists=%s). Run --doctor." % (
                  len(ncs), last_nc.get("ts"), last_nc.get("root_exists")))
    if snaps:
        s = snaps[-1]
        print("now: %.1f%% used=%.1fG files=%s (snapshot %s)" % (
            s.get("pct") or 0, s.get("used_gb") or 0, s.get("files"), s.get("ts")))
    pos = [s["rate_gb_per_h"] for s in snaps if (s.get("rate_gb_per_h") or 0) > 0]
    if pos:
        avg = sum(pos) / len(pos)
        days = total_gb * 0.99 / avg if avg > 0 else 0
        print("refill rate: avg %.2f GB/h (n=%d, max %.2f) -> disk holds ~%.0f days of writes" % (
            avg, len(pos), max(pos), days))
    real = [e for e in evs if not e.get("dry")]
    print("evictions: %d real, %d dry-run" % (len(real), len(evs) - len(real)))
    for i, e in enumerate(evs, 1):
        cyc = e.get("cycle_s_since_last_evict")
        print("  #%d %s%s before=%.1f%% del=%s freed=%sG after=%.1f%% cycle=%s rate=%s newest_del_age=%sh buckets=%s" % (
            i, e.get("ts"), "(dry)" if e.get("dry") else "",
            e.get("before_pct") or 0,
            e.get("deleted", e.get("would_delete")),
            e.get("freed_gb", e.get("would_free_gb")),
            e.get("after_pct", e.get("would_after_pct")) or 0,
            ("%.1fh" % (cyc / 3600.0)) if cyc else "-",
            e.get("write_rate_gb_per_h") if e.get("write_rate_gb_per_h") is not None else "-",
            e.get("del_newest_age_h") if e.get("del_newest_age_h") is not None else "-",
            e.get("del_age_buckets") or {}))
    cycles = [e["cycle_s_since_last_evict"] for e in real if e.get("cycle_s_since_last_evict")]
    if cycles:
        avg_h = sum(cycles) / len(cycles) / 3600.0
        print("avg refill cycle: %.1f h" % avg_h)
        if avg_h < 2:
            print("NOTE cycle<2h: evictions too frequent -> consider raising LOW or widening HIGH-LOW gap")
    ages = [e["del_newest_age_h"] for e in real if e.get("del_newest_age_h") is not None]
    if ages:
        print("newest-deleted age avg: %.1f h (cache younger than this was swept at eviction)" % (sum(ages) / len(ages)))
    young = sum((e.get("del_age_buckets") or {}).get("lt1h", 0) for e in real)
    tot = sum(sum((e.get("del_age_buckets") or {}).values()) for e in real)
    if tot:
        verdict = "CHURN: young cache swept, CPU tier may be too small" if young / tot > 0.5 else "mostly old cache swept, healthy"
        print("deleted age mix: %d/%d files <1h old -> %s" % (young, tot, verdict))
    if real:
        last = real[-1]
        print("cumulative: evictions=%s deleted=%s freed=%sG" % (
            last.get("cum_evictions"), last.get("cum_deleted"), last.get("cum_freed_gb")))


def find_engine_root_dirs():
    """Scan /proc for engine processes and extract fs secondary_tier root_dir
    values from their --kv-transfer-config JSON. Returns [(pid, cmdline_head,
    [root_dirs, ...]), ...]. /proc/<pid>/cmdline is world-readable, so this
    works even when the engine runs as another user."""
    found = []
    try:
        pids = [p for p in os.listdir("/proc") if p.isdigit()]
    except OSError:
        return found
    for pid in pids:
        try:
            with open("/proc/%s/cmdline" % pid, "rb") as f:
                raw = f.read()
        except OSError:
            continue
        args = [a.decode(errors="replace") for a in raw.split(b"\0") if a]
        if not args:
            continue
        if not any("vllm" in a or "kv-transfer-config" in a for a in args):
            continue
        roots = []
        for i, a in enumerate(args):
            cfg_str = None
            if a == "--kv-transfer-config" and i + 1 < len(args):
                cfg_str = args[i + 1]
            elif a.startswith("--kv-transfer-config="):
                cfg_str = a.split("=", 1)[1]
            if not cfg_str:
                continue
            try:
                cfg = json.loads(cfg_str)
            except ValueError:
                continue
            extra = cfg.get("kv_connector_extra_config") or {}
            for tier in extra.get("secondary_tiers") or []:
                if isinstance(tier, dict) and tier.get("type") == "fs" and tier.get("root_dir"):
                    roots.append(str(tier["root_dir"]))
        found.append((pid, " ".join(args[:6]), roots))
    return found


def doctor():
    """Self-diagnosis for the 'disk full but nothing gets deleted' failure
    mode. Checks mount, ROOT, engine root_dir match, service state, and
    eviction history; prints a verdict and exits non-zero when broken."""
    print("=== kv-pool-watchdog doctor (%s) ===" % now_iso())
    print("config: MOUNT=%s ROOT=%s HIGH=%s%% LOW=%s%%" % (MOUNT, ROOT, HIGH, LOW))
    problems = []

    # [1] mount + usage
    mounted = os.path.ismount(MOUNT)
    try:
        st = os.statvfs(MOUNT)
        total = st.f_blocks * st.f_frsize / 2**30
        used = (st.f_blocks - st.f_bfree) * st.f_frsize / 2**30
        pct = 100.0 * (st.f_blocks - st.f_bfree) / st.f_blocks if st.f_blocks else 0.0
        print("[1] mount %s: %s, %.0fG total, %.1fG used (%.1f%%)" % (
            MOUNT, "MOUNTED" if mounted else "NOT a mountpoint", total, used, pct))
        if not mounted:
            problems.append("%s is not a mountpoint — the KV pool filesystem is not "
                            "mounted; fix fstab/mount first (watchdog exits until then)" % MOUNT)
    except OSError as e:
        print("[1] mount %s: UNREADABLE (%s)" % (MOUNT, e))
        problems.append("statvfs(%s) failed: %s" % (MOUNT, e))

    # [2] ROOT contents
    root_exists = os.path.isdir(ROOT)
    nfiles = size = 0
    if root_exists:
        for dirpath, _dirs, files in os.walk(ROOT):
            for fn in files:
                try:
                    st2 = os.stat(os.path.join(dirpath, fn), follow_symlinks=False)
                except OSError:
                    continue
                if statmod.S_ISREG(st2.st_mode):
                    nfiles += 1
                    size += st2.st_size
        print("[2] root %s: EXISTS, %d files, %.1fG" % (ROOT, nfiles, size / 2**30))
    else:
        print("[2] root %s: MISSING (watchdog runs monitor-only until it appears)" % ROOT)
        try:
            print("    %s top level: %s" % (MOUNT, sorted(os.listdir(MOUNT))[:40]))
        except OSError:
            pass

    # [3] engine process + root_dir match
    eng = find_engine_root_dirs()
    if eng:
        for pid, head, roots in eng:
            print("[3] engine pid %s: %s" % (pid, head))
            if roots:
                for r in roots:
                    match = os.path.realpath(r) == os.path.realpath(ROOT)
                    print("    fs tier root_dir=%s -> %s" % (r, "MATCHES ROOT" if match else "MISMATCH"))
                    if not match:
                        problems.append("engine writes KV to %s but the watchdog watches %s — "
                                        "set ROOT=%s (Environment=ROOT= in the unit or "
                                        "/etc/default/kv-pool-watchdog) and restart" % (r, ROOT, r))
            else:
                print("    no fs secondary_tiers in its --kv-transfer-config "
                      "(engine is not tiering KV to disk — check --kv-offloading-size)")
    else:
        print("[3] engine process: NOT FOUND — nothing is writing KV tiered files right now")

    # [4] service state
    try:
        out = subprocess.run(["systemctl", "is-active", "kv-pool-watchdog.service"],
                             capture_output=True, text=True, timeout=5)
        active = (out.stdout or "").strip() or (out.stderr or "").strip() or "unknown"
        print("[4] watchdog service: %s" % active)
        if active != "active":
            problems.append("kv-pool-watchdog.service is '%s' — check "
                            "'journalctl -u kv-pool-watchdog.service -n 20'" % active)
    except (OSError, subprocess.SubprocessError):
        print("[4] watchdog service: systemctl unavailable (skipped)")

    # [5] eviction history
    evs, ncs = [], []
    try:
        with open(JLOG) as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if rec.get("event") == "eviction":
                    evs.append(rec)
                elif rec.get("event") == "no_candidates_high_usage":
                    ncs.append(rec)
    except OSError:
        pass
    real = [e for e in evs if not e.get("dry") and (e.get("deleted") or 0) > 0]
    if real:
        last = real[-1]
        print("[5] last eviction: %s deleted=%s freed=%sG after=%s%% (cumulative %s evictions, %sG freed)" % (
            last.get("ts"), last.get("deleted"), last.get("freed_gb"),
            last.get("after_pct"), last.get("cum_evictions"), last.get("cum_freed_gb")))
    else:
        print("[5] no successful eviction recorded in %s" % JLOG)
        if root_exists and nfiles == 0:
            problems.append("zero KV files under ROOT and no eviction ever ran — the engine "
                            "may not be tiering to this disk (see [3])")
    if ncs:
        print("[5b] %d no_candidates_high_usage events (disk full, nothing evictable) — last: %s" % (
            len(ncs), ncs[-1].get("ts")))
        problems.append("history contains no_candidates_high_usage events — ROOT/engine "
                        "mismatch is the usual cause; run --doctor after fixing")

    print()
    if problems:
        print("VERDICT: FAIL (%d problem(s))" % len(problems))
        for p in problems:
            print("  - %s" % p)
        sys.exit(1)
    print("VERDICT: PASS — mount, ROOT, engine root_dir, service and eviction history are consistent")


def add_subtree(fd, watches):
    global WATCHES_DEGRADED
    added = 0
    for dirpath, dirnames, _files in os.walk(ROOT):
        if dirpath in watches.values():
            continue
        wd = libc.inotify_add_watch(fd, dirpath.encode(), DIR_MASK)
        if wd == -1:
            if ctypes.get_errno() == 28:
                WATCHES_DEGRADED = True
                log("WATCH_WARN inotify limit reached; heartbeat-only mode")
            continue
        watches[wd] = dirpath
        added += 1
    return added


def main():
    global MONITOR_ONLY
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--report", action="store_true")
    ap.add_argument("--doctor", action="store_true")
    args = ap.parse_args()

    if args.report:
        report()
        return
    if args.doctor:
        doctor()
        return

    if not os.path.ismount(MOUNT):
        log("FATAL %s is not a mountpoint — the KV pool filesystem is not mounted; "
            "check fstab/mount (systemd keeps retrying via Restart=always)" % MOUNT)
        report_state(False)
        sys.exit(1)
    if not os.path.isdir(ROOT):
        MONITOR_ONLY = True
        log("WARN %s missing — starting in MONITOR-ONLY mode (usage tracked, no "
            "eviction until the engine creates it). If the engine writes KV "
            "elsewhere, point ROOT at that directory — see --doctor." % ROOT)

    if args.once:
        maybe_snapshot()
        check("once")
        return

    log("STARTUP mount=%s root=%s high=%.0f low=%.0f dry=%s heartbeat=%ss monitor_only=%s" % (
        MOUNT, ROOT, HIGH, LOW, DRY, HB, MONITOR_ONLY))
    jlog("startup", mount=MOUNT, root=ROOT, high=HIGH, low=LOW, dry=DRY,
         heartbeat_s=HB, snap_interval_s=SNAP, monitor_only=MONITOR_ONLY, pid=os.getpid())
    check("startup")
    maybe_snapshot()
    fd = libc.inotify_init1(IN_CLOEXEC | IN_NONBLOCK)
    if fd == -1:
        log("FATAL inotify_init1 failed; heartbeat-only mode")
        fd = -1
    watches = {}
    if fd != -1:
        log("WATCH_ADDED dirs=%d" % add_subtree(fd, watches))

    while True:
        if fd != -1:
            r, _, _ = select.select([fd], [], [], HB)
            if r:
                new_dirs = []
                try:
                    while True:
                        try:
                            data = os.read(fd, 65536)
                        except BlockingIOError:
                            break
                        if not data:
                            break
                        off = 0
                        while off + 16 <= len(data):
                            wd, mask, _cookie, nlen = struct.unpack_from("iIII", data, off)
                            off += 16
                            name = data[off:off + nlen].rstrip(b"\0").decode(errors="replace")
                            off += nlen
                            base = watches.get(wd, ROOT)
                            full = os.path.join(base, name) if name else base
                            if mask & (IN_CREATE | IN_MOVED_TO) and os.path.isdir(full):
                                new_dirs.append(full)
                except OSError as e:
                    log("INOTIFY_ERR err=%s; degraded to heartbeat" % e)
                    fd = -1
                for d in new_dirs:
                    if fd != -1:
                        add_subtree(fd, watches)
            check("event" if r else "heartbeat")
            maybe_snapshot()
            report_state()
        else:
            time.sleep(HB)
            check("heartbeat")
            maybe_snapshot()
            report_state()


if __name__ == "__main__":
    main()

