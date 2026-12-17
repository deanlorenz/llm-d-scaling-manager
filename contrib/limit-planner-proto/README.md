# limit-planner prototype

PROTOTYPE, for discussion. Estimates only: every figure is OUTSIDE THE CAPACITY PLANNER'S VALIDATED REGION and none is a guarantee.

For a fixed prefill/decode fleet shared by three traffic classes (A guaranteed, B standard, C best effort), it computes per-class
limits (req/s, input tokens/s, uncached tokens/s) and the TTFT/TPOT percentile that can be promised to A.

- `limit_planner.py`: the tool. Engine = the capacity planner (v0.14.1) `at-replicas -o json`: one call per ceiling; a TTFT-priced
  call costs 40-80 s, a decode-only call about 3 s. Set `CAPACITY_PLANNER_BIN` to the binary (or put it on PATH); results are cached in
  `$LIMIT_PLANNER_CACHE` (default: a folder under the system temp dir).
- `test_limit_planner.py`: unit tests with a fake engine (`python3 -I test_limit_planner.py`, about 30 s).
- `check_runs.py runs/*.json`: invariants over the result JSONs written with `--json` (limits vs ceiling and caps, conservation, A's promise in every scenario).
- `screen.py REC...`: which roles (prefill, decode) the planner prices for each recording.

Quick start (decode-only, no placeholders):
`python3 -I limit_planner.py --recording REC --demand-from-recording --split A:0.2,B:0.3,C:0.5 --size A:0.5,B:1,C:2`

When the recording learned no prefill speed, TTFT is NOT priced and the ceiling uses TPOT only (flagged). `--assume-vp`,
`--assume-a`, `--flow-control` pass PLACEHOLDERS to the planner (flagged by it); use them to exercise the TTFT path only.

Algorithm: see the design documents (one-pager and code spec, published separately). Per iteration: simulate the router's token buckets A -> B -> C on Poisson arrivals and lognormal
sizes (demoted requests cascade down, C's excess is dropped), blend the admitted flows into one shape, ask the planner for the
largest total rate of that shape that keeps A's TTFT/TPOT p95 inside the promise (and under 0.85 x the fleet knee), set
A = min(demand, cap_A x ceiling), B = cap_AB x ceiling - A, C = the rest, repeat to a fixed point. A guard then checks A's promise at the demand, at
1.25x and at 4x offered per class, and scales all limits down by 5% steps until every scenario meets it.

Assumptions to confirm: bucket window 10 s; caps 0.5 / 0.8; B and C fill the capacity; demoted requests metered in the lower class
(`--demoted-skip-lower-bucket` runs the other reading); B/C queue wait not priced. Not yet independently reviewed; the code spec lists known gaps.
