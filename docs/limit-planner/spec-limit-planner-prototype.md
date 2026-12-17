# limit-planner prototype: code spec (written 2026-12-17 from the code as built 2026-12-16; DRAFT for review)

Code-level spec for `limit_planner.py` (the prototype; the algorithm intent is in the one-pager). The code was written before this spec; where
they differ, the difference is listed in section 7. Section numbers are stable: task files cite them.

## 1. Purpose and scope

For a FIXED prefill/decode fleet read from a capacity-planner recording, compute per-class traffic limits for classes A (guaranteed), B (standard), C (best effort) and the TTFT and TPOT
percentile that hold for A. Limits are in req/s, input tokens/s and uncached tokens/s, as totals and per router (EPP) replica.
Out of scope: serving, any cluster action, the router's daily, size and concurrency limits, B/C queue wait, per-class capture, anything validated. Every output is an ESTIMATE, outside the planner's validated region.

## 2. Inputs

- `--recording REC` (.jsonl/.jsonl.gz): the fleet, the measured load and the measured shape come from it; the engine prices from it.
- Class demand, one of: `--config FILE` with `classes{A,B,C}` each `{rate r/s, il mean prompt tokens, il_cv, ol mean output tokens, ol_cv, hit}`; or `--demand-from-recording`
  (`--split` rate fractions, `--size` relative mean sizes normalised so the rate-weighted mean equals the recording's measured IL and OL, `--scale` or `--total-rate`, `--il-cv`). The split is SYNTHETIC.
- Settings (config JSON keys, CLI overrides; defaults in `DEFAULTS`): `target` (A's promise: ttft_ms 2000 @p95, tpot_ms 50 @p95), `caps` (A 0.5, AB 0.8, fractions of the ceiling), `knee_headroom` 0.85,
  `limit_fill` true, `epp_replicas` 1, `bucket` (rate_window_s 10, sim_seconds 1800, max_events 150000, seed 1, worst_factor 1.25, flood_factor 4, demoted_metered_in_lower true),
  `assume` (vp, a, prompt_cv, flow_control, extra_args: passed to the planner as flagged placeholders), `iterations` 10, `tolerance` 0.03, `guard_steps` 8, `binary`, `cache_dir`.
- Engine: `capacity-planner at-replicas -o json` (v0.14.1) with `--shape IL/OL/hit`, `--load` (a percent of the fleet knee or `Nr/s`), `--ttft-percentile`, `--tpot-percentile`.
  It reads the table row for the asked rate: TTFT percentile, TPOT percentile, refusal reasons, flags; and `fleetKnee`, `prefillKnee`, `decodeKnee`.

## 3. Engine contract (`Engine.price`)

3.1 One call per (shape, loads, assumptions) tuple, cached on disk by the SHA-1 of the full argument list; cache writes are atomic (temp file + replace).
3.2 Shape arguments are rounded so near-identical mixes share a call: IL to 64 tokens (min 64), OL to 4 (min 4), hit to 0.02 (max 0.98), prompt cv to 0.1 clamped to [0.1, 3].
3.3 Returns per load the rate, TTFT and TPOT values or the refusal reason, and the row's flags. A TTFT-priced call costs 40-80 s whatever the number of loads; a decode-only call about 3 s.
3.4 Exit codes 0-3 are verdicts, not errors; no JSON on stdout is an error (raise with the stderr tail).

## 4. Algorithm

4.1 Token bucket (`bucket`, `cascade`). Per class and per request, three dimensions: request count (cost 1), input tokens (cost il), uncached tokens (cost il x (1 - hit)). Each dimension: level starts at capacity = limit x rate_window_s,
  refills at the limit, capped at capacity. A request is admitted iff every dimension's level >= its cost, then all three are charged; otherwise it is demoted and charged nothing.
  A's offered stream feeds A's bucket; A's demoted requests join B's own stream (sorted by arrival time) and are tested against B's bucket (metered in lower class = true); B's demoted likewise join C's; C's demoted are dropped.
  With `demoted_metered_in_lower` false the demoted requests skip the lower bucket and are admitted there unmetered.
  Token limits of a class are derived from its limit in req/s: input tokens/s = L x mean IL of the class's OFFERED stream (own + cascaded); uncached = input x (1 - token-weighted hit of that stream).
4.2 Streams (`gen_own`). Poisson arrivals; per request IL and OL lognormal with the class mean and cv (OL cv default 0.5), hit = the class constant. Common random numbers: request i has the same sizes at any rate, seeded per class by `seed`.
  Horizon = min(sim_seconds, max_events / total rate).
4.3 Mix (`mix_of`). Blend admitted flows: rate-weighted mean IL and OL, token-weighted hit, prompt cv = std/mean of IL over the admitted requests (or `assume.prompt_cv` when set).
4.4 Ceiling (`ceiling`). One engine call at 1%..99% of the fleet knee for the blended shape; the ceiling is the last load before the first load that fails A's promise (TTFT <= target and TPOT <= target; TTFT is ignored, and flagged, when the engine priced no TTFT in any row;
  a row flagged `AboveFlowControlOnset` fails), capped at `knee_headroom` x knee. Ceiling 0 when even 1% of the knee fails.
4.5 Fixed point (`plan`). Start with every limit = its demand. Each iteration: simulate with every class offering max(demand, worst_factor x its limit); blend the admitted flows; ceiling R; proposals
  A = min(demand_A, caps.A x R); with fill: B = caps.AB x R - A, C = R - A - B; without fill: B = min(demand_B + excess_A, caps.AB x R - A), C = min(demand_C + excess_B, R - A - B), floored at 0.
  Next limits = 0.5 x current + 0.5 x proposal. Stop when the largest relative change < tolerance or after `iterations`. If it did not settle, limits = elementwise minimum of the last 4 proposals and a note says so. R = 0: all limits 0, no scenarios.
4.6 Guard. Evaluate A's promise (engine call at the scenario's total admitted rate and blended shape) in three scenarios: `demand` (class offers = demand), `worst` (max(demand, 1.25 x limit)), `flood` (max(demand, 4 x limit)).
  While any scenario misses and fewer than `guard_steps` reductions were made, multiply every limit by 0.95 and re-evaluate. Skipped when demoted requests are not metered in the lower class.

