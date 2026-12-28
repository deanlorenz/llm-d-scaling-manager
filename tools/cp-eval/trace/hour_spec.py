#!/usr/bin/env python3
"""One production hour -> synth.py spec ("production hour" mode).

    python3 -I hour_spec.py <aggregates-60s.json> <hour-summary.json> <hour-spec.json>
                            [--hour auto|N] [--model model.json]

Needs aggregates from `extract_export.py --bin-s 60 --bin-all` (every vLLM counter binned per 60 s).
--hour auto (default) picks the clock hour (fully inside the window) whose request count is the median
of all full hours; --hour N picks the N-th full hour (0-based).

From that hour's own increases (decode role = one count per request; prefill for cache sources):
  rate series per bin (requests per bin / bin_s), ISL and OSL histograms, the prefill token fraction NOT
  computed (hit target, D24), prefill block reuse-gap mean and histogram. If a family has no data in the
  hour, the 24 h value is used and the summary says so.
Modelled (from --model, else the defaults): groups, system_prefix_tokens, p_new, hit_spread, candidates,
block_size, seed. live_contexts is left unset: synth.py derives it from the run's rate x reuse_gap_mean_s.
The outputs hold production numbers and times: keep them in git-ignored places.
"""
import json
import math
import sys
import time

DEFAULT_MODEL = {"groups": 8, "system_prefix_tokens": 4096, "p_new": 0.02, "hit_spread": 30,
                 "candidates": 16, "block_size": 128, "seed": 11}


def main():
    a = sys.argv
    d = json.load(open(a[1]))
    model = dict(DEFAULT_MODEL)
    if "--model" in a:
        model.update({k: v for k, v in json.load(open(a[a.index("--model") + 1])).items() if not k.startswith("_")})
    which = a[a.index("--hour") + 1] if "--hour" in a else "auto"
    bs_ = d["bin_s"]
    B = d["binned"]

    def series(m, **f):
        """bin start -> summed increase, over groups whose labels match f."""
        out = {}
        for e in B.get(m, []):
            if all(e["labels"].get(k) == v for k, v in f.items()):
                for t, c in e["bins"]:
                    out[t] = out.get(t, 0.0) + c
        return out

    def in_hour(s, h0):
        return sum(c for t, c in s.items() if h0 <= t < h0 + 3600)

    req = series("vllm:request_prompt_tokens_count", llm_d_ai_role="decode")
    t0, t1 = d["window"]
    first = int(math.ceil(t0 / 3600) * 3600)
    hours = [h for h in range(first, int(t1) - 3600 + 1, 3600)]
    counts = [(in_hour(req, h), h) for h in hours]
    if which == "auto":
        pick = sorted(counts)[len(counts) // 2][1]
        why = "median request count among the full clock hours"
    else:
        pick = hours[int(which)]
        why = f"hour index {which}"
    h0 = pick
    rates = [req.get(t, 0.0) / bs_ for t in range(h0, h0 + 3600, bs_)]
    notes = []

    def hist(m, role):
        """cumulative le histogram (Prometheus buckets) for the hour; 24 h fallback."""
        by = {}
        for e in B.get(m, []):
            if e["labels"].get("llm_d_ai_role") == role:
                le = e["labels"]["le"]
                by[le] = by.get(le, 0.0) + sum(c for t, c in e["bins"] if h0 <= t < h0 + 3600)
        src = "hour"
        if not by or max(by.values()) == 0:
            src = "24h"
            by = {}
            for e in d["counters"].get(m, []):
                if e["labels"].get("llm_d_ai_role") == role:
                    by[e["labels"]["le"]] = by.get(e["labels"]["le"], 0.0) + e["increase"]
            notes.append(f"{m} {role}: no hour data, 24 h used")
        h = sorted(((math.inf if k == "+Inf" else float(k)), v) for k, v in by.items())
        return [[None if math.isinf(b) else b, c] for b, c in h], src

    isl, isl_src = hist("vllm:request_prompt_tokens_bucket", "decode")
    osl, osl_src = hist("vllm:request_generation_tokens_bucket", "decode")
    src = {}
    for e in B.get("vllm:prompt_tokens_by_source_total", []):
        if e["labels"].get("llm_d_ai_role") == "prefill":
            k = e["labels"]["source"]
            src[k] = src.get(k, 0.0) + sum(c for t, c in e["bins"] if h0 <= t < h0 + 3600)
    tot = sum(src.values())
    if tot:
        not_computed = 1 - src.get("local_compute", 0.0) / tot
        hit_src = "hour"
    else:
        s24 = {e["labels"]["source"]: e["increase"] for e in d["counters"]["vllm:prompt_tokens_by_source_total"]
               if e["labels"].get("llm_d_ai_role") == "prefill"}
        not_computed = 1 - s24.get("local_compute", 0.0) / sum(s24.values())
        hit_src = "24h"
        notes.append("prompt_tokens_by_source: no hour data, 24 h used")
    gs = in_hour(series("vllm:kv_block_reuse_gap_seconds_sum"), h0)
    gc = in_hour(series("vllm:kv_block_reuse_gap_seconds_count"), h0)
    gap_src = "hour"
    if not gc:
        gs = sum(e["increase"] for e in d["counters"].get("vllm:kv_block_reuse_gap_seconds_sum", []))
        gc = sum(e["increase"] for e in d["counters"].get("vllm:kv_block_reuse_gap_seconds_count", []))
        gap_src = "24h"
        notes.append("kv_block_reuse_gap: no hour data, 24 h used")
    gap_mean = gs / gc if gc else 30.0
    gap_hist = {}
    for e in B.get("vllm:kv_block_reuse_gap_seconds_bucket", []):
        le = e["labels"]["le"]
        gap_hist[le] = gap_hist.get(le, 0.0) + sum(c for t, c in e["bins"] if h0 <= t < h0 + 3600)
    n = sum(rates) * bs_
    summary = {"hour_start_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(h0)), "why": why,
               "full_hours": len(hours), "requests": n, "rate_mean": n / 3600, "rate_min_bin": min(rates),
               "rate_max_bin": max(rates), "bin_s": bs_,
               "sources": {"isl": isl_src, "osl": osl_src, "hit": hit_src, "reuse_gap": gap_src},
               "prefill_tokens_by_source_frac": {k: v / tot for k, v in src.items()} if tot else None,
               "not_computed_frac": not_computed, "reuse_gap_mean_s": gap_mean,
               "reuse_gap_hist": sorted(gap_hist.items(), key=lambda kv: float(kv[0].replace("+Inf", "inf"))),
               "hour_counts_sorted": sorted(c for c, _ in counts), "notes": notes}
    json.dump(summary, open(a[2], "w"), indent=1)
    spec = {"_note": "one production hour: confidential, never commit or push",
            "seed": model["seed"], "block_size": model["block_size"],
            "isl": {"hist": isl, "min": 16}, "osl": {"hist": osl, "min": 1},
            "prefix": {"hit_target": round(not_computed, 4), "p_new": model["p_new"],
                       "reuse_gap_mean_s": gap_mean, "groups": model["groups"],
                       "system_prefix_tokens": model["system_prefix_tokens"],
                       "hit_spread": model["hit_spread"], "candidates": model["candidates"]},
            "arrivals": {"series": {"bin_s": bs_, "rates": rates}}}
    json.dump(spec, open(a[3], "w"), indent=1)
    print(json.dumps({"hour": summary["hour_start_utc"], "rate_mean": round(summary["rate_mean"], 2),
                      "hit_target": spec["prefix"]["hit_target"], "sources": summary["sources"]}))


if __name__ == "__main__":
    main()
