# cp-eval analysis playbook: capacity-planner predictions vs measured runs

This playbook turns verified benchmark runs ([runbook.md](runbook.md)) into a table of what the capacity planner (CP) predicted beside what the servers measured.

The result is the table itself: every predicted quantity, its measured counterpart, their ratio, and the flags and refusals CP attached. The playbook sets no pass mark and gives no verdict. BLIS predictions go into the same table, made from the same inputs.

The planner build is `capacity-planner` from the `client/capacity-planner-panel` line (cd08487 or later). Its own guides are in that tree: `docs/guides/record-for-capacity-planner/`, `docs/guides/capacity-planner/check.md` and `metrics.md`.

## 1. What a run must provide

| need | why | where it comes from |
|---|---|---|
| a run that passed the fidelity checks of `verify.py` | the comparison only means something if the servers saw the intended workload | runbook section 5 |
| the run window in a Prometheus CP can query | CP reads Prometheus (or Grafana), not export files | the live Prometheus, or an export loaded offline (section 2) |
| router (EPP) TTFT/TPOT series | CP predicts user-facing TTFT/TPOT and scores against the router's histograms. Without them only engine-side figures can be compared, and on P/D the engine TTFT covers one side only | the deployment's router metrics |
| the P/D role of each pod | CP reads it from kube-state-metrics (`kube_pod_labels{label_llm_d_ai_role}`), or from `--role-of` pod-name prefixes | kube-state-metrics, or the pod names |
| engine flags per role, accelerator, vLLM version, model `config.json` | CP prices the engines from them | the deployment record |
| windows of 1 h or more, with 100+ requests per 5-min step | CP's self-check and per-step p90 scoring need them | the production-hour runs |
| decode KV fill that spans at least 0.30 within 0.15–0.80 | a validated decode line; otherwise CP flags `DecodeFallbackLine` | the ladder's upper steps usually provide it |
| fine TPOT histogram buckets | otherwise TPOT percentiles are refused (`TPOTBucketTooWide`) | vLLM `--custom-histogram-buckets`, router TPOT buckets |

Record which of these a run lacks. Every gap is a column in the results, not a reason to drop the run.

## 2. Recording a window for CP

**From a live Prometheus:**

```sh
CP=capacity-planner
$CP capture --prometheus <url> --namespace <ns> [--kube-state-metrics | --role-of prefill=app=<prefill pod prefix> --role-of decode=app=<decode pod prefix>] \
  --accelerator <GPU product> --vllm-version <x.y> --engine vllm --engine-args "<decode flags>" --prefill-engine-args "<prefill flags>" \
  --model-config <config.json> --from <window start - 300 s> --to <window end> --step 15s --record-engine-detail -o run.capture.jsonl.gz
$CP generate -in run.capture.jsonl.gz -o run.jsonl.gz
```

**From an export folder** (the export kit's raw-sample JSON): follow the planner guide's "Loading a manual export":
1. `hack/promjson-to-openmetrics.py`.
2. `promtool tsdb create-blocks-from openmetrics`.
3. A local `prometheus` with the printed lookback.
4. `capture --kube-state-metrics` from `CAPTURE_FROM`.

Keep every `flag:` and `caveat:` line that `capture` and `generate` print. They go into the results.

## 3. Predictions

Make each prediction from one recording and compare it with a run whose measurements that recording does not contain.

| question | command | quantities |
|---|---|---|
| capacity of the fleet | `$CP replicas-to-slo --recording fit.jsonl.gz --ttft-percentile 90 --tpot-percentile 90 -o json` | prefill knee, decode knee (and what binds it), operating rate, mean TPOT, TTFT at the operating rate |
| latency at given loads | `$CP at-replicas --recording fit.jsonl.gz --load <r1>r/s ... --ttft <target> --tpot <target> -o json` | TTFT p50/p90 and TPOT mean at each load, or a refusal (`Saturated`), plus the fleet knee. The targets only decide the summary marks; record the figures, not the marks |
| one rate | `$CP replicas-to-slo --recording fit.jsonl.gz --rate <r> --ttft-percentile <p> -o json` | the same at that rate, one percentile per call |
| CP's own scoring | `$CP backtest --fit fit.jsonl.gz --test test.jsonl.gz [--levels levels.json] -o json` | per 5-min step (or per ladder level): predicted, measured and ratio for TTFT mean/p50/p90/p95 and TPOT mean/p50/p90/p95. It needs router series, and the fit must end before the test begins |
| blind form | `$CP strip-latency`, then `predict`, then `compare` | the same as backtest; the test window's latencies are removed before predicting |

`--assume-*` options supply an input CP could not learn, such as `--assume-vp` or `--assume-itl-b floor`. Use one only after recording the refusal it replaces, and label every figure made with it. Leave everything else at CP's defaults.

## 4. Measured counterparts

Take the measured values over each run's measured window (from `verify.json`), or over each ladder step from 30 s after its start.

| CP quantity | measured counterpart | notes |
|---|---|---|
| knee / capacity | ladder: finished vs offered per step; hours: whether the rate was sustained for the hour (count check, queues) | short ladder steps over-state sustained capacity; keep both |
| mean TPOT | `vllm:request_time_per_output_token_seconds` sum/count, decode | per request; `inter_token_latency` is per token |
| TTFT mean/p50/p90 | the router's `llm_d_epp_request_ttft_seconds` | without router series, on P/D: prefill engine e2e + decode engine TTFT. The mean of the sum is exact; a percentile of the sum is at most the sum of the percentiles. State which was used |
| TPOT p90 | the router's `llm_d_epp_request_streaming_tpot_seconds`, or `vllm:request_time_per_output_token_seconds` buckets | bucket width limits the comparison; mark values that fall inside one bucket |

`verify.py` reports most of these (`window_summary`, and per step on a ladder).

## 5. The results table

One row per (prediction source, test run or step, quantity):

| prediction from | tested on | rate | quantity | predicted (band) | measured | ratio predicted/measured | CP flags / refusal | assumptions |
|---|---|---|---|---|---|---|---|---|

Then add:
- for each quantity, the list of ratios over all rows, and the rows where CP refused;
- where CP names a bounding mechanism (for example "decode, fit top" or "KV pull saturates decode"), what the measured run showed;
- CP's own `backtest` summary where it ran: steps, median ratio, within 20 %, read low, refused;
- everything from section 1 that the run lacked.

Leave the judgment to the reader.

## 6. Order of work on a new environment

1. Ladder run and one production-hour run, both verified (runbook).
2. Capture both (section 2), then read the flags.
3. `replicas-to-slo` and `at-replicas` from the ladder recording, compared with the hour run.
4. Further hour runs at other rates, with their predictions made before each run from the earlier recordings.
5. `backtest` wherever the router series exist.
6. BLIS from the same recordings and scenarios, in the same table.
