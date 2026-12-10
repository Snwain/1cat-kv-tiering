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
CLI: --once   single check pass then exit (preview/testing)
     --report analyze the JSONL and print an optimization summary
"""
import argparse
import ctypes
import datetime
import json
import os
import select
import stat as statmod
import struct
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
            if statmod.S_ISREG(st.st_mode):
                out.append((st.st_atime, st.st_size, p))
    out.sort()
    return out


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


def evict(reason):
    t0 = time.time()
    now = time.time()
    pct, used, avail = usage_pct()
    denom = used + avail
    cands = collect()
    last_ev = STATE.get("last_evict_end")
    cycle_s = round(now - last_ev["ts"]) if last_ev else None
    growth_gb = round(used / 2**30 - last_ev["used_gb"], 2) if last_ev else None
    rate = None
    if cycle_s and cycle_s > 60 and growth_gb is not None:
        rate = round(growth_gb / (cycle_s / 3600.0), 3)

    if not cands:
        log("PASS_START reason=%s before=%.1f%% used=%.1fG" % (reason, pct, used / 2**30))
        log("PASS_END deleted=0 note=no_candidates")
        jlog("eviction", reason=reason, dry=DRY, before_pct=round(pct, 1),
             before_used_gb=round(used / 2**30, 2), before_files=0,
             deleted=0, freed_gb=0, after_pct=round(pct, 1), note="no_candidates",
             cycle_s_since_last_evict=cycle_s, write_rate_gb_per_h=rate)
        return

    log("PASS_START reason=%s before=%.1f%% used=%.1fG" % (reason, pct, used / 2**30))
    log("PASS_COLLECT candidates=%d total=%.1fG oldest_atime=%s" % (
        len(cands), sum(c[1] for c in cands) / 2**30,
        datetime.datetime.fromtimestamp(cands[0][0]).isoformat(timespec="seconds")))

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
    pct, _, _ = usage_pct()
    if pct > HIGH:
        evict(reason)


def report():
    evs, snaps = [], []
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
    except OSError as err:
        print("cannot read %s: %s" % (JLOG, err))
        return
    st = os.statvfs(MOUNT)
    total_gb = st.f_blocks * st.f_frsize / 2**30
    print("=== KV pool watchdog report (%s) ===" % now_iso())
    print("disk total: %.0fG" % total_gb)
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
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--report", action="store_true")
    args = ap.parse_args()

    if args.report:
        report()
        return

    if not os.path.ismount(MOUNT):
        log("FATAL %s is not a mountpoint" % MOUNT)
        sys.exit(1)
    if not os.path.isdir(ROOT):
        log("FATAL %s missing" % ROOT)
        sys.exit(1)

    if args.once:
        maybe_snapshot()
        check("once")
        return

    log("STARTUP mount=%s root=%s high=%.0f low=%.0f dry=%s heartbeat=%ss" % (
        MOUNT, ROOT, HIGH, LOW, DRY, HB))
    jlog("startup", mount=MOUNT, root=ROOT, high=HIGH, low=LOW, dry=DRY,
         heartbeat_s=HB, snap_interval_s=SNAP, pid=os.getpid())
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
        else:
            time.sleep(HB)
            check("heartbeat")
            maybe_snapshot()


if __name__ == "__main__":
    main()
