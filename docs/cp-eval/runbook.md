# cp-eval runbook: a production-shaped benchmark on an existing environment

This runbook takes a production metrics export and produces a load test with the same statistical shape: arrival rate over time, prompt and output lengths, and shared-prefix reuse. It replays the test against an environment that is already running, exports the server metrics of the run, and checks that the servers saw the intended workload. The verified run is the measured side of the capacity-planner and BLIS comparison ([analysis-playbook.md](analysis-playbook.md)).

**The runbook does not deploy, configure or change the environment.** The environment's owner sets it up the way they want. The runbook only adds a CPU-only client Job and then reads metrics. Its tools are in `tools/cp-eval/` (`trace/`, `bench/`, `e2e/verify.py`).

**Confidentiality.** Production exports and everything derived from them stay where the exports are kept. That covers aggregates, specs, traces, `intended.json`, and the exports and verify reports of a production-shaped run. Never commit them, push them or put them in a document.

## 0. What the environment provides

| need | details |
|---|---|
| an inference endpoint | an OpenAI-compatible base URL (normally the router), the served model name, and a tokenizer for that model (a Hugging Face id or a path) |
| a place to run the client | a namespace where you can create a Job and ConfigMaps, and which can reach the endpoint. The client is [inference-perf](https://github.com/kubernetes-sigs/inference-perf), pinned to commit 867ee5d by image digest. Give it 8 CPUs and 16 GiB to start with |
| a Hugging Face token (optional) | a Secret with the key `HF_TOKEN`, if the tokenizer has to be downloaded |
| server metrics | the vLLM engine metrics (and the router's, if any) in a Prometheus that you can export a time window from. The P/D role must be in the label `llm_d_ai_role` (`prefill`, `decode`). Several series per pod, such as one per DP rank (`engine` label), are summed |
| an exporter | any tool that writes Prometheus `query_range` JSON as one file per metric per time chunk, named `<metric>.<chunk-start-epoch>.json`, with `vllm:` written as `vllm_`. The BLIS side's export kit (`make-planner-export.sh`) does this. Give it the list `tools/cp-eval/bench/export-metrics-cp-eval.md`. It is the kit's default list (what the BLIS conversion reads) plus everything the capacity planner reads (its required, TPOT and TTFT series, the coordinator series, kube-state-metrics) and everything `verify.py` and the comparison read. The kit's default list alone is **not enough** for the capacity planner. For a long production window, `tools/cp-eval/bench/export-metrics-cp-min.md` is the smaller list that still lets the planner answer |
| a production export (input to §1) | the same: exported with `export-metrics-cp-eval.md` (or at least `export-metrics-cp-min.md`), so that the planner can be trained on it |

**Record the deployment once per configuration:** engine flags for each role, router configuration, image digests, GPU type, and the node of each pod. The export kit writes most of this into `window.txt`, from the files you give it. A run is only comparable with predictions for the configuration it ran on.

## 1. Production metrics → workload spec

```sh
T=tools/cp-eval/trace; P=<confidential dir>/<name>
python3 -I $T/extract_export.py <production-export-dir> $P/agg.json                 # whole-window aggregates (histogram buckets)
python3 -I $T/extract_export.py <production-export-dir> $P/agg-60s.json --bin-s 60 --bin-all
python3 -I $T/hour_spec.py $P/agg-60s.json $P/hour-summary.json $P/hour-spec.json   # default: the hour with the median request count
```

The spec for one hour holds:
- the request rate per 60 s;
- the ISL and OSL histograms;
- the hit target, which is the fraction of prefill prompt tokens not computed, counting every cache tier;
- the mean prefix reuse gap.

## 2. Spec → trace (Mooncake JSONL, one row per request)

`synth.py` writes a trace and a `<trace>.intended.json` next to it. The intended file says what the servers should see in the measured window:
- the request count;
- requests per 60 s and per 300 s;
- the ISL and OSL histograms, in vLLM's buckets;
- the ideal hit rate, and an LRU estimate for a given cache size.

- **Prompts** are production-identical: same lengths, same shared-prefix structure. Cap them only if the model cannot take them: `--max-model-len L` caps OSL at L−1024, then ISL at L−OSL−32, and `intended.json` reports the capped share. Do not tune the trace to the environment. The environment's own cache decides the hit rate it reaches.
- **Rate.** The timestamps carry the rate, and inference-perf replays them in one `trace_replay` stage.
  - *Calibration ladder*: Poisson steps with empty gaps between them, after a warm-up: `--ladder r1,r2,... --step-s S --gap-s 60 --warmup-s 120`.
    - Choose rates that bracket the expected knee.
    - Use long steps (S ≥ 300 s). On P/D, the KV hand-off and the decode concurrency need minutes to reach steady state, and short steps over-estimate sustained capacity.
  - *Production hour*: the hour's rate shape, multiplied by `--rate-scale X`, with `--duration-s 2700 --warmup-s 300`.
- `--lru-blocks N` adds the LRU hit estimate for an N-block cache (128-token blocks).
- `--vllm-buckets $P/agg.json` gives `intended.json` the histogram buckets of the production export.

```sh
python3 -I $T/synth.py $P/hour-spec.json $P/ladder.jsonl.gz --ladder <r1,...> --step-s 300 --gap-s 60 --warmup-s 120 \
    --lru-blocks N --vllm-buckets $P/agg.json
python3 -I $T/synth.py $P/hour-spec.json $P/hour-x.jsonl.gz --rate-scale X --duration-s 2700 --warmup-s 300 \
    --lru-blocks N --vllm-buckets $P/agg.json
python3 -I $T/check.py $P/hour-x.jsonl.gz      # the trace's own rate, lengths and hit rate, before any run
```

## 3. Dry run (no GPUs)

Replay the trace with the exact client path for a few minutes. Point it at a cheap endpoint, for example the [llm-d inference simulator](https://github.com/llm-d/llm-d-inference-sim), and use the same tokenizer and a short `DEADLINE`. This catches tokenizer, trace-carrier and configuration errors before they cost a GPU run.

## 4. Run the client

```sh
NS=<ns> BASE_URL=<http://router:port> MODEL=<served model name> TRACE=$P/hour-x.jsonl.gz OUT=<confidential dir>/runs \
  [KUBECTL=oc] [TOKENIZER=<id or path>] [HF_SECRET=<secret>] [CPU=8 MEM=16] [DEADLINE=<s>] \
  bash tools/cp-eval/bench/run-client.sh <run-name>
```

What it does:
1. Writes the inference-perf config:
   - one `trace_replay` stage, open loop (`worker_max_concurrency: 0`);
   - `ignore_eos`, so output lengths follow the trace;
   - streaming completions.
2. Carries the trace in ConfigMap chunks that an init container joins, so a trace of any size works. The sha256 is logged on both sides.
3. Waits for the Job, keeps its log, then deletes the Job and its ConfigMaps.
4. Writes `<run-name>/window.txt`: the replay's `T0` and `T1`, and the window to export, `EXPORT_FROM_ISO` = T0 − 60 s to `EXPORT_TO_ISO` = T1 + 30 s.

`DEADLINE` is the Job's time limit. By default it is the trace span + 20 min. An overloaded run keeps the stage open until its last request finishes or times out (`request_timeout` 1800 s).

**Client capacity.** One 8-CPU client held 200 req/s with 2000-token prompts. Building prompts costs about 25 req/s per CPU. Longer prompts cost more, so check the client log for schedule lag, and raise `CPU`/`WORKERS` if it falls behind.

## 5. Export the run window and verify

Export `EXPORT_FROM_ISO`..`EXPORT_TO_ISO` with the environment's exporter. With the export kit:

```sh
PROFILE=<model profile> FROM_ISO=<EXPORT_FROM_ISO> TO_ISO=<EXPORT_TO_ISO> WORK=<dir> \
  bash make-planner-export.sh --f <repo>/tools/cp-eval/bench/export-metrics-cp-eval.md
```

**Check the export before you hand it over.** The log's `metric list:` line must name `export-metrics-cp-eval.md` and give its count, not the kit's default 66. Then, in `planner-export-series.txt`, these must be above 0:

| series | why |
|---|---|
| `vllm:kv_cache_usage_perc` | the planner finds no replica without it |
| `vllm:request_prefill_kv_computed_tokens_sum`, `vllm:num_requests_waiting`, `vllm:inter_token_latency_seconds_sum` | the planner's TTFT and TPOT inputs |
| `llm_d_epp_request_ttft_seconds_bucket`, `llm_d_epp_request_streaming_tpot_seconds_bucket` | the router latency the planner is scored against (if a router runs) |
| `llm_d_coordinator_request_total`, `llm_d_coordinator_request_ttft_seconds_bucket` | if a coordinator fronts the router: without them the planner refuses the recording (each request passes the router once per phase) |
| `kube_pod_labels`, `kube_pod_info` | roles and readiness from kube-state-metrics |

A 0 there means the series is not scraped. Fix the scrape (for example a ServiceMonitor for the coordinator) before the next run; a re-export cannot recover it. A metric missing from an export that **is** scraped can be added afterwards: add it to the list, set the profile's `EXPORT_DIR` to the export's folder, and rerun with the same window and chunk size. The kit fetches only what is missing.

Then:

```sh
python3 -I tools/cp-eval/e2e/verify.py <export-dir> $P/hour-x.jsonl.gz.intended.json <T0> --lag-s 120 --out verify.json
```

`verify.py` reads the server counters over the measured window, `[T0 + warm-up, T0 + warm-up + duration + lag]`.

| check | server metric (role) | pass |
|---|---|---|
| count | `vllm:request_generation_tokens_count` (decode) | within 2 % of intended |
| rate shape | the same, per 300 s bin (60 s also reported) | correlation ≥ 0.95 |
| ISL | `vllm:request_prompt_tokens` histogram (prefill) | max CDF difference ≤ 0.05; mean within 2 % |
| OSL | `vllm:request_generation_tokens` histogram (decode) | max CDF difference ≤ 0.05; mean within 2 % |
| errors | `vllm:request_success_total`, reason `abort` / `error` | 0 |

These pass marks check only one thing: that the servers saw the trace. They say nothing about how well the environment or any predictor performs.

**Reported, not checked.** For the window, and for each ladder step from 30 s after its start:
- throughput;
- the prefill prefix hit (GPU) and the prefill not-computed fraction (every tier);
- TTFT at the router (user-facing), at the prefill engine and at the decode engine;
- router TPOT, ITL and queue times;
- waiting and running requests, KV usage, preemptions.

**Reading a failed check:**
- **Past the environment's sustained capacity,** the servers count completions, not arrivals. The count and rate checks then fail, and the requests still in flight at the cut bias OSL low. The ISL distribution still holds.
- **Requests the router rejects** (for example a 429 when a flow-control queue TTL expires) never reach decode. They show up as a count shortfall here and as failures in the client log, and a prefill engine may have served them first.
- **A client that times out a request** is not counted as an abort by vLLM v0.34.0. That also shows up as a count shortfall.

**Consistency.** Repeat a trace with the same `base_seed` after a fresh restart. Count, ISL and OSL must match the intended values on every run. Compare hit rates and latencies between the runs.

## 6. Ladder first, then the hour

1. Run the ladder trace, then sections 4–5. The per-step table is the measured load-latency curve. The knee is where queues start to grow and TTFT leaves its floor.
2. Pick the hour's rate scale from that table: the target mean rate divided by the spec's `rate_mean` (in `hour-summary.json`). Generate the hour trace and run it.
3. Hand the verified exports, `verify.json` and the deployment record to the comparison ([analysis-playbook.md](analysis-playbook.md)). The predictions there must be made from inputs that are fixed before the run they are compared with.

## 7. Notes from the tooling runs

These notes come from runs on a 1P+1D Qwen3-8B fleet, at 131072 context and with RDMA. That fleet's setup is in [env-tooling-cluster.md](env-tooling-cluster.md). It is not needed for this runbook.
- **TTFT on P/D.** The decode engine's `time_to_first_token` starts when decode receives the request, which is after prefill and the KV transfer. Use the router's TTFT where it exists. Otherwise use the prefill engine's TTFT plus the transfer time.
- **Hand-off saturation.** The signs are prefill KV usage near 100 % with `Running 0` and `Waiting > 0`, and `num_requests_kv_fetch_by_stage` waiting-to-start rising on decode. A ladder with 180 s steps put the plateau 2–3× above what a one-hour run then sustained.
- **KV-transfer failures.** With `kv_load_failure_policy: fail`, a failed NIXL load ends the request early with `finished_reason=error`, which lowers the measured OSL. Note the policy in the deployment record.
- **No role label** (aggregated serving, a simulator): `verify.py --any-role`.
