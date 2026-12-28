#!/usr/bin/env python3
"""Self-check a Mooncake trace against its spec.

    python3 -I check.py <trace.jsonl[.gz]> [--spec spec.json] [--block-size 128] [--lru-blocks N[,N...]]

Reports: rows, ISL/OSL mean and quantiles (and the spec's, when a histogram spec is given), arrival rate
per step (from timestamps), token-weighted prefix hit rate with an infinite cache, and with an LRU block
cache of N blocks (vLLM-like: a hit is the run of leading blocks still cached; every block of a request
is then inserted/refreshed). Also the time between reuses of a block (seconds, from timestamps).
"""
import gzip
import json
import math
import sys
from collections import OrderedDict


def q(xs, ps):
    s = sorted(xs)
    return {p: s[min(len(s) - 1, int(p * len(s)))] for p in ps}


def hist_quantiles(h, ps):
    h = sorted(((math.inf if b is None else float(b)), float(c)) for b, c in h)
    tot = h[-1][1]
    return {p: next(b for b, c in h if c >= p * tot) for p in ps}   # bucket upper bound


def lru_hit(rows, bs, cap):
    cache, hit, tot = OrderedDict(), 0, 0
    for n, blocks, _ in rows:
        k = 0
        for b in blocks:
            if b in cache:
                k += 1
            else:
                break
        hit += min(k * bs, n)
        tot += n
        for b in blocks:
            if b in cache:
                cache.move_to_end(b)
            else:
                cache[b] = True
                if cap and len(cache) > cap:
                    cache.popitem(last=False)
    return hit / tot if tot else 0.0


def main():
    a = sys.argv
    path = a[1]
    bs = int(a[a.index("--block-size") + 1]) if "--block-size" in a else 128
    spec = json.load(open(a[a.index("--spec") + 1])) if "--spec" in a else None
    if spec:
        bs = spec.get("block_size", bs)
    caps = [int(x) for x in a[a.index("--lru-blocks") + 1].split(",")] if "--lru-blocks" in a else []
    op = gzip.open if path.endswith(".gz") else open
    rows, isl, osl, ts = [], [], [], []
    with op(path, "rt") as f:
        for line in f:
            r = json.loads(line)
            assert len(r["hash_ids"]) <= math.ceil(r["input_length"] / bs), "too many hash_ids"
            rows.append((r["input_length"], r["hash_ids"], r["timestamp"] / 1000.0))
            isl.append(r["input_length"])
            osl.append(r["output_length"])
            ts.append(r["timestamp"] / 1000.0)
    ps = [0.1, 0.5, 0.9, 0.99]
    rep = {"rows": len(rows), "block_size": bs,
           "isl": {"mean": sum(isl) / len(isl), "q": q(isl, ps)},
           "osl": {"mean": sum(osl) / len(osl), "q": q(osl, ps)},
           "hit_ideal": lru_hit(rows, bs, 0)}
    for c in caps:
        rep[f"hit_lru_{c}_blocks"] = lru_hit(rows, bs, c)
    # reuse gap: time since the last reused block of a row was last sent (the deepest prefix hit),
    # comparable to vLLM's kv_block_reuse_gap_seconds for the blocks that decide a hit
    last, gaps = {}, []
    for n, blocks, t in rows:
        k = 0
        while k < len(blocks) and blocks[k] in last:
            k += 1
        if k:
            gaps.append(t - last[blocks[k - 1]])
        for b in blocks:
            last[b] = t
    if gaps:
        rep["block_reuse_gap_s"] = q(gaps, ps)
    if spec:
        sl = spec.get("length_scale", 1.0)
        for k in ("isl", "osl"):
            if "hist" in spec[k]:
                rep[k]["spec_bucket_q"] = {p: v * sl for p, v in hist_quantiles(spec[k]["hist"], ps).items()}
            else:
                rep[k]["spec_mean"] = spec[k]["lognormal"]["mean"] * sl
        rep["hit_target"] = spec["prefix"]["hit_target"]
        t0, steps = 0.0, []
        for s in spec["arrivals"].get("steps", []):   # series specs: compare with <trace>.intended.json instead
            n = sum(1 for t in ts if t0 <= t < t0 + s["duration_s"])
            steps.append({"rate_spec": s["rate"], "rate_trace": round(n / s["duration_s"], 3)})
            t0 += s["duration_s"] + s.get("gap_s", 0)
        rep["steps"] = steps
    print(json.dumps(rep, indent=1, default=str))


if __name__ == "__main__":
    main()
