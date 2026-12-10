#!/usr/bin/env python3
"""verify-kv-tier.py — measure KV-tier cache hit rate and TTFT speedup.

Sends the same long prompt twice to an OpenAI-compatible endpoint (the 1Cat
Studio proxy, or vLLM directly) and reports time-to-first-token plus the
server-reported cached-token counts:

  run 1 (cold): prompt carries a fresh nonce -> prefix miss -> full prefill
  run 2 (warm): identical prompt           -> prefix hit -> cached prefill

A healthy disk+RAM tier shows a large TTFT drop and a high cached-token ratio
on the warm run. Standard library only (urllib), Python 3.8+.

Usage:
    python3 verify-kv-tier.py                              # defaults below
    python3 verify-kv-tier.py --base-url http://127.0.0.1:8888 \
        --model Qwen4-35B-A3B-NVFP4 --prompt-tokens 2000

Auth: the 1Cat Studio proxy injects the engine key server-side; if your
endpoint requires a key, set ONECAT_API_KEY or pass --api-key.
"""

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
import uuid

DEFAULT_BASE_URL = "http://127.0.0.1:8888"

# Fixed filler corpus (deterministic; only the nonce varies between setups).
CORPUS = (
    "缓存系统的核心目标是用便宜的存储层级承接昂贵的重复计算。"
    "前缀缓存按内容寻址，把键值块写到磁盘或内存，下次命中时直接加载而不是重新预填充。"
    "看门狗按访问时间淘汰冷块，水位线控制容量，遥测记录每次淘汰的来源与年龄。"
    "推理服务的第一个令牌延迟由预填充决定，命中缓存时预填充几乎归零。"
    "三级缓存分别是显存、内存和磁盘，容量逐级增大，速度逐级减慢，但都远快于重算。"
    "块文件按模型哈希与层级分目录存放，加载失败时策略是重算而不是报错。"
    "测量命中率时要区分冷启动与热启动，前者必须带随机前缀强制未命中。"
    "水位线淘汰删除的是纯缓存块，正确性不受影响，损失的只是一次重新预填充。"
    "持久挂载要使用相对更新时间选项，否则访问时间冻结会让淘汰器误删热块。"
    " RAID 零条带在这里是可接受的，因为阵列里只有缓存数据，丢失等于重算。"
)


def http_json(url, payload=None, api_key=None, timeout=180, stream=False):
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, headers=headers,
                                 method="POST" if payload is not None else "GET")
    return urllib.request.urlopen(req, timeout=timeout)


def list_models(base_url, api_key):
    try:
        with http_json(base_url.rstrip("/") + "/v1/models", api_key=api_key, timeout=15) as r:
            body = json.loads(r.read().decode())
        return [m.get("id") for m in body.get("data", []) if m.get("id")]
    except Exception:
        return []


