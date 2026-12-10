#!/usr/bin/env python3
"""configure-kv-tiering.py — wire a 1Cat Studio (vLLM) profile to the
GPU VRAM -> host RAM -> disk KV-cache tiers.

The engine gets its disk tier from the profile's extra_args:

    --kv-offloading-size <GiB>        host-RAM tier size (native backend)
    --kv-offloading-backend native
    --kv-transfer-config <JSON>       TieringOffloadingSpec + fs secondary tier

This script edits the profile record in the 1Cat Studio SQLite database
idempotently: it strips any previous copy of those three flags, appends the
new ones, and keeps a timestamped backup of the old record JSON.

Usage:
    sudo python3 configure-kv-tiering.py --list
    sudo python3 configure-kv-tiering.py --profile-id <ID> --size-gib 32 \
        --kv-root /mnt/nvme-kv/kv-1cat
    sudo python3 configure-kv-tiering.py --profile-id <ID> --restore <backup.json>
    python3 configure-kv-tiering.py --profile-id <ID> --dry-run

Safety:
  * The profile JSON is backed up before every write (default:
    <db-dir>/kv-tiering-backups/).
  * --restore puts a backup back verbatim.
  * Schema validation (Profile.model_validate) runs in a subprocess when the
    1Cat Studio backend is importable; a validation failure aborts the write.

After writing, restart the engine (1Cat Studio UI, or its inference load API).
The profile identity hash includes extra_args, so the restart always picks the
new configuration up. Then check the engine log for:

    Creating v1 connector with name: OffloadingConnector
    Creating offloading spec with name: TieringOffloadingSpec
"""

import argparse
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time

DEFAULT_DB = "/var/lib/onecat-studio-data/onecat.db"
DEFAULT_STUDIO_BACKEND = "/opt/onecat-studio/studio/backend"
KV_FLAGS = ("--kv-offloading-size", "--kv-offloading-backend", "--kv-transfer-config")


def die(msg):
    print(f"ERROR: {msg}", file=sys.stderr)
    sys.exit(1)


def open_db(path):
    if not os.path.exists(path):
        die(f"database not found: {path} (override with --db)")
    try:
        con = sqlite3.connect(path)
    except sqlite3.Error as e:
        die(f"cannot open {path}: {e}")
    return con


def fetch_profiles(con):
    rows = con.execute(
        "SELECT id, data FROM records WHERE bucket='profiles'"
    ).fetchall()
    out = []
    for pid, data in rows:
        try:
            p = json.loads(data)
        except (TypeError, json.JSONDecodeError):
            p = {}
        name = p.get("name") or p.get("display_name") or p.get("title") or ""
        out.append((pid, name, p))
    return out


def current_kv_flags(extra_args):
    """Return the KV trio as currently stored (list of (flag, value|None))."""
    found = []
    i = 0
    args = list(extra_args or [])
    while i < len(args):
        if args[i] in KV_FLAGS:
            val = args[i + 1] if i + 1 < len(args) and not args[i + 1].startswith("--") else None
            found.append((args[i], val))
            i += 2 if val is not None else 1
        else:
            i += 1
    return found


def strip_kv_flags(extra_args):
    """Remove the KV trio (and their values) from extra_args, idempotently."""
    cur = list(extra_args or [])
    skip = set()
    for i, a in enumerate(cur):
        if a in KV_FLAGS:
            skip.add(a)
            if i + 1 < len(cur) and not cur[i + 1].startswith("--"):
                skip.add(cur[i + 1])
    return [a for a in cur if a not in skip]


def build_new_flags(size_gib, backend, policy, spec, kv_root):
    kvt = json.dumps(
        {
            "kv_load_failure_policy": policy,
            "kv_connector_extra_config": {
                "spec_name": spec,
                "secondary_tiers": [{"type": "fs", "root_dir": kv_root}],
            },
        },
        separators=(",", ":"),
    )
    return [
        "--kv-offloading-size", str(size_gib),
        "--kv-offloading-backend", backend,
        "--kv-transfer-config", kvt,
    ]


