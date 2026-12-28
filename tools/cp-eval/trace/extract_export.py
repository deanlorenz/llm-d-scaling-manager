#!/usr/bin/env python3
"""Reduce a planner metrics export (Prometheus query_range JSON, one file per metric per time chunk,
named <metric>.<start-epoch>.json) to small workload aggregates for the trace synthesizer.

    python3 -I extract_export.py <export-dir> <out.json> [--bin-s 300] [--bin-all]

For every counter-like series (names ending _total, _bucket, _count, _sum) it computes the increase
over the whole window, handling counter resets, and sums it over pods. Series are grouped by
role (label llm_d_ai_role) plus the labels that carry meaning (le, source, reason, ...); pod/instance
identity labels are dropped. A few counters are also binned in time (--bin-s). Gauges get a mean.
Info metrics (_info) keep their distinct label sets.

The output holds production-derived numbers: keep it in a git-ignored place.
"""
import json
import os
import sys
from collections import defaultdict

COUNTERS = [
    "vllm:request_prompt_tokens_bucket", "vllm:request_prompt_tokens_count", "vllm:request_prompt_tokens_sum",
    "vllm:request_generation_tokens_bucket", "vllm:request_generation_tokens_count",
    "vllm:request_generation_tokens_sum",
    "vllm:prefix_cache_hits_total", "vllm:prefix_cache_queries_total",
    "vllm:external_prefix_cache_hits_total", "vllm:external_prefix_cache_queries_total",
    "vllm:prompt_tokens_by_source_total", "vllm:prompt_tokens_cached_by_source_total",
    "vllm:prompt_tokens_cached_total",
    "llm_d_epp_request_cached_tokens_bucket", "llm_d_epp_request_cached_tokens_count",
    "llm_d_epp_request_cached_tokens_sum",
    "llm_d_epp_prefix_prompt_tokens_count", "llm_d_epp_prefix_prompt_tokens_sum",
    "vllm:kv_block_reuse_gap_seconds_bucket", "vllm:kv_block_reuse_gap_seconds_count",
    "vllm:kv_block_reuse_gap_seconds_sum",
    "vllm:kv_block_idle_before_evict_seconds_bucket", "vllm:kv_block_idle_before_evict_seconds_count",
    "vllm:kv_block_lifetime_seconds_bucket", "vllm:kv_block_lifetime_seconds_count",
    "vllm:kv_offload_tiering_chunk_hits_total", "vllm:kv_offload_tiering_chunk_queries_total",
]
BINNED = {"vllm:request_prompt_tokens_count", "vllm:request_prompt_tokens_sum",
          "vllm:request_generation_tokens_sum",
          "vllm:prefix_cache_hits_total", "vllm:prefix_cache_queries_total"}
GAUGES = ["vllm:kv_cache_usage_perc", "vllm:num_requests_running", "vllm:num_requests_waiting"]
INFOS = ["vllm:cache_config_info", "vllm:kv_offload_config_info"]
DROP = {"__name__", "cluster", "container", "endpoint", "engine", "instance", "job", "namespace", "pod",
        "prometheus", "model_name", "service"}


def file_metric(fn):
    return fn.rsplit(".", 2)[0]


def norm(name):
    # export file names use '_' where the metric name has ':' (vllm_ -> vllm:)
    return name.replace("vllm_", "vllm:", 1) if name.startswith("vllm_") else name


def group_key(labels):
    keep = []
    for k, v in sorted(labels.items()):
        if k in DROP or k.startswith(("leaderworkerset_", "disaggregatedset_")):
            continue
        if k.startswith("llm_d_ai_") and k != "llm_d_ai_role":
            continue
        keep.append((k, v))
    return tuple(keep)


def series_id(labels):
    return tuple(sorted(labels.items()))


def main():
    exp, out = sys.argv[1], sys.argv[2]
    bin_s = int(sys.argv[sys.argv.index("--bin-s") + 1]) if "--bin-s" in sys.argv else 300
    if "--bin-all" in sys.argv:   # bin every vllm counter too (needed to slice one hour); EPP stays unbinned (too many series)
        BINNED.update(m for m in COUNTERS if m.startswith("vllm:"))
    files = defaultdict(list)
    for fn in os.listdir(exp):
        if fn.endswith(".json"):
            files[norm(file_metric(fn))].append(fn)
    res = {"counters": {}, "binned": {}, "gauges": {}, "infos": {}, "window": None, "bin_s": bin_s}
    tmin, tmax = None, None
    for metric in COUNTERS + GAUGES + INFOS:
        fns = sorted(files.get(metric, []), key=lambda f: int(f.rsplit(".", 2)[1]))
        if not fns:
            continue
        last = {}                       # series -> last value (across chunks, in time order)
        inc = defaultdict(float)        # group -> increase
        binned = defaultdict(lambda: defaultdict(float))
        gsum, gn = defaultdict(float), defaultdict(int)
        infos = set()
        for fn in fns:
            with open(os.path.join(exp, fn)) as f:
                d = json.load(f)
            for s in d.get("data", {}).get("result", []):
                lab = s["metric"]
                g = group_key(lab)
                if metric in INFOS:
                    infos.add(g)
                    continue
                sid = series_id(lab)
                for ts, v in s["values"]:
                    ts, v = float(ts), float(v)
                    tmin = ts if tmin is None or ts < tmin else tmin
                    tmax = ts if tmax is None or ts > tmax else tmax
                    if metric in GAUGES:
                        gsum[g] += v
                        gn[g] += 1
                        continue
                    p = last.get(sid)
                    if p is not None:
                        dv = v - p if v >= p else v   # reset: count from 0
                        inc[g] += dv
                        if metric in BINNED:
                            binned[g][int(ts // bin_s) * bin_s] += dv
                    last[sid] = v
        if metric in INFOS:
            res["infos"][metric] = [dict(g) for g in sorted(infos)]
        elif metric in GAUGES:
            res["gauges"][metric] = [{"labels": dict(g), "mean": gsum[g] / gn[g]} for g in sorted(gsum)]
        else:
            res["counters"][metric] = [{"labels": dict(g), "increase": inc[g]} for g in sorted(inc)]
            if metric in BINNED:
                res["binned"][metric] = [{"labels": dict(g), "bins": sorted(binned[g].items())}
                                         for g in sorted(binned)]
        print(f"{metric}: {len(fns)} files", file=sys.stderr)
    res["window"] = [tmin, tmax]
    with open(out, "w") as f:
        json.dump(res, f)


if __name__ == "__main__":
    main()
