#!/usr/bin/env python3
"""aggregates.json (from extract_export.py) -> workload summary + a synth.py spec.

    python3 -I derive_spec.py <aggregates.json> <summary.json> <spec.json> [--model model.json]

Measured (from the export): request count and rate profile (decode-side request_prompt_tokens_count,
binned), ISL histogram (request_prompt_tokens_bucket, decode role = one count per request), OSL
histogram (request_generation_tokens_bucket, decode role), prompt tokens by source per role, the
token-weighted fraction not computed on prefill (1 - local_compute / all prompt tokens), prefill
block reuse gaps and idle-before-evict, KV cache sizes (cache_config_info, kv_offload_config_info).

Modelled (from --model, else the defaults below, all assumptions): groups, system prefix tokens,
p_new, live_contexts (default: Little's law, mean rate x mean reuse gap), the infinite-cache hit target
(default: the measured not-computed fraction on prefill), the arrival steps of the trial trace.
The outputs hold production numbers: keep them in git-ignored places.
"""
import json
import math
import sys

DEFAULT_MODEL = {"groups": 8, "system_prefix_tokens": 4096, "p_new": 0.02, "hit_spread": 30,
                 "candidates": 16, "block_size": 128, "seed": 11,
                 "steps": [{"rate": "mean", "duration_s": 300, "gap_s": 0},
                           {"rate": "mean", "duration_s": 600, "gap_s": 120},
                           {"rate": "p95", "duration_s": 600, "gap_s": 0}]}


def main():
    a = sys.argv
    d = json.load(open(a[1]))
    model = dict(DEFAULT_MODEL)
    if "--model" in a:
        model.update(json.load(open(a[a.index("--model") + 1])))
    C = d["counters"]

    def by(m, **f):
        return [e for e in C.get(m, []) if all(e["labels"].get(k) == v for k, v in f.items())]

    def one(m, role):
        return sum(e["increase"] for e in by(m, llm_d_ai_role=role))

    def hist(m, role):
        h = sorted(((math.inf if e["labels"]["le"] == "+Inf" else float(e["labels"]["le"])), e["increase"])
                   for e in by(m, llm_d_ai_role=role))
        return [[None if math.isinf(b) else b, c] for b, c in h]

    span = d["window"][1] - d["window"][0]
    s = {"window_h": span / 3600}
    n = one("vllm:request_prompt_tokens_count", "decode")
    s["requests"] = n
    s["rate_mean"] = n / span
    per = {}   # requests per time bin, summed over groups
    for e in d["binned"].get("vllm:request_prompt_tokens_count", []):
        if e["labels"].get("llm_d_ai_role") == "decode":
            for t, c in e["bins"]:
                per[t] = per.get(t, 0) + c
    rates = sorted(c / d["bin_s"] for t, c in sorted(per.items())[1:-1])   # drop partial edge bins
    if rates:
        s["rate_bins"] = {"bin_s": d["bin_s"], "p05": rates[int(0.05 * len(rates))],
                          "p50": rates[len(rates) // 2], "p95": rates[int(0.95 * len(rates))], "max": rates[-1]}
    s["isl_mean"] = one("vllm:request_prompt_tokens_sum", "decode") / n
    s["osl_mean"] = one("vllm:request_generation_tokens_sum", "decode") / n
    s["isl_hist"] = hist("vllm:request_prompt_tokens_bucket", "decode")
    s["osl_hist"] = hist("vllm:request_generation_tokens_bucket", "decode")
    for role in ("prefill", "decode"):
        src = {e["labels"]["source"]: e["increase"] for e in by("vllm:prompt_tokens_by_source_total", llm_d_ai_role=role)}
        tot = sum(src.values())
        s[f"{role}_tokens_by_source_frac"] = {k: v / tot for k, v in src.items()} if tot else {}
        cs = {e["labels"]["source"]: e["increase"] for e in by("vllm:prompt_tokens_cached_by_source_total", llm_d_ai_role=role)}
        s[f"{role}_cached_by_source_frac_of_prompt"] = {k: v / tot for k, v in cs.items()} if tot else {}
        q = one("vllm:prefix_cache_queries_total", role)
        s[f"{role}_device_prefix_hit"] = one("vllm:prefix_cache_hits_total", role) / q if q else None
    s["prefill_not_computed_frac"] = 1 - s["prefill_tokens_by_source_frac"].get("local_compute", 0)

    def ghist(m):
        h = sorted(((math.inf if e["labels"]["le"] == "+Inf" else float(e["labels"]["le"])), e["increase"]) for e in C.get(m, []))
        return h
    rg = ghist("vllm:kv_block_reuse_gap_seconds_bucket")
    if rg:
        tot = rg[-1][1]
        s["reuse_gap_q"] = {p: next(b for b, c in rg if c >= p * tot) for p in (0.1, 0.5, 0.9, 0.99)}
        gs = sum(e["increase"] for e in C.get("vllm:kv_block_reuse_gap_seconds_sum", []))
        gc = sum(e["increase"] for e in C.get("vllm:kv_block_reuse_gap_seconds_count", []))
        s["reuse_gap_mean_s"] = gs / gc if gc else None
    ie = ghist("vllm:kv_block_idle_before_evict_seconds_bucket")
    if ie:
        tot = ie[-1][1]
        s["idle_before_evict_q"] = {p: next(b for b, c in ie if c >= p * tot) for p in (0.1, 0.5, 0.9)}
    s["cache"] = [{k: i.get(k) for k in ("llm_d_ai_role", "block_size", "num_gpu_blocks", "kv_cache_size_tokens",
                                       "cache_dtype")} for i in d["infos"].get("vllm:cache_config_info", [])]
    s["offload"] = d["infos"].get("vllm:kv_offload_config_info", [])
    json.dump(s, open(a[2], "w"), indent=1)

    rate = {"mean": s["rate_mean"], "p95": s.get("rate_bins", {}).get("p95", s["rate_mean"]),
            "max": s.get("rate_bins", {}).get("max", s["rate_mean"])}
    K = model.get("live_contexts") or max(1, int(round(s["rate_mean"] * (s.get("reuse_gap_mean_s") or 30))))
    spec = {"_note": "derived from production metrics: confidential, never commit or push",
            "seed": model["seed"], "block_size": model["block_size"], "length_scale": model.get("length_scale", 1.0),
            "max_input_tokens": model.get("max_input_tokens"),
            "isl": {"hist": s["isl_hist"], "min": 16}, "osl": {"hist": s["osl_hist"], "min": 1},
            "prefix": {"hit_target": model.get("hit_target", round(s["prefill_not_computed_frac"], 4)),
                       "p_new": model["p_new"], "live_contexts": K, "groups": model["groups"],
                       "system_prefix_tokens": model["system_prefix_tokens"], "hit_spread": model["hit_spread"],
                       "candidates": model["candidates"]},
            "arrivals": {"steps": [dict(st, rate=rate[st["rate"]] if isinstance(st["rate"], str) else st["rate"])
                                   for st in model["steps"]]}}
    json.dump(spec, open(a[3], "w"), indent=1)
    print(json.dumps({"requests": round(n), "rate_mean": round(s["rate_mean"], 2), "K": K,
                      "hit_target": spec["prefix"]["hit_target"]}))


if __name__ == "__main__":
    main()
