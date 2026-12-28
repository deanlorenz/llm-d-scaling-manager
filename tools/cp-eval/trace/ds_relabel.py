#!/usr/bin/env python3
"""Label an aggregated-serving export so the P/D tools (derive_spec.py, hour_spec.py) can read it.

Usage: ds_relabel.py <aggregates.json> <out.json>

In aggregated serving there is no llm_d_ai_role label: each pod runs prefill and decode for the
requests it gets, so one request is counted once (like the decode role in P/D) and all prompt tokens
pass through one prefill (like the prefill role in P/D). This writes a copy in which every vllm:
entry with no llm_d_ai_role gets one:
  vllm:request_* families               -> "decode"  (one count per request, ISL/OSL histograms)
  every other vllm: family              -> "prefill" (prompt tokens by source, prefix cache, ...)
Nothing is duplicated, so families the tools read without a role filter (the reuse gap) keep their
counts. Entries that already have a role, and non-vllm families (EPP), are copied unchanged.
"""
import json
import sys


def role_for(metric):
    return "decode" if metric.startswith("vllm:request_") else "prefill"


def relabel(entries, metric):
    out = []
    for e in entries:
        e = dict(e)
        if metric.startswith("vllm:") and "llm_d_ai_role" not in e.get("labels", {}):
            e["labels"] = dict(e["labels"], llm_d_ai_role=role_for(metric))
        out.append(e)
    return out


def main():
    d = json.load(open(sys.argv[1]))
    n = 0
    for sec in ("counters", "binned", "gauges"):
        for m, entries in list(d.get(sec, {}).items()):
            if isinstance(entries, list):
                before = sum(1 for e in entries if "llm_d_ai_role" in e.get("labels", {}))
                d[sec][m] = relabel(entries, m)
                n += sum(1 for e in d[sec][m] if "llm_d_ai_role" in e.get("labels", {})) - before
    d["relabeled_aggregated"] = True
    json.dump(d, open(sys.argv[2], "w"))
    print(f"labeled {n} entries")


if __name__ == "__main__":
    main()
