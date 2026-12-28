# cp-eval: how experiments are run (execution design)

*Status: DRAFT v0.2, 2026-12-24 (§1 reviewed). Companion to [design.md](design.md) (the what and why); this document is the how. Decisions **[X-n]**, open questions **[XQ-n]**.*

## 1. Requirements

| # | requirement | why |
|---|---|---|
| R1 | **Reproducible**: one versioned, hashed experiment spec fully determines what is sent | repeats and the BLIS side must run the same thing |
| R2 | **Repeated**: every experiment runs N ≥ 3 iterations, and agreement between them is checked before a result is used | a single run cannot tell fleet behaviour from noise ([§6](#6-iterations-and-repeatability)) |
| R3 | **Portable, one runbook**: the same artefact and the same runbook on the tooling cluster and on the testground. The runbook assumes only an endpoint and a Prometheus, and is precise enough for each owner's own Claude to automate it | the testground stack is built by hand by its operator; automation is per owner |
| R4 | **Survives disconnection**: a run does not depend on a laptop staying online | VPN and tokens expire mid-run |
| R5 | **Safe on a shared cluster**: GPUs held only while needed, freed on any failure, own namespace only | both clusters are shared |
| R6 | **Complete record, server side is the truth**: every number traces back to its spec, image digests, fleet parameters and raw data. All numbers come from server-side Prometheus capture, which must be enough both to train and predict and to check the results. inference-perf's own results are not used for any number; its per-request lifecycle reports stay off (too large); its small summary is kept only to check that the client held its schedule | the load generator's view is not ground truth |
| R7 | **Own Prometheus where needed**: on the tooling cluster we run a namespace-scoped Prometheus scraping our pods; on the testground its operator sets one up. Same metric set on both | no cluster-scope change needed |
| R9 | **The client must carry production-scale load**: before it is trusted at a given rate, the load generator is measured at that rate (plus margin) against a CPU-only simulated server: schedule held, memory flat, no OOM. If one pod cannot, the rate is split over several pods (independent Poisson streams add up to a Poisson stream; a trace is split by request) | inference-perf can run out of memory at high load; a small test fleet does not prove the big one |
| R8 | **Pre-requisite tests first, wherever it runs**: before any load, a check records the system under test (versions, images, engine args, pods, GPUs), verifies the endpoint, verifies Prometheus scrapes every expected metric, and verifies our permissions; it refuses to start on any failure | a run on a misconfigured system wastes GPU hours and gives wrong truth |

## 2. What drives the load: options

| option | R3 portable | R4 survives disconnect | client capacity | verdict |
|---|---|---|---|---|
| A. laptop client (inference-perf on the workstation) | yes | **no** | limited, and the WAN round trip is added to every TTFT | rejected for measurement; fine for a 1-minute dry run |
| B. llm-d-benchmark (`run --endpoint-url ... -l inference-perf`) | yes | yes (runs in cluster) | good | not chosen: it pins its own inference-perf version, adds a large framework, and its profiles are single-stage; worth it only if the testground operator already uses it for fleet standup **[XQ-1]** |
| C. **in-cluster Job, upstream inference-perf image pinned by digest, config in a ConfigMap** | yes: plain Kubernetes objects | yes | good: CPU pod sized for the rate, next to the fleet | **chosen [X-1]** |
| D. the earlier research kit (in-cluster loader + queue) | no: tied to its cluster, names and conventions | yes | good | rejected as a runner; its safety ideas are reused ([§5](#5-safety-who-provides-what)) |

Option C is the same path inference-perf documents for Kubernetes ([deploy/README.md](https://github.com/kubernetes-sigs/inference-perf/blob/main/deploy/README.md): ConfigMap + Job). Upstream publishes an image for every `main` commit, tagged with the short SHA (`publish-on-change.yml`).

**[X-2] Version:** the public upstream tip, pinned by digest. Today: commit `867ee5d` (2026-12-23), image `quay.io/inference-perf/inference-perf:867ee5d` = `sha256:019488bb…8f1d`. Moving the pin is an explicit decision, recorded with the reason; all iterations of one experiment use one pin.

## 3. Components

```
experiment spec (YAML, git) ──render──► inference-perf config(s) + Job manifest   (deterministic, hashed)
                                              │
                         launch (workstation) │ kubectl apply; disconnect is safe from here
                                              ▼
       ┌────────────── own namespace ─────────────────────────────────────────────┐
       │ preflight Job ──► loadgen Job (inference-perf) ──► capture Job (Prometheus) │
       │        └──────────── results volume: per-request, per-stage, metrics, meta ─┘
       └──────────────────────────────────────────────────────────────────────────┘
                                              │
                         collect (workstation)│ copy out, sha256, never overwrite
                                              ▼
                      local store + confidential share ──► readout (knee signals, L2 crossing)
```

| component | does | built from |
|---|---|---|
| **experiment spec** | one file per experiment: fleet reference, workload (fixed lengths or a trace), ladder, iterations, seeds, SLO, capture list, safety limits | new |
| **renderer** | spec → one inference-perf config per iteration + manifests; records the spec hash in every output | new, small |
| **preflight Job** | endpoint answers; model name matches; fleet pods Ready and their count matches the spec; no other run of ours is active; refuses otherwise | new; checks modelled on the earlier kit's preflight |
| **loadgen Job** | inference-perf at the pinned digest; Poisson stages; `stop_condition` on errors; `activeDeadlineSeconds` | upstream image |
| **capture** | the source of every number (R6): server metrics for the run window from Prometheus: prefill and decode pods (latency histograms, queues, KV usage, preemptions, token and request counters), router | our own query script against the cluster's or our namespace Prometheus, not inference-perf's collection **[XQ-2]** |
| **collector** | copies results out, checksums, writes under a new run id | new, small |
| **readout** | per step: latency percentiles, saturation signals ([§7](#7-saturation-signals)), knee bracket, L2 crossing; per experiment: agreement across iterations | new; ports the earlier SLO-crossing rule |
| **namespace Prometheus** (tooling cluster only, R7) | scrapes our prefill/decode pods, router and load pod; namespace-scoped | new deployment |
| **guard** (tooling cluster only, R5) | in-cluster lease + CronJob that scales our GPU fleet to 0 when a run dies; GPU quota | built, under test |
| **simulated server** | CPU-only stand-in for vLLM that streams tokens at realistic speed; for the client-capacity test (R9) and dry runs | candidate: llm-d's inference simulator (to verify) |

**[X-8] Capture format:** the capture writes the **same format and metric set as the production metrics export**, plus our extras (step markers, load-pod metrics) alongside, never instead. One pipeline then reads production and test data alike (extraction → workload spec → CP training → prediction), so CP is trained and checked on exactly what it will see in production.

## 4. Run lifecycle (one iteration)

1. **Render** the spec for iteration *i* (seed = base seed + *i*). Output names carry the spec hash.
2. **Gate**: fleet ready (testground: the operator says so; tooling cluster: our wait gate, §5). The pre-requisite check (R8) passes and writes `prereq.json`; any failure stops the run before load is sent.
3. **Warm-up stage**: low rate, 120 s, discarded. Brings caches and compilation to steady state.
4. **Ladder**: Poisson stages, e.g. 8 steps × 600 s or longer, **each followed by a drain gap** (a zero-rate stage, which inference-perf allows as a pause, e.g. 120 s). A stage ends early on its stop condition (errors); the ladder stops after the second consecutive step with a critical signal (no point pushing past saturation on a shared fleet).
5. **Cool-down**: no load, 120 s, so the server metrics show the queues draining.

**[X-9] Working order and drain gaps.** Every number assumes the system was in working order during the step. inference-perf tries to hold its schedule and keeps sending when the server falls behind, so an overloaded step leaves a backlog that pollutes the next one. The drain gap between steps lets queues empty before the next rate starts; the next step starts only from an empty queue, which the readout checks (waiting requests back to 0 in the gap). A step whose queue did not drain is marked, and the steps after it are read with that caveat. Long steps and long gaps make each experiment longer; we accept that.

**[X-10] Step boundaries.** Boundaries are taken from the spec's fixed stage times, confirmed by the server-side arrival counters (each drain gap is a visible drop to zero arrivals) and by inference-perf's stage log. inference-perf alone is not trusted; a mismatch beyond a few seconds invalidates the step.
6. **Capture** server metrics for [start − 60 s, end + 60 s].
7. **Collect** and checksum; mark the iteration done. Delete our Jobs by label; confirm nothing of ours is left running.

Example spec (illustrative):

```yaml
experiment: E1-knee-fixed
spec_version: 1
fleet: {ref: testground-pd-v1, expect: {prefill_pods: 1, decode_pods: 1}}
workload: {type: fixed, input_tokens: 2000, output_tokens: 300}
loadgen: {image: quay.io/inference-perf/inference-perf@sha256:019488bb..., type: poisson}
ladder: {warmup: {rate: 0.2, duration: 120}, steps: [0.4, 0.8, 1.2, 1.6, 2.0, 2.4, 2.8, 3.2], step_duration: 600}
iterations: 3
base_seed: 1000
slo: {ttft_p95_s: 8, tpot_p95_ms: 40}
limits: {max_run_minutes: 100, max_error_share: 0.01}
```

## 5. Safety: who provides what

Safety depends on who owns the fleet.

| concern | testground (operator's fleet) | tooling cluster (our fleet) |
|---|---|---|
| GPU budget, fleet up/down | **operator** | **us**: fleet at 0 replicas by default, scaled up only by our run |
| free-GPU check before start | operator | **us**: wait gate, scale up only if the whole P+D set fits; never hold a partial set |
| GPUs freed if the workstation disappears | operator | **us**: in-cluster lease with a deadline Job that scales to 0 when the lease lapses, plus a hard run cap |
| forgotten manual scale-up | operator | **us**: idle reaper (no live run and GPU pods present → scale to 0) |
| hard ceiling | operator | **us**: namespace ResourceQuota on GPUs |
| load generator itself (CPU only) | **us, both clusters**: `activeDeadlineSeconds`, stop conditions, refuses to start twice, all objects labelled with the run id, teardown by that label only | same |
| namespace scope | **us**: our objects only, in the namespace we are given | **us**: own namespace only; no cluster-scope operation without explicit approval |

The tooling-cluster column is the operating model already drafted for the shared cluster, not yet built or tested; the earlier research kit adds a free-GPU watcher, a preflight, label-based reaping and "never overwrite" records. **[X-3] proposal:** build the minimum first (fleet at 0 by default, wait gate, deadline Job, quota, label teardown), prove it without GPUs on a simulator fleet, then once with a 1P+1D lapse test, before any real run.

## 6. Iterations and repeatability

- **N = 3 iterations** per experiment to start; more if they disagree.
- **What changes between iterations:** only the seed. Same spec, same pin, same fleet.
- **Between iterations:** the fleet is reset to a known state **[XQ-3]**: option a, restart the engine pods (clean caches, costs warm-up time); option b, a fixed flush stage (high-entropy prompts) to evict the prefix cache. Proposal: (a) for the first experiments, because it removes a variable.
- **Agreement check, before any number is used:**
  - knee brackets of all iterations overlap;
  - per-step TTFT p95 and TPOT p95 spread (max/min) below a bound, e.g. 1.25, at steps below the knee;
  - the client held the schedule in every step (achieved send rate ≥ 0.98 × offered, schedule delay small).
- **When they disagree**, the experiment is not rerun blindly: check placement (which nodes and GPUs served each iteration; recorded per run, kept private), engine restarts, and other tenants' load. We have seen a repeat with identical images and settings miss its original clearly, most likely because it ran on different nodes: the record must make such a cause findable.
- **Ladder direction:** ascending by default; one iteration per experiment may run descending to expose hysteresis (queues that do not drain).

## 7. Saturation signals

**[X-4]** The knee is read from several **separate** signals, reported side by side, never merged into one score. Early signals warn; critical signals define the knee bracket. Metric names are confirmed against the deployed vLLM and router versions before the first run **[XQ-4]**.

| class | signal | source | rule (per step, after its warm-up) |
|---|---|---|---|
| early | TTFT p90 rise | server latency histogram | ≥ 2x its value at the lowest step |
| early | prefill queue present | prefill pods | waiting requests > 0 for more than half the step |
| early | KV cache pressure | decode pods | KV usage > 90% for more than half the step |
| early | router queueing | router / flow control | queued requests > 0 for more than half the step |
| critical | throughput plateau | server request counters vs the spec's offered rate | achieved completion rate < 0.95 × offered |
| critical | unbounded queue | prefill or decode pods | waiting requests grow over the whole step (positive slope, significant) |
| critical | preemptions | decode pods | preemption counter increases during the step |
| critical | errors / timeouts | router and engine counters | > 1% of requests |
| invalid | client fell behind | inference-perf summary (the only use of its output) + server arrival counters | schedule delay grows or send rate < 0.98 × offered: the run is invalid, not saturated |

Readout per experiment: for each critical signal, the bracket [last step without it, first step with it]; the knee bracket is the earliest of these, and the report names which signal set it and on which side (prefill or decode). Early signals are reported as their first step.

## 8. Run record

`<experiment>-i<iteration>-<UTC timestamp>/`, never overwritten:

| file | content |
|---|---|
| `spec.yaml`, `spec.sha256` | the experiment spec as run |
| `rendered/` | inference-perf config and manifests as applied |
| `meta.json` | image digests (loadgen, engine, router), fleet parameters as observed (pods, replicas, engine args), cluster-side timestamps, our git commit |
| `prereq.json` | the pre-requisite check (R8): system under test, endpoint, Prometheus targets and metrics present, permissions; pass/fail per item |
| `loadgen/` | inference-perf summary only (schedule adherence); per-request lifecycle reports off |
| `metrics/` | server metrics for the window |
| `events.log` | every lifecycle step with timestamps |
| `SHA256SUMS` | over all of the above |

Records hold data from a confidential environment: they go to the confidential share and local storage only, never to a public repository. Code, specs and this document may be published after a leak check.

## 9. Open questions

- **[XQ-1]** How does the testground operator stand up and manage the fleet today (llm-d-benchmark, helm, by hand)? Our Job only needs an endpoint and read access to metrics.
- **[XQ-2]** Prometheus access in each cluster (URL, auth, retention) and whether inference-perf's Prometheus collection covers the metrics in §7.
- **[XQ-3]** Fleet reset between iterations: restart (proposal) or flush.
- **[XQ-4]** Exact metric names for the deployed vLLM and router versions.
- **[XQ-5]** Tooling-cluster fleet for E0: the same DeepSeek P/D setup at smaller scale, or any small P/D model (enough to test the tooling)?

## 10. Decision log

| id | decision | date |
|---|---|---|
| X-1 | Load runs as an in-cluster Job (upstream inference-perf image, config in a ConfigMap), not from a laptop | 2026-12-24 (proposed) |
| X-2 | inference-perf = public upstream tip, pinned by image digest | 2026-12-24 |
| X-3 | Minimum safety set on the tooling cluster, proven without GPUs first | 2026-12-24 (proposed) |
| X-4 | Several separate saturation signals: early + critical | 2026-12-24 |
| X-5 | One runbook for both sides, automated by each owner's Claude (R3) | 2026-12-24 |
| X-6 | Server-side Prometheus is the only source of numbers; inference-perf per-request reports off (R6, R7) | 2026-12-24 |
| X-7 | Pre-requisite check before every run, everywhere (R8) | 2026-12-24 |