def validate_profile(profile, studio_backend, studio_home):
    """Validate via the product's own schemas in a subprocess. Returns
    True/False, or None when validation could not run (skipped)."""
    if not studio_backend or not os.path.isdir(studio_backend):
        return None
    code = (
        "import sys, json;"
        f"sys.path.insert(0, {studio_backend!r});"
        "from onecat.schemas import Profile;"
        "Profile.model_validate(json.loads(sys.stdin.read()));"
        "print('OK')"
    )
    env = dict(os.environ)
    if studio_home:
        env.setdefault("ONECAT_STUDIO_HOME", studio_home)
    try:
        r = subprocess.run(
            [sys.executable, "-c", code],
            input=json.dumps(profile),
            capture_output=True, text=True, timeout=60, env=env,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        print(f"WARN: schema validation could not run ({e}) — skipping", file=sys.stderr)
        return None
    if r.returncode == 0 and "OK" in r.stdout:
        return True
    tail = (r.stderr or r.stdout or "").strip().splitlines()
    print(f"WARN: schema validation output:\n  " + "\n  ".join(tail[-6:]), file=sys.stderr)
    return False


def do_restore(con, profile_id, backup_path, dry_run):
    if not os.path.exists(backup_path):
        die(f"backup not found: {backup_path}")
    with open(backup_path, encoding="utf-8") as f:
        data = f.read()
    json.loads(data)  # sanity
    row = con.execute(
        "SELECT 1 FROM records WHERE bucket='profiles' AND id=?", (profile_id,)
    ).fetchone()
    if row is None:
        die(f"profile {profile_id} not in database")
    if dry_run:
        print(f"[dry-run] would restore profile {profile_id} from {backup_path}")
        return
    con.execute(
        "UPDATE records SET data=?, updated=? WHERE bucket='profiles' AND id=?",
        (data, time.time(), profile_id),
    )
    con.commit()
    print(f"Restored profile {profile_id} from {backup_path}. Restart the engine.")


def do_list(con):
    profiles = fetch_profiles(con)
    if not profiles:
        print("No profiles found in the database.")
        return
    print(f"{'PROFILE ID':<36}  {'NAME':<24}  KV FLAGS")
    for pid, name, p in profiles:
        kv = current_kv_flags(p.get("extra_args"))
        kv_s = ", ".join(f"{f}{'='+v if v else ''}" for f, v in kv) or "(none)"
        if len(kv_s) > 90:
            kv_s = kv_s[:87] + "..."
        print(f"{pid:<36}  {name[:24]:<24}  {kv_s}")


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0],
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", default=DEFAULT_DB, help=f"1Cat Studio database (default {DEFAULT_DB})")
    ap.add_argument("--profile-id", help="profile record id to configure (see --list)")
    ap.add_argument("--list", action="store_true", help="list profiles and their current KV flags")
    ap.add_argument("--size-gib", type=int, default=32,
                    help="host-RAM KV tier size in GiB (default 32)")
    ap.add_argument("--kv-root", default="/mnt/nvme-kv/kv-1cat",
                    help="disk-tier cache root (default /mnt/nvme-kv/kv-1cat)")
    ap.add_argument("--backend", default="native", help="KV offloading backend (default native)")
    ap.add_argument("--policy", default="recompute",
                    help="kv_load_failure_policy (default recompute: evicted blocks are recomputed, never fatal)")
    ap.add_argument("--spec", default="TieringOffloadingSpec",
                    help="tiering spec name (default TieringOffloadingSpec)")
    ap.add_argument("--studio-backend", default=DEFAULT_STUDIO_BACKEND,
                    help=f"1Cat Studio backend dir for schema validation (default {DEFAULT_STUDIO_BACKEND})")
    ap.add_argument("--studio-home", default="/var/lib/onecat-studio-data",
                    help="ONECAT_STUDIO_HOME for the validation subprocess")
    ap.add_argument("--no-validate", action="store_true", help="skip Profile.model_validate")
    ap.add_argument("--backup-dir", default=None,
                    help="where to store profile backups (default <db-dir>/kv-tiering-backups)")
    ap.add_argument("--restore", metavar="BACKUP_JSON", help="restore a previous backup instead of configuring")
    ap.add_argument("--dry-run", action="store_true", help="show what would change; write nothing")
    args = ap.parse_args()

    con = open_db(args.db)

    if args.list:
        do_list(con)
        return

    if not args.profile_id:
        die("--profile-id is required (see --list)")

    row = con.execute(
        "SELECT data FROM records WHERE bucket='profiles' AND id=?", (args.profile_id,)
    ).fetchone()
    if row is None:
        die(f"profile {args.profile_id} not found — run with --list to see available ids")
    old_data = row[0]
    profile = json.loads(old_data)

    if args.restore:
        do_restore(con, args.profile_id, args.restore, args.dry_run)
        return

    # --- compute the new extra_args ---------------------------------------
    extra = strip_kv_flags(profile.get("extra_args"))
    new_flags = build_new_flags(args.size_gib, args.backend, args.policy, args.spec, args.kv_root)
    old_kv = current_kv_flags(profile.get("extra_args"))

    print("Current KV flags:")
    for f, v in old_kv or []:
        print(f"  - {f} {v if v is not None else ''}")
    if not old_kv:
        print("  (none)")
    print("New KV flags:")
    for i in range(0, len(new_flags), 2):
        print(f"  + {new_flags[i]} {new_flags[i + 1]}")

    if args.dry_run:
        print("[dry-run] nothing written")
        return

    # --- validate ------------------------------------------------------------
    if not args.no_validate:
        ok = validate_profile(
            {**profile, "extra_args": extra + new_flags},
            args.studio_backend, args.studio_home,
        )
        if ok is False:
            die("schema validation FAILED — database untouched")
        if ok is None:
            print("NOTE: schema validation skipped (backend not importable); "
                  "write proceeds", file=sys.stderr)

    # --- backup ---------------------------------------------------------------
    backup_dir = args.backup_dir or os.path.join(os.path.dirname(args.db), "kv-tiering-backups")
    os.makedirs(backup_dir, exist_ok=True)
    stamp = time.strftime("%Y%m%dT%H%M%S")
    backup_path = os.path.join(backup_dir, f"profile-{args.profile_id}.pre-kvport-{stamp}.json")
    with open(backup_path, "w", encoding="utf-8") as f:
        f.write(old_data)
    try:
        os.chmod(backup_path, 0o600)
    except OSError:
        pass

    # --- write ----------------------------------------------------------------
    profile["extra_args"] = extra + new_flags
    con.execute(
        "UPDATE records SET data=?, updated=? WHERE bucket='profiles' AND id=?",
        (json.dumps(profile, ensure_ascii=False), time.time(), args.profile_id),
    )
    con.commit()

    # read-back verification
    row2 = con.execute(
        "SELECT data FROM records WHERE bucket='profiles' AND id=?", (args.profile_id,)
    ).fetchone()
    stored = current_kv_flags(json.loads(row2[0]).get("extra_args"))
    if len(stored) != 3:
        die(f"read-back failed: expected 3 KV flags, found {len(stored)} — restore from {backup_path}")

    print(f"\nWritten. Backup: {backup_path}")
    print("Next steps:")
    print("  1. Restart the engine (1Cat Studio UI, or its inference-load API).")
    print("     The profile identity hash includes extra_args, so the restart picks this up.")
    print("  2. Check the engine log for:")
    print("       Creating v1 connector with name: OffloadingConnector")
    print("       Creating offloading spec with name: TieringOffloadingSpec")
    print("  3. Verify hit rates:  python3 verify-kv-tier.py")


if __name__ == "__main__":
    main()
