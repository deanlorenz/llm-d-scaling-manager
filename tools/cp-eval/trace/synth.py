#!/usr/bin/env python3
"""Workload spec (JSON) -> Mooncake JSONL trace for inference-perf, plus <trace>.intended.json.

    python3 -I synth.py <spec.json> <out.jsonl> [options]

Options (all off by default, so a production spec gives production-identical prompts, D25):
  --rate-scale S        multiply every rate by S (keeps the time shape); the live-context pool K scales too
  --max-model-len L     prompt + output must fit in L: OSL is capped at L - 1024, then ISL at
                        L - OSL - 32 (32 tokens of tokenizer margin); intended.json reports the capped mass
  --duration-s D        keep only the first D seconds of the measured arrivals
  --warmup-s W          prepend W s of arrivals (rows that fill the live contexts before the measured
                        window); the measured window starts at t = W. Warm-up rate = max(first measured
                        rate, 2K / W)
  --ladder R1,R2,...    replace the spec's arrivals with absolute-rate steps (calibration ladder)
  --step-s T --gap-s G  ladder step length and the empty gap after each step (default 180, 60)
  --lru-blocks N        cache size (blocks of block_size) for the LRU hit rate in intended.json
  --vllm-buckets AGG    aggregates.json from extract_export.py: histogram boundaries are read from the
                        le labels of vllm:request_prompt_tokens_bucket (default: 1,2,5,...,1e6)
  --seed N              override spec seed

Every row names ALL its blocks with hash_ids (ceil(input_length / block_size) ids), so a prompt is fixed
by its hash_ids alone (inference-perf restarts rows at line 0 every stage and seeds tokens past the named
blocks from the line number). Use it as ONE load.type trace_replay stage: the ladder or the hour's rate
shape is in the timestamps (D23).

Prefix model ("live contexts", see README.md): G groups with a fixed system prefix of S tokens; K live
contexts; a row opens a new context (p_new) or continues one, reusing h * ISL tokens (h ~ Beta around
h_reuse, calibrated so the ideal token-weighted hit rate after the fill rows meets prefix.hit_target).
K = prefix.live_contexts if set, else round(mean measured rate x prefix.reuse_gap_mean_s).

Spec arrivals: {"steps": [{"rate", "duration_s", "gap_s"}]} or {"series": {"bin_s": b, "rates": [...]}}
(piecewise-constant Poisson rate per bin).
"""
import bisect
import gzip
import json
import math
import random
import sys
from collections import OrderedDict

DEFAULT_LE = [1, 2, 5, 10, 20, 50, 100, 200, 500, 1000, 2000, 5000, 10000, 20000, 50000, 100000,
              200000, 500000, 1000000]


def sampler(d, rng):
    lo, hi = d.get("min", 1), d.get("max", None)
    if "hist" in d:
        h = sorted(((math.inf if b is None else float(b)), float(c)) for b, c in d["hist"])
        tot = h[-1][1]
        cum = [c / tot for _, c in h]
        bounds = [b for b, _ in h]

        def f():
            u = rng.random()
            i = bisect.bisect_left(cum, u)
            b_hi = bounds[i]
            b_lo = bounds[i - 1] if i > 0 else 0.0
            if math.isinf(b_hi):            # open top bucket: up to 1.5x the last finite bound
                b_hi = b_lo * 1.5
            c_lo = cum[i - 1] if i > 0 else 0.0
            frac = (u - c_lo) / (cum[i] - c_lo) if cum[i] > c_lo else 0.5
            lo_ = max(b_lo, 1.0)
            return math.exp(math.log(lo_) + frac * (math.log(b_hi) - math.log(lo_)))   # log-linear in a bucket
    else:
        m, cv = d["lognormal"]["mean"], d["lognormal"]["cv"]
        s2 = math.log(1 + cv * cv)
        mu = math.log(m) - s2 / 2

        def f():
            return rng.lognormvariate(mu, math.sqrt(s2))

    def g():
        x = max(lo, int(round(f())))
        return min(hi, x) if hi else x
    return g


