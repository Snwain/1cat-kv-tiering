#!/usr/bin/env bash
# apply-patches.sh -- install the experimental KV-reuse patch set into a
# OneCat Studio vLLM install (site-packages/vllm).
#
#   sudo ./apply-patches.sh --vllm /var/lib/onecat-studio-data/runtimes/<rt>/env/lib/python3.12/site-packages/vllm
#   sudo ./apply-patches.sh --vllm <path> --force      # accept an unknown build
#   sudo ./apply-patches.sh --vllm <path> --restore    # roll back from *.bak-exp
#
# The four patched files are byte copies of what we run in production
# (OneCat Studio runtime mirror-1.6.1-cu128-d9e3736deb23). They are whole
# files, not diffs, so a different upstream build will not line up -- the
# script therefore checks the md5 of the files it is about to replace and
# refuses to touch an unknown build unless you pass --force. If your build
# differs, port the logic with patches/diffs/*.diff instead.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VLLM=""
FORCE=0
RESTORE=0
OWNER="onecat:onecat"

while [ $# -gt 0 ]; do
  case "$1" in
    --vllm) VLLM="${2:-}"; shift 2 ;;
    --force) FORCE=1; shift ;;
    --restore) RESTORE=1; shift ;;
    --owner) OWNER="${2:-}"; shift 2 ;;
    -h|--help) sed -n '2,20p' "$0"; exit 0 ;;
    *) echo "unknown arg: $1" >&2; exit 2 ;;
  esac
done
[ -n "$VLLM" ] || { echo "usage: $0 --vllm <.../site-packages/vllm> [--force] [--restore]" >&2; exit 2; }
[ -d "$VLLM" ] || { echo "not a directory: $VLLM" >&2; exit 2; }

# stock md5 -> file, for the build this patch set was cut against
STOCK_MD5="
v1/kv_offload/tiering/manager.py                      60e8b8e8525d8be369d206d5dac69f4d
v1/kv_offload/tiering/spec.py                         7a301a11a39ec16e7e8f342efae3588a
v1/kv_offload/tiering/fs/manager.py                   fa37c31035d4240c92458b4ba03096d2
distributed/kv_transfer/kv_connector/v1/offloading/scheduler.py  009ae344710f01e32914c3c1a90dd366
"

if [ "$RESTORE" = "1" ]; then
  for f in $(echo "$STOCK_MD5" | awk 'NF==2 {print $1}'); do
    if [ -f "$VLLM/$f.bak-exp" ]; then
      cp -a "$VLLM/$f.bak-exp" "$VLLM/$f"
      echo "restored $f"
    fi
  done
  echo "done. restart the engine."
  exit 0
fi

# 1) sanity: every target must exist and look like the build we cut against
if [ "$FORCE" != "1" ]; then
  bad=0
  while read -r f md5; do
    [ -n "$f" ] || continue
    cur=$(md5sum "$VLLM/$f" 2>/dev/null | awk '{print $1}')
    if [ "$cur" != "$md5" ]; then
      echo "MISMATCH $f" >&2
      echo "  expected stock $md5" >&2
      echo "  found          ${cur:-<missing>}" >&2
      bad=1
    fi
  done <<< "$(echo "$STOCK_MD5" | awk 'NF==2 {print $1, $2}')"
  if [ "$bad" = "1" ]; then
    echo >&2
    echo "This is not the build the patch set was cut against." >&2
    echo "Port patches/diffs/*.diff by hand, or re-run with --force to overwrite anyway." >&2
    exit 1
  fi
fi

# 2) install
while read -r f md5; do
  [ -n "$f" ] || continue
  src="$HERE/vllm/$f"
  dst="$VLLM/$f"
  [ -f "$src" ] || { echo "missing patch file $src" >&2; exit 1; }
  if [ ! -f "$dst.bak-exp" ]; then cp -a "$dst" "$dst.bak-exp"; echo "backup $dst.bak-exp"; fi
  cp "$src" "$dst"
  chown "$OWNER" "$dst" 2>/dev/null || true
  chmod 640 "$dst"
  python3 -m py_compile "$dst"
  echo "installed $f  ($(md5sum "$dst" | awk '{print $1}'))"
done <<< "$(echo "$STOCK_MD5" | awk 'NF==2 {print $1, $2}')"

echo
echo "OK. Restart the engine, then check the log for:"
echo "  KV_LOOKUP_GROUPS   (one line at startup, shows your KV groups)"
echo "  KV_PIN / KV_ADMIT  (keep-list and write-admission activity)"
echo "Roll back with:  $0 --vllm $VLLM --restore"
