# limit-planner: capture changes (draft)

Goal: gather, from the metrics that already exist, the per-class information the tool needs and today's capture drops.

## Today (read in `main` at c2387b44, `internal/whatifsource/optional.go`)
- The planner captures cycle inputs per step and a list of `OptionalSeries`. An optional series is recorded as a WINDOW total (counter increase over the window), optionally broken down by ONE label (`By`). Not time-resolved per class.
- Router series that matter (`llm_d_epp_request_total`, `request_input_tokens_*`, `request_cached_tokens_*`) are listed as Tier Diagnostic or CachedFleet, with no `By`: fleet-wide sums. No `fairness_id` or `priority` anywhere in the package. Checked by grep: `request_output_tokens_*` is captured, also fleet-wide (Tier Diagnostic); `flow_control_request_queue_duration_seconds` sum and count are captured `By: outcome` only (no class label); the router's TTFT, TPOT histograms are read as fleet-wide cycle inputs elsewhere (`internal/collector/registration/slo.go`, not read in detail). So every class dimension is missing.
- Missing series are recorded as absent and never fail a capture.

## Available at the router (llm-d-router docs/metrics.md, 2026-12-16; labels `fairness_id`, `priority`)
Per class: `request_total`, `request_outcome_total`, `request_input_tokens`, `request_output_tokens`, `request_cached_tokens` (sum, count, bucket), `request_ttft_seconds`, `request_streaming_tpot_seconds`, `request_streaming_itl_seconds`, `request_running`, `flow_control_request_queue_duration_seconds` (by outcome), `flow_control_queue_size`, `flow_control_queue_bytes`, `flow_control_capacity_utilization_requests` (by priority).
Pool level: `flow_control_pool_saturation`, `flow_control_detector_saturation`, `flow_control_detector_capacity`.
QoS contract: `qos_contract_decisions_total` (team, class, served_class, decision, reason, mode), `charged_tokens_total`, `inflight_requests`; with PR #4294 (open): `slo_status`, `slo_observed_seconds{scope=guaranteed|all}`, `slo_window_requests`.
Cardinality: `fairness_id` collapses to `other` past `--fairness-id-metric-label-limit`.

## What the tool needs, and the capture that supplies it
| Need | Series | Level |
|---|---|---|
| Per class rate | `request_total`, `request_input_tokens_count` by fairness_id, priority | C1 |
| Per class shape (mean input, output, hit) | `input/output/cached_tokens_sum / _count` | C1 |
| Per class size distribution (for demoted shape, option 3) | `input/output_tokens_bucket` | C3 |
| What the router really did | `qos_contract_decisions_total`, `charged_tokens_total` | C1 |
| Per class latency (validation V4) | TTFT, TPOT, ITL histograms; `slo_*` (#4294) | C3 |
| Router queue wait per class (B, C lower bound check) | `flow_control_request_queue_duration_seconds` by fairness_id, priority, outcome | C3 |
| Saturation gate | `flow_control_pool_saturation`, detector series | C2 |
| Class definitions, teams, limits, bands | router config (not metrics) | C4 |

## Levels
- **C1 window totals per class (low effort).** Add the series above to `OptionalSeries` with `By: fairness_id` (extend `By` to a pair, or a second entry per label for `priority`). Gives per-class rate, mean shape, hit and decisions for the window. Consumers read the existing `By` map. New Tier (for example `TierClass`) so a capture without a router stays unchanged.
- **C2 time-resolved per class.** Per cycle per class values in the capture's cycle inputs and the recording format (`learnreplay.CaptureWindow`), needed for per-step backtest and burst checks. Larger change: `capture`, `generate`, recording schema, replay. Do only if C1 proves insufficient.
- **C3 histograms per class.** Bucket series by fairness_id for sizes, latencies and queue durations; cost grows with classes x buckets.
- **C4 router config.** Classes, priorities, team limits, flow-control bands, saturation detector settings. Read from the EPP ConfigMap/config file or supplied as YAML to the tool. Metrics do not carry them.
- **C5 version and gating.** Router v1.0.0 vs main differ; absent series are recorded as absent. State the minimum router release for each level.

## Two ways to build it (open decision)
1. Extend the planner's capture (above). Benefit: one recording, one pipeline, reusable by the planner page. Cost: a change in the planner's repo and recording format; needs maintainers.
2. limit-planner queries Prometheus itself for per-class series and keeps its own small input file. Benefit: no change to the planner's recording; quick. Cost: second data path; per-step engine data still comes from the planner's recording.
Recommended start: option 2 for a prototype (C1 only), option 1 as the upstream proposal if the approach holds.

## First data (cheap, no GPU, no enforcement risk)
Enable qos-contract in `report-only` mode on a lab stack with three `fairness_id`s: it records per-team decisions without changing any request. That gives real per-class series to test C1 and the simulator (V1) before any enforce-mode run. Needs explicit approval for any cluster action.

## Risks
Label cardinality and the `other` collapse; per-EPP-replica counters (sum across replicas); series renamed across router releases; PR #4294 not merged yet (series may change).
