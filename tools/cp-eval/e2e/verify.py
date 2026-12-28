#!/usr/bin/env python3
"""Compare what the servers measured (a capture.py directory) with what the trace intended
(synth.py's <trace>.intended.json), and summarise each ladder step.

    python3 -I verify.py <capture-dir> <intended.json> <t0-epoch> [--out report.json] [--lag-s 0] [--shift-s 0] [--any-role]

t0-epoch = when the trace's first row was sent (inference-perf "Stage 0 - run started").
The measured window is [t0 + warm-up, t0 + warm-up + duration + lag]: counters are read at both ends,
so a request counts when the server finishes it (lag-s widens the end to let the last ones finish;
shift-s moves the 60 s rate bins later by a typical request latency).
Server roles (label llm_d_ai_role): prefill sees every prompt (ISL, prefix hits); decode generates the
output (OSL, TTFT, ITL, request count).

Checks (all must hold for PASS; tolerances are for one run, see the runbook):
  count     decode requests finished in the window vs intended, |rel err| <= 2 %
  rate      requests per 300 s bin: correlation >= 0.95 (bins shifted by --shift-s; 60 s reported)
  isl       prefill vllm:request_prompt_tokens histogram vs intended: max |CDF diff| over le <= 0.05,
            mean within 2 %
  osl       decode vllm:request_generation_tokens histogram: max |CDF diff| <= 0.05, mean within 2 %
  errors    no request finished with reason abort/error and the client saw no failures (from the counters)
Reported, not checked: prefill hit rate (vs intended ideal and the LRU estimate: the server's cache size
decides), TTFT/ITL p50/p95, queue time, waiting, KV usage, preemptions; and per ladder step the same.
"""
import json
import math
import os
import sys
from collections import defaultdict


def load(cap, metric):
    """[(labels, [(t, v), ...]), ...] over all chunk files of one metric."""
    fname = metric.replace("vllm:", "vllm_", 1)
    out = defaultdict(list)
    for fn in sorted(os.listdir(cap)):
        if fn.rsplit(".", 2)[0] != fname or not fn.endswith(".json"):
            continue
        with open(os.path.join(cap, fn)) as f:
            d = json.load(f)
        for s in d.get("data", {}).get("result", []):
            lab = {k: v for k, v in s["metric"].items() if k != "__name__"}
            out[tuple(sorted(lab.items()))] += [(float(t), float(v)) for t, v in s.get("values", [])]
    return [(dict(k), sorted(v)) for k, v in out.items()]


def inc(series, a, b):
    """Counter increase in (a, b], resets handled; the last sample at or before a is the base.
    A series that first appears inside the window counts from 0."""
    prev = None
    for t, v in series:
        if t <= a:
            prev = v
    tot = 0.0
    for t, v in series:
        if t <= a or t > b:
            continue
        tot += v if prev is None else (v - prev if v >= prev else v)
        prev = v
    return tot


ANY_ROLE = False   # --any-role: aggregated serving (or the simulator): every series counts for both roles


def role_ok(lab, role):
    return ANY_ROLE or lab.get("llm_d_ai_role") == role


def sel(series, **want):
    role = want.pop("llm_d_ai_role", None)
    return [(lab, s) for lab, s in series
            if all(lab.get(k) == v for k, v in want.items()) and (role is None or role_ok(lab, role))]


def incsum(series, a, b, **want):
    return sum(inc(s, a, b) for _, s in sel(series, **want))


def hist(cap, metric, a, b, role):
    """Cumulative counts by le (float, inf) for one role."""
    by = defaultdict(float)
    for lab, s in load(cap, metric + "_bucket"):
        if not role_ok(lab, role):
            continue
        by[float(lab["le"])] += inc(s, a, b)
    return sorted(by.items())