## 5. Outputs

Text report (and `--json`): fleet and window; A's promise; ceiling with fleet, prefill and decode knees and why; caps and settings; convergence and guard notes; table per class of limit in req/s, input tokens/s, uncached tokens/s,
demand, admitted at the demand, demoted, admitted at the limit (totals), then per EPP replica when `epp_replicas` > 1; A's TTFT and TPOT per scenario with MET or NOT MET; warnings (TTFT not priced; demoted unmetered; bucket capacity below a class's p95 prompt);
B and C: service-side figures of the same mix, queue wait not priced; engine flags. Banner on every report: ESTIMATES, OUTSIDE THE PLANNER'S VALIDATED REGION, NOT A GUARANTEE.

## 6. Invariants (checked by `check_runs.py` and the unit tests)

6.1 Limits >= 0; A <= min(demand_A, caps.A x R); A + B <= caps.AB x R; with fill the limits sum to R; the ceiling <= knee_headroom x knee.
6.2 Per scenario: admitted + demoted = offered, per class; total admitted = sum over classes; total admitted <= 1.05 x R; per-class admitted <= 1.1 x its limit (flood).
6.3 After the guard, A's promise is met in every scenario, or the report says NOT MET.
6.4 The guard never raises a limit; input-token limit >= uncached-token limit.
6.5 A direct engine call with the report's blended shape and total rate reproduces the reported TTFT and TPOT.
6.6 Reproducible: same inputs and seed give the same limits.

## 7. Assumptions, deviations and known gaps (each to be confirmed, not settled)

- U1 The bucket window of 10 s, the caps 0.5 and 0.8, the 0.85 knee cap, "B and C fill the capacity", "A = min(demand, cap)": placeholders (plan section 3 item 11).
- U2 Demoted requests are metered in the lower class (plan 2.3 step 3); plan 2.1 reads the router as not metering them (item 12).
- U3 Rate/knee additivity across classes is not used directly: the ceiling is priced on the blended shape; the blend is unvalidated (known issue).
- U4 The row flag name `AboveFlowControlOnset` is taken from the planner's help text; it was never seen in any output. The "A is read below the flow-control onset" rule (plan 2.3 step 6, item 10) is therefore NOT verified to be enforced.
- U5 Per-request hit is the class constant; Poisson arrivals only; lognormal sizes; OL independent of IL.
- U6 `size_limit` in `bucket` exists but is never set (the router's size limit is not modelled).
- U7 Suspected defect to verify: when the guard exhausts `guard_steps` the last multiplication is applied once more than the last evaluation, so the reported limits can be 5% below the limits whose scenarios are printed.
- U8 The reported `ceiling` is the one of the last iteration, which is not the ceiling of the final (minimum-of-proposals or guard-scaled) limits.
- U9 The mix for the ceiling is the "worst" mix at the current limits; the guard exists because other mixes can fail near a step in the engine's figures (TPOT buckets).

## 8. Done criteria for the prototype

8.1 `python3 -I test_limit_planner.py` passes (32 tests). 8.2 `python3 -I check_runs.py runs/*.json` passes on every committed run. 8.3 Runs exist for at least two different recordings.
8.4 Every U item above is either confirmed, fixed or carried as an open item. 8.5 An independent review reported on Phase 1 (code alone) and Phase 2 (this spec), and the maintainer accepted or ordered fixes.
