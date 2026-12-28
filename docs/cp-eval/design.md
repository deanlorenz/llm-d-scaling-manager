# Capacity-planner evaluation (cp-eval): plan and design

*Status: DRAFT v0.2, 2026-12-24. How runs are executed: [execution-design.md](execution-design.md). Living document: filled in as we go. This is the shared working doc for everyone on the effort; decisions are marked **[D-n]** and open questions **[Q-n]**.*

## 1. The question

**Can the capacity planner (CP) predict, for a real P/D fleet under production-shaped traffic, where the fleet saturates and which load still meets the QoS target, well enough to use in production, and better than BLIS?**

We answer it by measuring the truth on a staging testground, predicting the same points with CP and with BLIS, and comparing. This is a baseline: one traffic class, the whole fleet. Per-class limits (the `limit-planner` work) come only after this baseline holds.

Two levels of "capacity" ([§4](#4-definitions)):

| level | what we must get right | example readout |
|---|---|---|
| **L1: knee** | the request rate at which the fleet saturates | "knee at 2.1 req/s (bracket 1.9-2.4)" |
| **L2: working point** | the highest rate that still meets the QoS target | "1.6 req/s meets TTFT p95 <= 8 s, TPOT p95 <= 40 ms" |

*(Numbers in this document are illustrative, not measurements.)*

## 2. Setup and roles

| what | detail |
|---|---|
| Testground | staging, ~2 x 8 GPUs, DeepSeek, P/D disaggregated, set up to resemble production. Some parameters may differ from production: we record the actual ones ([Q-1](#9-open-questions)). |
| Tooling cluster | a shared development cluster, small scale, used only to test our tooling before it goes to the testground. Own namespace only. |
| Traffic source | production metrics of the DeepSeek service (arriving; until then the tooling is tested on earlier production metrics of another model). Confidential: never leave the confidential store, nothing derived is published. |
| CP | latest planner build (`client/capacity-planner-panel`, cd08487); fixing CP is in scope [D-5]. |
| BLIS | run in parallel on the same setup, tuned by its own owner for its best numbers. We share scenarios and a result format, not code [D-6]. |

Roles: **testground operator** runs the testground and owns its GPU budget; **CP side** (us) delivers tooling, a runbook and the CP predictions; **BLIS side** delivers BLIS predictions.

## 3. Method at a glance

```
production metrics ──► workload spec ──► trace synthesizer ──► load generator ──► P/D fleet
                         (§6)              (§5)               (inference-perf)      │
                                                                                    ▼
                    fidelity check ◄── fingerprint ◄── metrics capture (server + client)
                      (§6.3)                                  │
                                                              ▼
          working-metrics runs ──► train CP ──► frozen predictions ──┐
          held-out runs ─────────────────────────► measured truth ───┼──► compare (§8)
          BLIS (parallel) ───────────────────────► frozen predictions┘
```

Three rules hold throughout:
1. **Fidelity before measurement.** No campaign runs until the synthetic load reproduces the production fingerprint within tolerance.
2. **Held-out is held out.** CP trains only on working-metrics runs. Held-out scenarios are chosen and frozen before training; predictions are hashed before we see the truth.
3. **Never overwrite.** Every run gets a new id and records its config hash.

## 4. Definitions

Exact definitions, because L1 comparisons are only meaningful if all three sides use the same one.

- **Offered rate** λ: requests/s the generator schedules (open loop). **Achieved rate**: completions/s.
- **Step**: a fixed offered rate held for a fixed time (e.g. 600 s), first 60 s discarded as warm-up.
- **Knee (L1)** — candidate definitions, decision pending **[Q-3]**:

  | id | rule | pro | con |
  |---|---|---|---|
  | K-a | first step where TTFT p90 ≥ 3x its value at the lowest step | simple, used before | depends on the lowest step chosen |
  | K-b | first step where achieved rate < 0.95 x offered (throughput plateau) | model-free, matches "saturation" literally | late: queueing starts before throughput flattens |
  | K-c | first step where the request queue grows for the whole step (waiting count slope > 0) | direct saturation signal | needs server metrics; P/D has two queues (prefill, decode) |
  | K-d | SLO crossing: log-interpolated rate where p95 latency crosses a bound, with [last pass, first fail] bracket | gives a bracket, not a point | it is L2 with a loose bound, not a knee |

  **[D-14]** The knee is read from **several separate saturation signals**, early ones (warning) and critical ones (defining the bracket), reported side by side and per side (prefill, decode), always as a bracket [last unsaturated step, first saturated step]. K-c and K-b are critical signals; K-a is an early one. The full signal list and rules: [execution-design.md §7](execution-design.md#7-saturation-signals).
- **Working point (L2)**: the highest offered rate whose TTFT p95 ≤ 7-10 s and TPOT p95 ≤ 40 ms [D-9], by the K-d crossing rule; a step also fails if > 1% of requests error.
- **Fingerprint**: the small set of statistics a synthetic run must match ([§6.2](#62-fingerprint)).

## 5. Load generator

### 5.1 Decision [D-13, proposed]

Use **inference-perf** as the load generator, driven by **explicit Poisson rate stages** for the knee sweep, and later by **trace replay** of a synthetic trace for production-shaped traffic. We write two small tools: a **trace synthesizer** (workload spec → trace) and a **knee readout** (run output → K-a..K-d).

### 5.2 Alternatives considered

| option | verdict | why |
|---|---|---|
| inference-perf built-in `load.sweep` | **rejected as the knee method**; at most a one-shot upper-bound probe | It first finds a saturation *throughput* from an initial high-concurrency burst, then spreads stages up to it ([config.md, Load Sweeps](https://github.com/kubernetes-sigs/inference-perf/blob/main/docs/config.md#load-sweeps)). A throughput ceiling is not the latency knee, and the burst floods a shared fleet. |
| inference-perf, explicit Poisson `stages` | **chosen** for L1 | open loop, we pick the ladder, per-stage percentiles, `stop_condition` can end a stage early on errors ([config.md, Load Configuration](https://github.com/kubernetes-sigs/inference-perf/blob/main/docs/config.md#load-configuration)) |
| inference-perf trace replay | **chosen** for production shape | a trace carries arrivals, joint lengths and prefix sharing per request; synthetic generators draw input and output lengths independently |
| llm-d-benchmark | use only if the testground operator already uses it to stand up the fleet | it wraps inference-perf; its P/D profiles are fixed-length single stages |
| our earlier research loader | reference design only | open-loop Poisson staircase and a proven SLO-crossing rule, but one shared prefix, independent lengths, tied to its own cluster kit |
| write a new generator | rejected | no gap that a trace in front of inference-perf does not close |

### 5.3 Example: first knee sweep (illustrative)

```yaml
load:
  type: poisson
  stages:              # ladder around a guessed knee K: 0.4K ... 1.3K
    - {rate: 0.8, duration: 600}
    - {rate: 1.2, duration: 600}
    - {rate: 1.6, duration: 600}
    - {rate: 2.0, duration: 600}
    - {rate: 2.4, duration: 600}
    - {rate: 2.8, duration: 600}
  worker_max_concurrency: 256   # per worker; high so the client does not close the loop
```

Checks per stage: achieved send rate matches the offered rate (otherwise the client, not the fleet, is the bottleneck); error share; TTFT/TPOT percentiles; server-side queue lengths on prefill and decode pods.

### 5.4 Known caveats

- Several features we need (trace formats with prefix hashes, some stop conditions, fully unbounded concurrency) are documented on inference-perf `main`, not in the latest release. **[D-15]** We use the public upstream tip, pinned by image digest ([execution-design.md §2](execution-design.md#2-what-drives-the-load-options)).
- How runs are driven, repeated, recorded and kept safe: [execution-design.md](execution-design.md).
- Behind the llm-d P/D sidecar the client-side cached-token count may read 0 ([inference-perf#818](https://github.com/kubernetes-sigs/inference-perf/issues/818)): the prefix-cache hit rate is taken from the prefill pods' vLLM metrics.

### 5.5 Production replay vs a constant-rate sweep

A regular sweep sends constant-rate stages of one fixed prompt and output length, from a small set of shared system prompts, so its cache hit rate is very high. Production replay keeps what the sweep removes:

| | constant-rate sweep | production replay |
|---|---|---|
| arrivals | constant-rate stages | Poisson arrivals following production's minute-by-minute rate, plus hour-long runs |
| prompt and output length | one fixed value each | the production distributions, uncapped where the model allows (D-25) |
| prefix reuse | a few system prompts | production's reuse structure; the environment's cache size decides the hit rate it reaches (D-24) |

Long production prompts load prefill, the KV hand-off and decode KV memory far more per request, so the binding limit and the knee can differ from the sweep's. Measured comparisons: `results.md` (confidential).

## 6. Workload: from production metrics to a spec

### 6.1 What we extract

| dimension | statistic | why it matters to capacity |
|---|---|---|
| arrivals | rate per minute over a day; burstiness (inter-arrival CV, index of dispersion at 10 s / 60 s / 600 s) | bursts move the knee earlier than Poisson does |
| input length | distribution; cached vs uncached share | prefill cost scales with *uncached* tokens |
| output length | distribution; joint with input | decode KV occupancy depends on the pair |
| prefix sharing | cache hit rate; how many distinct prefixes | a synthetic prompt with no shared prefix overstates prefill load |
| behaviour | streaming share, aborts | aborted requests free capacity early |

If production gives only aggregates (histograms, rates), per-request distributions are reconstructed from them, and we state what is lost (for example input/output correlation).

### 6.2 Fingerprint

The fidelity check compares a short synthetic run with production on: rate level and burstiness index; input, uncached-input and output length quantiles (p50/p90/p99); prefix-cache hit rate. Tolerances are to be agreed **[Q-5]**; an example would be quantiles within 10%, hit rate within 5 points.

### 6.3 Scale and pattern

The spec is scaled by a **rate multiplier** (same shape, more traffic) and played as a **pattern**: steady staircase, ramp, burst, or a compressed production day. A multiplier rewrites the trace (inference-perf has no time-scale setting that we found).

## 7. Experiment ladder

| id | where | purpose | gate to next |
|---|---|---|---|
| E0 | tooling cluster | smoke test: generator → fleet → capture → readout, end to end | numbers come out and are sane |
| E1 | testground | L1 knee sweep, Poisson, fixed lengths from the spec's medians | knee bracket found, repeatable |
| E2 | testground | fidelity check: short production-shaped run vs fingerprint | within tolerance |
| E3 | testground | working-metrics runs (CP training set) | coverage of load range |
| E4 | testground | held-out scenarios: other scales and patterns | — |

## 8. Comparison and fairness

- Same scenario file goes to CP and BLIS; both return knee (bracket) and L2 rate per scenario, plus TTFT/TPOT p95 at fixed loads.
- Predictions are frozen and hashed before the truth is shared.
- A CP fix is allowed when we can explain the error; every prediction records the CP commit it came from, and a fix re-predicts *all* scenarios, not only the one it was found on.
- Scores: knee error (% and whether inside the measured bracket); L2 rate error; p95 latency error; direction (over- or under-provisioning: under-provisioning is worse).

## 9. Open questions

- **[Q-1]** Which testground parameters differ from production (engine args, replica counts, TP/EP)?
- **[Q-2]** Which metrics does the testground export, and at what resolution? Must match what the production export has.
- **[Q-3]** Agree the saturation signals of [D-14] with the BLIS side, so all three report the same knee.
- **[Q-5]** Fidelity tolerances.

## 10. Risks and critical points

- **The knee may not be one number in P/D.** Prefill and decode saturate at different rates and the bottleneck moves with the input/output mix. Reporting a knee per side, with the mix stated, avoids comparing different things.
- **Client saturation looks like fleet saturation.** If the generator cannot hold the schedule (long prompts, tokenization), latency rises for the wrong reason. Every step checks the achieved send rate.
- **Percentile noise.** TTFT p95 at low rates needs enough requests per step; step length is chosen from the expected count, not by habit.
- **Staging is not production.** Results transfer only as far as the parameters match ([Q-1]); CP is fed the testground's actual parameters, not production's.
- **Overfitting CP to the held-out set.** Mitigated by the freeze-and-hash rule and by re-predicting everything after each fix.
- **Synthetic prompts change cache behaviour.** Random text with the right lengths but no shared prefixes understates the hit rate; the fingerprint check catches this.

## 11. Decision log

| id | decision | date |
|---|---|---|
| D-1 | Baseline first: one class, whole fleet; limits and multi-class after | 2026-12-24 |
| D-5 | Latest CP build; fixing CP is in scope | 2026-12-24 |
| D-6 | BLIS run in parallel by its owner on the same setup | 2026-12-24 |
| D-9 | QoS start target: TTFT p95 7-10 s, TPOT p95 40 ms | 2026-12-24 |
| D-13 | Load generator: inference-perf (Poisson stages, then trace replay) + our trace synthesizer and knee readout (proposed) | 2026-12-24 |
| D-14 | Knee from several separate saturation signals (early + critical), per side, as a bracket | 2026-12-24 |
| D-15 | inference-perf: public upstream tip, pinned by image digest | 2026-12-24 |
| D-22 | P/D KV transfer over RDMA; running without RDMA is not an option | 2026-12-25 |
| D-23 | A load ladder is one `trace_replay` stage, with the steps and gaps written into the trace timestamps | 2026-12-25 |
| D-24 | The hit target is production's prefill not-computed fraction; the trace sets the prompt structure, the environment's cache decides the hit rate it reaches | 2026-12-25 |
| D-25 | Prompts are production-identical; lengths are capped only where the model cannot take them | 2026-12-25 |
| D-26 | Use the DeepSeek production metrics as soon as they are relevant | 2026-12-25 |
| — | Percentiles are read from server histograms and reported as bucket intervals | 2026-12-25 |
| — | Tooling-cluster runs use short ladders; full ladders only on the testground | 2026-12-25 |
| D-27 | Real tests use decode `kv_load_failure_policy: recompute` | 2026-12-28 |
| D-28 | cp-eval reports predictions beside measured values in full; it does not define what is "good enough" (replaces Q-6) | 2026-12-28 |
| D-29 | The runbook is environment-agnostic: deploying the tested environment is separate from the benchmark workload, and the runbook never modifies the environment | 2026-12-28 |
| D-31 | Tenant-aware production replay, first form: agent sessions written into the open-loop trace, one trace and client per tenant group with a static fairness header. Groups come from the per-tenant extraction; both fairness header names are sent; no sub-agents in v1; speculative-decode acceptance is reported, not pinned. A closed-loop form (inference-perf's agentic generators) may follow | 2026-12-28 |