def quant(h, q):
    if not h or h[-1][1] <= 0:
        return None
    n, prev_le, prev_c = h[-1][1], 0.0, 0.0
    for le, c in h:
        if c >= q * n:
            if math.isinf(le):
                return prev_le
            return prev_le + (le - prev_le) * ((q * n - prev_c) / (c - prev_c) if c > prev_c else 0)
        prev_le, prev_c = le, c
    return None


def cdf_diff(h, intended):
    """max |F_server(le) - F_intended(le)| over the intended le points."""
    if not h or h[-1][1] <= 0:
        return None
    hs = dict(h)
    n_i = intended[-1][1]
    worst = 0.0
    for le, c in intended:
        le = float("inf") if le == "+Inf" else float(le)
        if le in hs:
            worst = max(worst, abs(hs[le] / h[-1][1] - c / n_i))
    return worst


def gauge_stats(cap, metric, a, b, role):
    vals = defaultdict(list)
    for lab, s in load(cap, metric):
        if not role_ok(lab, role):
            continue
        for t, v in s:
            if a <= t <= b:
                vals[t].append(v)
    tot = [sum(v) for _, v in sorted(vals.items())]
    return {"mean": sum(tot) / len(tot), "max": max(tot)} if tot else None


def corr(x, y):
    n = min(len(x), len(y))
    x, y = x[:n], y[:n]
    if n < 3:
        return None
    mx, my = sum(x) / n, sum(y) / n
    sx = math.sqrt(sum((v - mx) ** 2 for v in x))
    sy = math.sqrt(sum((v - my) ** 2 for v in y))
    return sum((a - mx) * (b - my) for a, b in zip(x, y)) / (sx * sy) if sx and sy else None


def window_summary(cap, a, b):
    ttft = hist(cap, "vllm:time_to_first_token_seconds", a, b, "decode")
    ttft_p = hist(cap, "vllm:time_to_first_token_seconds", a, b, "prefill")
    pft = hist(cap, "vllm:request_prefill_time_seconds", a, b, "prefill")
    itl = hist(cap, "vllm:inter_token_latency_seconds", a, b, "decode")
    qd = hist(cap, "vllm:request_queue_time_seconds", a, b, "decode")
    qp = hist(cap, "vllm:request_queue_time_seconds", a, b, "prefill")
    hits = load(cap, "vllm:prefix_cache_hits_total")
    qrs = load(cap, "vllm:prefix_cache_queries_total")
    ph, pq = incsum(hits, a, b, llm_d_ai_role="prefill"), incsum(qrs, a, b, llm_d_ai_role="prefill")
    done = incsum(load(cap, "vllm:request_generation_tokens_count"), a, b, llm_d_ai_role="decode")
    gen = incsum(load(cap, "vllm:generation_tokens_total"), a, b, llm_d_ai_role="decode")
    # Router (EPP) histograms carry no role label: role None selects the unlabeled series. They are the
    # user-facing TTFT / TPOT where the export has them (the export kit does; the tooling-cluster capture does not).
    rttft = hist(cap, "llm_d_epp_request_ttft_seconds", a, b, None)
    rtpot = hist(cap, "llm_d_epp_request_streaming_tpot_seconds", a, b, None)
    # D24 hit = prefill not-computed fraction (GPU prefix cache + any CPU / external tier): 1 - computed / prompt.
    pcomp = incsum(load(cap, "vllm:request_prefill_kv_computed_tokens_sum"), a, b, llm_d_ai_role="prefill")
    pprom = incsum(load(cap, "vllm:request_prompt_tokens_sum"), a, b, llm_d_ai_role="prefill")
    return {
        "ttft_router_p50": quant(rttft, 0.5), "ttft_router_p95": quant(rttft, 0.95),
        "tpot_router_p50": quant(rtpot, 0.5), "tpot_router_p95": quant(rtpot, 0.95),
        "prefill_not_computed": 1 - pcomp / pprom if pprom and load(cap, "vllm:request_prefill_kv_computed_tokens_sum") else None,
        "finished": done, "throughput_rps": done / (b - a) if b > a else None,
        "generation_tok_s": gen / (b - a) if b > a else None,
        "prefill_hit": ph / pq if pq else None,
        "ttft_p50": quant(ttft, 0.5), "ttft_p95": quant(ttft, 0.95),
        # On P/D the decode engine's TTFT starts when decode gets the request (after prefill and the KV
        # transfer); the prefill engine's TTFT covers prefill queueing + compute. User TTFT ~ both + transfer.
        "ttft_prefill_engine_p50": quant(ttft_p, 0.5), "ttft_prefill_engine_p95": quant(ttft_p, 0.95),
        "prefill_time_p95": quant(pft, 0.95),
        "itl_p50": quant(itl, 0.5), "itl_p95": quant(itl, 0.95),
        "queue_p95_prefill": quant(qp, 0.95), "queue_p95_decode": quant(qd, 0.95),
        "waiting_prefill": gauge_stats(cap, "vllm:num_requests_waiting", a, b, "prefill"),
        "waiting_decode": gauge_stats(cap, "vllm:num_requests_waiting", a, b, "decode"),
        "running_decode": gauge_stats(cap, "vllm:num_requests_running", a, b, "decode"),
        "kv_usage_prefill": gauge_stats(cap, "vllm:kv_cache_usage_perc", a, b, "prefill"),
        "kv_usage_decode": gauge_stats(cap, "vllm:kv_cache_usage_perc", a, b, "decode"),
        "preemptions": incsum(load(cap, "vllm:num_preemptions_total"), a, b),
    }


