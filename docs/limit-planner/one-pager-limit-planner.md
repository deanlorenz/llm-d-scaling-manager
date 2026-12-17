# limit-planner: the approach on one page (draft for discussion, updated 2026-12-17: a prototype now exists)

**Question.** For a fixed prefill/decode fleet shared by three classes, what limits do we commit to each class, and what can we promise class A?

**Classes (as we understand the router).** A guaranteed: never waits in the router queue while under its limit; excess becomes B. B standard: no guarantee, same TPOT as A, may wait; excess becomes C. C best effort: same as B; excess is dropped (400/429). One shared stack, no dedicated GPUs, so engine-side TTFT and TPOT depend on the TOTAL admitted load.

**Inputs**
| Input | Source |
|---|---|
| Fleet: prefill and decode replicas, GPUs per replica | a capacity-planner recording (later live Prometheus) |
| Learned engine behavior: prefill speed, decode latency line | same recording (the planner fits it) |
| Per class: offered rate, request shape (mean and spread of input and output tokens, cache hit) | typed in; later from router metrics per `fairness_id` |
| A's promise: TTFT and TPOT percentile + threshold | operator |
| Caps: A <= x%, A+B <= y% of the ceiling; number of router (EPP) replicas | operator (placeholders: 50%, 80%) |

**Method** (prototype `limit_planner.py`; the planner v0.14.1 `at-replicas` is the engine)
1. Simulate the router's token bucket per class on Poisson arrivals and lognormal sizes. Three dimensions: request count, input tokens, uncached tokens; capacity = limit x window, starts full; a request that does not fit is demoted one class down and charges nothing; C's excess is dropped. Simulating, not averaging, because a partly drained bucket admits small requests first: the demoted flow is heavier than the offered mean.
2. Blend the admitted flows of A, B, C into one shape (mean input and output, token-weighted hit, spread of the input).
3. Ceiling: ask the planner for the largest total rate of that blended shape at which A's TTFT and TPOT p95 meet the promise, capped at 0.85 x the fleet knee. A shares the stack, so only the total matters.
4. Limits: A = min(demand, cap_A x ceiling); B = cap_AB x ceiling - A; C = the rest (B and C fill what is left; or, optionally, are capped at their demand).
5. The mix depends on the limits and the ceiling on the mix: repeat to a fixed point. The engine's figures are step-like, so if it oscillates we take the lowest of the last proposals.
6. Guard: check A's promise at the measured demand, at every class 1.25x over its limit, and at a 4x flood. If any misses, scale all limits down by 5% steps until all pass.

**Outputs**
| Output | Unit |
|---|---|
| Per class limit, total and per EPP replica | req/s, `maxInputTokensPerSec`, `maxUncachedTokensPerSec` |
| Ceiling, fleet knee and the binding role | req/s |
| Admitted, demoted and dropped rate per class at the demand | req/s |
| A: TTFT and TPOT p95 in the three scenarios, MET or NOT MET | ms |
| B, C: same service-side figures; router wait NOT priced (lower bound 0) | no promise |
| Warnings and labels | OUTSIDE the planner's validated region; TTFT not priced; bucket capacity below a class's p95 prompt |

**Status.** Prototype runs on three recordings (4P+2D, 4P+1D, 2P+1D), 32 unit tests and invariant checks pass. None of those recordings learned the prefill speed, so every TTFT figure used placeholder values and is a test of the tool only. Not yet reviewed independently; a code review is planned.

**Limitations**
- The planner prices one stream and no priority; the mix and the priority logic are our layer. Unvalidated.
- The planner's accuracy is documented for one run (H200, 2P+2D). Our fleets read OUTSIDE VALIDATED REGION. TPOT percentiles are never validated.
- The rule "A is judged below the flow-control onset" is not verified to be enforced: the planner flag that marks it was never seen in any output.
- B and C queue wait is not priced. Per-class shape is typed in (the planner does not capture per-class series).
- Placeholders we need confirmed: bucket window (10 s), caps, the 0.85 knee cap, "B and C fill the capacity".
- Nothing here is a guarantee.

**Questions for the plug-in author**
1. Is a demoted request metered in the lower class? Our design cascades it (tested against B's bucket); if the router does not meter it, a flood of A bypasses B's and C's limits and no limits bound the total load. And is "demoted when the bucket cannot cover THIS request's estimate" intended, including the skew toward large requests?
2. What exactly makes A "never wait"? Highest band plus bypass of the saturation gate, or only first dispatch? How is the saturation threshold meant to be set against a capacity ceiling like ours?
3. Bucket parameters: what are the real rate window and bucket capacity? A request larger than limit x window can never be admitted. Is there a per-request size limit, and how is it checked?
4. The uncached estimate uses a running hit ratio that lags: how large can the error get? Is each EPP replica's bucket independent (we assume an even split of the limit)?
5. Which per-class series are safe to scrape at scale (`fairness_id` label limit)?