def lengths(spec, rng, max_len):
    """(n, o, n_orig, o_orig) generator: drawn lengths, then the --max-model-len cap."""
    isl, osl = sampler(spec["isl"], rng), sampler(spec["osl"], rng)
    scale = spec.get("length_scale", 1.0)
    cap = spec.get("max_input_tokens")
    while True:
        n0 = max(1, int(round(isl() * scale)))
        if cap:
            n0 = min(n0, cap)
        o0 = max(1, int(round(osl() * scale)))
        n, o = n0, o0
        if max_len:
            o = min(o, max_len - 1024)
            n = max(1, min(n, max_len - o - 32))
        yield n, o, n0, o0


def build(spec, h_reuse, rows_needed, seed, K, max_len=None):
    rng = random.Random(seed)
    lens = lengths(spec, random.Random(seed + 1), max_len)   # lengths independent of h_reuse
    bs = spec["block_size"]
    p = spec["prefix"]
    G, S = p["groups"], p["system_prefix_tokens"]
    conc = p.get("hit_spread", 20.0)
    next_id = [0]

    def new_ids(n):
        a = list(range(next_id[0], next_id[0] + n))
        next_id[0] += n
        return a
    sys_blocks = [new_ids(S // bs) for _ in range(G)]   # stable across the whole trace
    contexts = []                                         # list of (group, block list)
    rows = []
    for _ in range(rows_needed):
        n, o, n0, o0 = next(lens)
        nb = math.ceil(n / bs)
        if not contexts or len(contexts) < K and rng.random() < 0.5 or rng.random() < p["p_new"]:
            g = rng.randrange(G)
            keep = sys_blocks[g][: min(len(sys_blocks[g]), nb - 1 if nb > 1 else 0)]
            blocks = keep + new_ids(nb - len(keep))
            if len(contexts) < K:
                contexts.append((g, blocks))
            else:
                contexts[rng.randrange(K)] = (g, blocks)
        else:
            a = max(1e-3, h_reuse * conc)
            b = max(1e-3, (1 - h_reuse) * conc)
            h = rng.betavariate(a, b) if 0 < h_reuse < 1 else h_reuse
            want = min(int(h * n) // bs, nb - 1 if nb > 1 else 0)
            # among a few random live contexts, take the shortest one long enough to give `want`
            # blocks: keeps the ISL marginal while reaching the target hit rate
            cand = [rng.randrange(len(contexts)) for _ in range(min(len(contexts), p.get("candidates", 16)))]
            fit = [c for c in cand if len(contexts[c][1]) >= want]
            if not fit:   # long requests are rare: search all live contexts before settling for less
                fit = [c for c in range(len(contexts)) if len(contexts[c][1]) >= want]
            j = min(fit, key=lambda c: len(contexts[c][1])) if fit else \
                max(range(len(contexts)), key=lambda c: len(contexts[c][1]))
            g, ctx = contexts[j]
            reuse = min(len(ctx), want)
            blocks = ctx[:reuse] + new_ids(nb - reuse)
            if len(blocks) >= len(ctx):     # the context grows; a shorter row is a branch, the context stays
                contexts[j] = (g, blocks)
        rows.append((n, o, blocks, n0, o0))
    return rows


def hits(rows, bs, start=0, lru_blocks=0):
    """Token-weighted prefix hit rate of rows[start:], with an infinite cache (lru_blocks 0) or an LRU
    cache of lru_blocks blocks (vLLM-like: a hit is the run of leading blocks still cached; every block of
    a request is then inserted or refreshed). Rows before `start` only warm the cache."""
    cache, hit, tot = OrderedDict(), 0, 0
    for i, r in enumerate(rows):
        n, blocks = r[0], r[2]
        k = 0
        for b in blocks:
            if b in cache:
                k += 1
            else:
                break
        if i >= start:
            hit += min(k * bs, n)
            tot += n
        for b in blocks:
            if b in cache:
                cache.move_to_end(b)
            else:
                cache[b] = True
                if lru_blocks and len(cache) > lru_blocks:
                    cache.popitem(last=False)
    return hit / tot if tot else 0.0


def poisson(rng, rate, t0, t1):
    out, t = [], t0
    if rate <= 0:
        return out
    while True:
        t += rng.expovariate(rate)
        if t >= t1:
            return out
        out.append(t)


def arrivals(spec, opt, rng):
    """Measured arrival times (s, from 0) and the time-weighted mean rate over the sending time."""
    S = opt["rate_scale"]
    if opt["ladder"]:
        steps = [{"rate": r, "duration_s": opt["step_s"], "gap_s": opt["gap_s"]} for r in opt["ladder"]]
        pieces = [(s["rate"], s["duration_s"], s["gap_s"]) for s in steps]
    elif "series" in spec["arrivals"]:
        b = spec["arrivals"]["series"]["bin_s"]
        pieces = [(r * S, b, 0) for r in spec["arrivals"]["series"]["rates"]]
    else:
        pieces = [(s["rate"] * S, s["duration_s"], s.get("gap_s", 0)) for s in spec["arrivals"]["steps"]]
    times, t, sent, area = [], 0.0, 0.0, 0.0
    D = opt["duration_s"]
    for rate, dur, gap in pieces:
        if D is not None and t >= D:
            break
        end = t + dur if D is None else min(t + dur, D)
        times += poisson(rng, rate, t, end)
        sent += end - t
        area += rate * (end - t)
        t = end + gap
    return times, (area / sent if sent else 0.0), (pieces[0][0] if pieces else 0.0)


def pct(xs, p):
    s = sorted(xs)
    return s[min(len(s) - 1, int(p * len(s)))] if s else None


def cum_hist(xs, les):
    return [[le, sum(1 for x in xs if x <= le)] for le in les] + [["+Inf", len(xs)]]


def main():
    a = sys.argv
    spec = json.load(open(a[1]))
    out = a[2]

    def arg(name, conv=str, default=None):
        return conv(a[a.index(name) + 1]) if name in a else default
    opt = {"rate_scale": arg("--rate-scale", float, 1.0), "max_len": arg("--max-model-len", int),
           "duration_s": arg("--duration-s", float), "warmup_s": arg("--warmup-s", float, 0.0),
           "ladder": [float(x) for x in arg("--ladder", str, "").split(",") if x],
           "step_s": arg("--step-s", float, 180.0), "gap_s": arg("--gap-s", float, 60.0),
           "lru_blocks": arg("--lru-blocks", int, 0)}
    seed = arg("--seed", int, spec.get("seed", 1))
    les = DEFAULT_LE
    if "--vllm-buckets" in a:
        agg = json.load(open(arg("--vllm-buckets")))
        les = sorted({float(e["labels"]["le"]) for e in agg["counters"]["vllm:request_prompt_tokens_bucket"]
                      if e["labels"]["le"] != "+Inf"})
        les = [int(x) if x == int(x) else x for x in les]
    bs = spec["block_size"]
    rng = random.Random(seed)
    times, mean_rate, first_rate = arrivals(spec, opt, rng)
    p = spec["prefix"]
    K = p.get("live_contexts") or max(1, int(round(mean_rate * p["reuse_gap_mean_s"])))
    if p.get("live_contexts") and not opt["ladder"]:
        K = max(1, int(round(K * opt["rate_scale"])))
    W = opt["warmup_s"]
    warm = []
    if W > 0:
        wr = max(first_rate, 2 * K / W)
        warm = poisson(rng, wr, 0.0, W)
        times = [t + W for t in times]
    stamps = warm + times
    n_warm, need = len(warm), len(warm) + len(times)
    # calibrate h_reuse so the ideal hit rate after the fill rows meets the target
    skip = 2 * K
    target = p["hit_target"]
    sample = min(need, skip + spec.get("calibration_rows", 5000))
    lo, hi = 0.0, 0.999
    for _ in range(10):
        mid = (lo + hi) / 2
        if hits(build(spec, mid, sample, seed, K, opt["max_len"]), bs, min(skip, sample - 1)) < target:
            lo = mid
        else:
            hi = mid
    h_reuse = (lo + hi) / 2
    rows = build(spec, h_reuse, need, seed, K, opt["max_len"])
    op = gzip.open if out.endswith(".gz") else open    # inference-perf reads .jsonl, .jsonl.gz, .jsonl.zst
    with op(out, "wt") as f:
        for i, (n, o, blocks, _, _) in enumerate(rows):
            f.write(json.dumps({"timestamp": int(round(stamps[i] * 1000)), "input_length": n,
                                "output_length": o, "hash_ids": blocks}, separators=(",", ":")) + "\n")

    # intended.json: what the server should observe in the measured window if the system keeps up
    m = rows[n_warm:]
    mt = [t - W for t in times]
    isl = [r[0] for r in m]
    osl = [r[1] for r in m]
    end = max(mt) if mt else 0.0

    def bins(w):
        nb_ = int(end // w) + 1 if mt else 0
        c = [0] * nb_
        for t in mt:
            c[int(t // w)] += 1
        return c
    n0 = sum(r[3] for r in m)
    intended = {
        "trace": out.rsplit("/", 1)[-1], "block_size": bs, "seed": seed, "options": opt,
        "live_contexts": K, "h_reuse": round(h_reuse, 4), "hit_target": target,
        "warmup": {"seconds": W, "rows": n_warm, "measured_window_starts_at_ms": int(W * 1000)},
        "measured": {
            "requests": len(m), "duration_s": round(end, 1), "mean_rate": len(m) / end if end else None,
            "requests_per_60s": bins(60), "requests_per_300s": bins(300),
            "prompt_tokens": sum(isl), "generation_tokens_max": sum(osl),
            "isl": {"mean": sum(isl) / len(isl), "p50": pct(isl, 0.5), "p95": pct(isl, 0.95)} if m else None,
            "osl": {"mean": sum(osl) / len(osl), "p50": pct(osl, 0.5), "p95": pct(osl, 0.95)} if m else None,
            "vllm_request_prompt_tokens_bucket": cum_hist(isl, les),
            "vllm_request_generation_tokens_bucket": cum_hist(osl, les),
            "hit_ideal": hits(rows, bs, n_warm),
        },
        "cap": {"max_model_len": opt["max_len"],
                "isl_rows_capped_frac": sum(1 for r in m if r[0] < r[3]) / len(m) if m else 0,
                "isl_token_mass_capped_frac": (n0 - sum(isl)) / n0 if n0 else 0,
                "osl_rows_capped_frac": sum(1 for r in m if r[1] < r[4]) / len(m) if m else 0},
        "notes": ["generation tokens are max_tokens: the server sees fewer if the model stops at EOS "
                  "unless the client sets ignore_eos",
                  "hit rates are token-weighted over measured rows, cache warmed by all earlier rows; "
                  "the server's vllm:prefix_cache_hits/queries also depends on routing and on its real "
                  "cache size (GPU + CPU offload)"],
    }
    if opt["lru_blocks"]:
        intended["measured"][f"hit_lru_{opt['lru_blocks']}_blocks"] = hits(rows, bs, n_warm, opt["lru_blocks"])
    base = out[:-3] if out.endswith(".gz") else out
    ip = (base[:-6] if base.endswith(".jsonl") else base) + ".intended.json"
    json.dump(intended, open(ip, "w"), indent=1)
    print(json.dumps({"rows": len(rows), "warmup_rows": n_warm, "K": K, "h_reuse": round(h_reuse, 4),
                      "hit_ideal": round(intended["measured"]["hit_ideal"], 4), "hit_target": target,
                      "cap": intended["cap"], "intended": ip}))


if __name__ == "__main__":
    main()