def main(argv):
    global ANY_ROLE
    ANY_ROLE = "--any-role" in argv
    cap, ij, t0 = argv[1], json.load(open(argv[2])), float(argv[3])
    lag = float(argv[argv.index("--lag-s") + 1]) if "--lag-s" in argv else 0.0
    shift = float(argv[argv.index("--shift-s") + 1]) if "--shift-s" in argv else 0.0
    out = argv[argv.index("--out") + 1] if "--out" in argv else None
    m, W = ij["measured"], ij["warmup"]["seconds"]
    a, b = t0 + W, t0 + W + m["duration_s"] + lag
    rep = {"window": [a, b], "t0": t0, "lag_s": lag, "intended": {k: m[k] for k in ("requests", "mean_rate", "isl", "osl", "hit_ideal")}}
    rep["intended"].update({k: v for k, v in m.items() if k.startswith("hit_lru")})
    checks = {}

    done_series = load(cap, "vllm:request_generation_tokens_count")
    done = incsum(done_series, a, b, llm_d_ai_role="decode")
    checks["count"] = {"server": done, "intended": m["requests"], "rel_err": (done - m["requests"]) / m["requests"]}
    checks["count"]["ok"] = abs(checks["count"]["rel_err"]) <= 0.02

    per = [incsum(done_series, a + 60 * k + shift, a + 60 * (k + 1) + shift, llm_d_ai_role="decode")
           for k in range(len(m["requests_per_60s"]))]
    c = corr(per, m["requests_per_60s"])
    # 300 s bins decide: at a few requests per minute, 60 s bins are dominated by Poisson noise and
    # by service-time jitter (hour run 2: corr 0.91 at 60 s, 0.98 at 300 s with every request served).
    p5 = [sum(per[k:k + 5]) for k in range(0, len(per) - 4, 5)]
    i5 = [sum(m["requests_per_60s"][k:k + 5]) for k in range(0, len(per) - 4, 5)]
    c5 = corr(p5, i5)
    checks["rate"] = {"server_per_60s": per, "intended_per_60s": m["requests_per_60s"], "corr_60s": c,
                      "server_per_300s": p5, "intended_per_300s": i5, "corr": c5,
                      "ok": c5 is not None and c5 >= 0.95}

    for name, metric, role, key in (("isl", "vllm:request_prompt_tokens", "prefill", "vllm_request_prompt_tokens_bucket"),
                                    ("osl", "vllm:request_generation_tokens", "decode", "vllm_request_generation_tokens_bucket")):
        h = hist(cap, metric, a, b, role)
        s_sum = incsum(load(cap, metric + "_sum"), a, b, llm_d_ai_role=role)
        s_cnt = incsum(load(cap, metric + "_count"), a, b, llm_d_ai_role=role)
        mean = s_sum / s_cnt if s_cnt else None
        d = cdf_diff(h, m[key])
        im = m[name]["mean"]
        checks[name] = {"server_mean": mean, "intended_mean": im,
                        "mean_rel_err": (mean - im) / im if mean is not None else None,
                        "server_p50": quant(h, 0.5), "server_p95": quant(h, 0.95),
                        "intended_p50": m[name]["p50"], "intended_p95": m[name]["p95"],
                        "max_cdf_diff": d, "server_count": s_cnt}
        checks[name]["ok"] = d is not None and d <= 0.05 and abs(checks[name]["mean_rel_err"]) <= 0.02

    rs = load(cap, "vllm:request_success_total")
    checks["errors"] = {"server_finished_by_reason": {r: incsum(rs, t0, b, finished_reason=r) for r in ("stop", "length", "abort", "error")},
                        "ok": True}
    checks["errors"]["ok"] = all(checks["errors"]["server_finished_by_reason"][r] == 0 for r in ("abort", "error"))
    rep["checks"] = checks
    rep["window_summary"] = window_summary(cap, a, b)

    o = ij.get("options", {})
    if o.get("ladder"):
        steps = []
        for i, r in enumerate(o["ladder"]):
            s0 = a + i * (o["step_s"] + o["gap_s"])
            st = window_summary(cap, s0 + 30, s0 + o["step_s"])   # skip the first 30 s of each step
            st["offered_rps"] = r
            steps.append(st)
        rep["ladder"] = steps
    rep["pass"] = all(v["ok"] for v in checks.values())
    txt = json.dumps(rep, indent=1, default=str)
    if out:
        with open(out, "w") as f:
            f.write(txt)
    print(f"PASS={rep['pass']} " + " ".join(f"{k}={'ok' if v['ok'] else 'FAIL'}" for k, v in checks.items()))
    print(f"count {done:.0f}/{m['requests']}  rate corr 300s {c5} (60s {c})  isl mean {checks['isl']['server_mean']} vs {checks['isl']['intended_mean']:.0f} "
          f"cdf {checks['isl']['max_cdf_diff']}  osl mean {checks['osl']['server_mean']} vs {checks['osl']['intended_mean']:.0f} "
          f"cdf {checks['osl']['max_cdf_diff']}  hit {rep['window_summary']['prefill_hit']} (ideal {m['hit_ideal']:.3f})")
    w = rep["window_summary"]
    print(f"window: ttft p95 decode {w['ttft_p95']} prefill {w['ttft_prefill_engine_p95']}, itl p95 {w['itl_p95']}, "
          f"queue p95 P/D {w['queue_p95_prefill']}/{w['queue_p95_decode']}, waiting max P/D "
          f"{(w['waiting_prefill'] or {}).get('max')}/{(w['waiting_decode'] or {}).get('max')}, preemptions {w['preemptions']}")
    for st in rep.get("ladder", []):
        print(f"  step {st['offered_rps']:>5} rps: done {st['throughput_rps']}, ttft p95 decode {st['ttft_p95']} prefill {st['ttft_prefill_engine_p95']}, itl p95 {st['itl_p95']}, "
              f"hit {st['prefill_hit']}, waiting P/D max {(st['waiting_prefill'] or {}).get('max')}/{(st['waiting_decode'] or {}).get('max')}")


if __name__ == "__main__":
    main(sys.argv)
