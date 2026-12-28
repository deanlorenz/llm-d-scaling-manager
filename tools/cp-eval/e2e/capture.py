#!/usr/bin/env python3
"""Capture a test window from the namespace Prometheus in the production export format, so the same
extract_export.py that reads the production export reads the test.

    NS=<ns> python3 -I capture.py <out-dir> <start-epoch> <end-epoch> [--step 15] [--chunk 3600]

Writes <out-dir>/<metric>.<chunk-start-epoch>.json (Prometheus query_range JSON; 'vllm:' is written
as 'vllm_' in the file name, as in the export) for every metric extract_export.py knows, plus the
inference-perf client gauges. The namespace Prometheus labels a pod's role as 'role' (from the
llm-d.ai/role pod label); it is renamed to 'llm_d_ai_role' as in the production export.
All queries of a time chunk go through one `oc exec` into the Prometheus pod (wget).
"""
import json
import os
import subprocess
import sys
import urllib.parse

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "trace"))
import extract_export as ex  # noqa: E402

NS = os.environ["NS"]
EXTRA = ["vllm:num_requests_running", "vllm:num_requests_waiting", "vllm:kv_cache_usage_perc",
         "vllm:prompt_tokens_total", "vllm:generation_tokens_total",
         "vllm:time_to_first_token_seconds_bucket", "vllm:inter_token_latency_seconds_bucket",
         "vllm:request_success_total", "vllm:num_preemptions_total",
         "vllm:num_requests_waiting_by_reason", "vllm:num_requests_kv_fetch_by_stage",
         "vllm:request_queue_time_seconds_bucket", "vllm:request_prefill_time_seconds_bucket",
         "vllm:request_time_per_output_token_seconds_bucket", "vllm:request_prefill_kv_computed_tokens_bucket",
         "vllm:request_prefill_kv_computed_tokens_sum", "vllm:request_prefill_kv_computed_tokens_count",
         "inference_perf_requests_in_flight", "inference_perf_requests_queued"]


def batch(queries, start, end, step):
    """All query_range calls of one chunk in ONE oc exec (each exec costs ~3 s): {query: json}."""
    pod = subprocess.run(["oc", "-n", NS, "get", "pods", "-l", "app=cp-eval-prometheus", "-o",
                          "jsonpath={.items[0].metadata.name}"], capture_output=True, text=True, check=True).stdout
    sh = []
    for i, q in enumerate(queries):
        url = (f"http://localhost:9090/api/v1/query_range?query={urllib.parse.quote(q, safe='')}"
               f"&start={start}&end={end}&step={step}s")
        sh.append(f"echo '@@@ {i}'; wget -qO- '{url}'; echo")
    r = subprocess.run(["oc", "-n", NS, "exec", "-i", pod, "--", "sh"], input="\n".join(sh) + "\n",
                       capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f"oc exec: {r.stderr.strip()[:300]}")
    out, cur, buf = {}, None, []
    for line in r.stdout.splitlines():
        if line.startswith("@@@ "):
            if cur is not None:
                out[queries[cur]] = json.loads("".join(buf) or "{}")
            cur, buf = int(line[4:]), []
        else:
            buf.append(line)
    if cur is not None:
        out[queries[cur]] = json.loads("".join(buf) or "{}")
    return out


def main(argv):
    out, start, end = argv[1], int(argv[2]), int(argv[3])
    step = int(argv[argv.index("--step") + 1]) if "--step" in argv else 15
    chunk = int(argv[argv.index("--chunk") + 1]) if "--chunk" in argv else 3600
    os.makedirs(out, exist_ok=True)
    names = list(dict.fromkeys(ex.COUNTERS + ex.GAUGES + ex.INFOS + EXTRA))
    n = {m: 0 for m in names}
    for c0 in range(start, end, chunk):
        c1 = min(c0 + chunk, end)
        qs = {m: f'{{__name__="{m}"}}' for m in names}
        res = batch(list(qs.values()), c0, c1, step)
        for m in names:
            d = res.get(qs[m], {})
            for s in d.get("data", {}).get("result", []):
                lab = s["metric"]
                if "role" in lab:
                    lab["llm_d_ai_role"] = lab.pop("role")
                n[m] += 1
            with open(os.path.join(out, f"{m.replace('vllm:', 'vllm_', 1)}.{c0}.json"), "w") as f:
                json.dump(d, f)
    for m in names:
        print(f"{m}: {n[m]} series", file=sys.stderr)

if __name__ == "__main__":
    main(sys.argv)