def build_prompt(target_tokens):
    # Chinese filler: roughly 1-1.5 chars per token with Qwen-family
    # tokenizers; the API's own usage report is authoritative.
    chars = max(200, int(target_tokens * 1.3))
    body = (CORPUS * (chars // len(CORPUS) + 1))[:chars]
    nonce = uuid.uuid4().hex[:12]
    return f"[verify-kv-tier {nonce}] {body}"


def one_request(base_url, model, prompt, api_key, max_tokens, timeout):
    url = base_url.rstrip("/") + "/v1/chat/completions"
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": max_tokens,
        "temperature": 0,
        "stream": True,
        "stream_options": {"include_usage": True},
    }
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    req = urllib.request.Request(url, data=json.dumps(payload).encode(), headers=headers)
    t0 = time.monotonic()
    ttft = None
    usage = None
    with urllib.request.urlopen(req, timeout=timeout) as r:
        buf = b""
        for raw in r:
            buf += raw
            for line in buf.split(b"\n"):
                line = line.strip()
                if not line.startswith(b"data:"):
                    continue
                data = line[5:].strip()
                if data == b"[DONE]":
                    continue
                try:
                    chunk = json.loads(data.decode())
                except json.JSONDecodeError:
                    continue
                choices = chunk.get("choices") or []
                if ttft is None and choices:
                    delta = choices[0].get("delta") or {}
                    if delta.get("content"):
                        ttft = time.monotonic() - t0
                if chunk.get("usage"):
                    usage = chunk["usage"]
    return ttft, usage


def cached_tokens(usage):
    if not usage:
        return None
    d = usage.get("prompt_tokens_details") or {}
    return d.get("cached_tokens")


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0],
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--base-url", default=DEFAULT_BASE_URL,
                    help=f"OpenAI-compatible endpoint (default {DEFAULT_BASE_URL})")
    ap.add_argument("--model", default=None, help="model id (default: first from /v1/models)")
    ap.add_argument("--api-key", default=os.environ.get("ONECAT_API_KEY"),
                    help="bearer token (default $ONECAT_API_KEY; often not needed via the Studio proxy)")
    ap.add_argument("--prompt-tokens", type=int, default=2000,
                    help="approximate prompt length in tokens (default 2000)")
    ap.add_argument("--max-tokens", type=int, default=16, help="generation length (default 16)")
    ap.add_argument("--timeout", type=int, default=180, help="per-request timeout seconds")
    args = ap.parse_args()

    model = args.model
    if not model:
        models = list_models(args.base_url, args.api_key)
        if not models:
            print("ERROR: could not list models; pass --model explicitly", file=sys.stderr)
            sys.exit(2)
        model = models[0]
    print(f"endpoint: {args.base_url}   model: {model}")

    prompt = build_prompt(args.prompt_tokens)
    results = []
    for i, label in ((1, "cold"), (2, "warm")):
        try:
            ttft, usage = one_request(args.base_url, model, prompt, args.api_key,
                                      args.max_tokens, args.timeout)
        except urllib.error.HTTPError as e:
            body = e.read().decode(errors="replace")[:300]
            if e.code == 401:
                print("ERROR: 401 unauthorized — set ONECAT_API_KEY or --api-key", file=sys.stderr)
            elif e.code == 404:
                print(f"ERROR: 404 — check --base-url and --model (got '{model}')", file=sys.stderr)
            print(f"       {body}", file=sys.stderr)
            sys.exit(2)
        except (urllib.error.URLError, OSError) as e:
            print(f"ERROR: cannot reach {args.base_url}: {e}", file=sys.stderr)
            sys.exit(2)
        pt = (usage or {}).get("prompt_tokens")
        ct = cached_tokens(usage)
        results.append((label, ttft, pt, ct))
        print(f"run {i} ({label}): TTFT={ttft:.3f}s  prompt_tokens={pt}  cached_tokens={ct}")
        if i == 1:
            print("  (run 2 sends the identical prompt; expect a cache hit)")

    cold_ttft, _, _, cold_cached = results[0][1], results[0][2], results[0][3], results[0][3]
    warm_ttft, warm_pt, warm_cached = results[1][1], results[1][2], results[1][3]

    print()
    if cold_ttft and warm_ttft:
        speedup = cold_ttft / warm_ttft
        print(f"TTFT speedup (cold/warm): {speedup:.2f}x")
    if warm_pt:
        ratio = (warm_cached or 0) / warm_pt
        print(f"warm cache hit ratio: {ratio:.1%} ({warm_cached}/{warm_pt})")
        if ratio >= 0.8:
            print("VERDICT: PASS — the disk/RAM tiers are serving repeated prefixes.")
        elif ratio >= 0.3:
            print("VERDICT: PARTIAL — some tiers missing; check engine log for the")
            print("         OffloadingConnector / TieringOffloadingSpec lines, and that")
            print("         the engine was restarted after configure-kv-tiering.py.")
        else:
            print("VERDICT: FAIL — repeated prompt still recomputes. Check:")
            print("  * engine log for connector/spec lines and 'Runtime does not support' warnings")
            print("  * --kv-root exists, is writable by the engine user, and is mounted")
            print("  * the profile was configured (configure-kv-tiering.py --list)")
    else:
        print("VERDICT: INCONCLUSIVE — server did not report usage; retry or inspect manually.")


if __name__ == "__main__":
    main()
