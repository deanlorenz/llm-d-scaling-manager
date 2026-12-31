# cp-eval runbook: a decode load test on an existing environment

This runbook loads the **decode** side of an existing P/D (or aggregated) endpoint far enough to measure it:
- the inter-token latency (ITL) against the running sequences per engine, up to the engine's batch cap and past it;
- the ITL against the KV-cache fill, across the band the capacity planner learns its decode line in (fill 0.15 to 0.80);
- the peak output-token throughput.

The production replay ([runbook.md](runbook.md)) and the agentic test ([runbook-agentic.md](runbook-agentic.md)) follow production's shape. Neither has to push decode to its limits, and on a fleet with a large KV pool they often leave the fill below the planner's band. This test is the complement. Its workload is not production-shaped. It is built to cover the decode operating range, with running sequences and KV fill varied **independently**, so that a fit can tell the two apart.

Like the other runbooks, it is environment-agnostic:
- it deploys nothing but one CPU-only client Job and one ConfigMap per run, in a namespace you choose;
- it changes nothing in the serving stack;
- the environment's owner decides its configuration, and the levels below are read from that configuration, not imposed on it.

Tool: `tools/cp-eval/bench/run-decode-load.sh` runs inference-perf (commit 867ee5d, pinned by image digest) with these settings:
- `load.type: concurrent`: a fixed number of requests in flight per stage;
- `data.type: synthetic`: fixed-length prompts cut from a text corpus at random offsets, so they share no prefix;
- `ignore_eos`, with output lengths uniform in OSL ± 25 %.

## 0. What the environment provides

Everything in [runbook.md](runbook.md) §0, plus the **completions** API (`/v1/completions`) with streaming through the router.

## 1. Read the deployment's numbers

Read these from the decode engines' flags and their metrics. Do not change them for this test.

| symbol | what | where |
|---|---|---|
| E | decode engines (ranks): decode pods × data-parallel size per pod | the deployment, or the number of `engine` label values of `vllm:num_requests_running{llm_d_ai_role="decode"}` |
| S | `--max-num-seqs` | decode flags |
| T | `--max-num-batched-tokens` | decode flags |
| d | `num_speculative_tokens` (0 without speculative decoding) | decode `--speculative-config` |
| C | KV capacity per engine, in tokens: the label `kv_cache_size_tokens`, where the engine reports it, else `num_gpu_blocks × block_size` | labels of `vllm:cache_config_info` (decode) |
| M | `--max-model-len`; also C / `kv_cache_max_concurrency` from the same labels | decode and prefill flags |
| V | prefill throughput, prompt tokens/s, if known | a previous run (`vllm:prompt_tokens_total` rate on prefill), or the planner's V_P |

From these:
- **batch cap per engine:** n_cap = min(S, ⌊T / (1 + d)⌋). Each running sequence spends 1 + d tokens of the step budget per step.
- **KV fill** at n running sequences per engine, each holding L tokens: k ≈ n × L / C. Shared prefixes lower it. This test's prompts share none.
- **request lifetime** ≈ OSL / (tokens per step) × step time. Tokens per step is 1 + accepted drafts, about 1 without speculative decoding. The step time is what this test measures; to plan, assume 20 ms at light load and 100–150 ms near the cap.

## 2. Dry run (no GPUs, about 10 min)

Run both tests' commands below once with `LOCAL=podman`, or against the [llm-d inference simulator](https://github.com/llm-d/llm-d-inference-sim), with small levels (`LEVELS=2,4`) and a small OSL (`OSL=64`). Use the real tokenizer. This catches tokenizer, endpoint and configuration errors before they cost GPU time. Check `log.txt` for failed requests and `stages.txt` for one line per stage.

## 3. Test A: the batch-cap ladder

Short prompts and long outputs, with concurrency doubling up to the batch cap and one level past it. Prefill load is light, so the decode side is what saturates.

```sh
NS=<ns> BASE_URL=<router URL> MODEL=<served model name> OUT=<dir>/runs \
  [KUBECTL=oc] [TOKENIZER=<id or path>] [HF_SECRET=<secret>] \
  LEVELS=<E×1,E×2,E×4,E×8,E×16,E×32,E×n_cap,E×1.25·n_cap> ISL=1024 OSL=4096 REQS_PER_SLOT=4 \
  bash tools/cp-eval/bench/run-decode-load.sh dl-a
```

- Drop the levels above E × n_cap except the one past it. Keep the doublings: the planner's line by running sequences needs at least three doublings of n, with at least 10 steady readings in each.
- A stage sends max(level × 4, 40) requests and ends when they finish, about four request lifetimes. Each stage's end drains: the last requests finish one by one, so we read the steady part of each stage.
- The level past the cap should show waiting requests on decode (`vllm:num_requests_waiting`) while `vllm:num_requests_running` stays at n_cap per engine. That is the cap binding.

## 4. Test B: the KV-fill grid

Long prompts at three concurrencies, in two runs with different prompt lengths. Fill and running sequences then vary independently, and the fill crosses the planner's band.

Choose two prompt lengths L₁ < L₂ with L + 1.25 × OSL < M, so that at n = 32 per engine (or n_cap, if lower) the fill is about 0.2 and about 0.6:

  L ≈ k × C / n − OSL / 2

```sh
for L in <L1> <L2>; do
  NS=... BASE_URL=... MODEL=... OUT=<dir>/runs \
    LEVELS=<E×8,E×16,E×32> ISL=$L OSL=8192 REQS_PER_SLOT=2 RAMP_S=300 \
    bash tools/cp-eval/bench/run-decode-load.sh dl-b-$L
done
```

- `RAMP_S=300` raises each stage's concurrency over 5 min, so the prefill side is not handed E × n × L prompt tokens at once.
- **Check the prefill side can keep up.** In steady state it must compute E × n × L / lifetime prompt tokens/s. With OSL 8192 and a 60–120 ms step, a lifetime is several minutes. If that rate is above V, decode starves, and the run then measures prefill, not decode. In that case lower L₂, or raise OSL. A longer output halves the prefill rate needed for the same fill.
- If M is too small for L₂, take n = n_cap and the largest L that fits. The fill reached is then the most this deployment can hold with unshared prompts, which is itself a result.

## 4a. Test C: agentic sessions that load decode

Tests A and B have no prefix reuse. Agent sessions have a lot: each request repeats its session's context and adds a few percent. So the prefill side computes little, but each running sequence still holds its whole context in the decode KV. An agentic workload with large contexts, short gaps between requests and long enough outputs therefore loads decode, and fills its KV, at a modest prefill cost. Its cache hit rate stays high as long as every live session's context fits in the prefill side's cache.

Use [runbook-agentic.md](runbook-agentic.md) with `run-agentic.sh`, and a `synthetic_agentic` workload changed in these ways from a production-shaped one:
- **No tool loops** (`tool_loop_depth: "0"`), only multi-turn sessions. A tool call ends a response early even with `ignore_eos`, which cuts output lengths.
- **Short user think time**, a few seconds to 15 s, so a session spends most of its time decoding, not waiting.
- **Outputs of about 2k tokens**, so each request keeps a sequence running for a while.
- **Session levels doubling**, for example 32, 64, 128, 256, so the running sequences per engine cover at least three doublings.

Plan the levels with these estimates:
- running sequences ≈ busy share × sessions, where the busy share is the decode time over decode time + think time + TTFT. With these settings it is about 0.8;
- decode fill ≈ running per engine × mean context / C;
- prefill cache needed ≈ sessions × mean context. Compare it with the prefill engines' C, summed. Past it, the prefix hit falls, which is itself a result to record.

Check the workload offline first with `tools/cp-eval/bench/agentic-measure.py` (no server). It reports the prompt and output sizes, the new-token share and the mean wait between requests.

## 5. Export and hand over

Each run writes `<OUT>/<run>/window.txt` with the export window, and `stages.txt` with each stage's start and end. Export each window in two steps. Both lists are generated from the planner's code-derived list by `tools/cp-eval/bench/make-metric-lists.py`, so they hold every metric the capacity planner reads:

1. With the export kit and `tools/cp-eval/bench/export-metrics-cp-full.md`, as in [runbook.md](runbook.md) §5. The kit's log must say `metric list: …export-metrics-cp-full.md, 227 metrics`.
2. With `tools/cp-eval/recapture/fetch-missing.sh` and `tools/cp-eval/bench/export-metrics-cp-special.txt`: the 20 names the kit cannot select by namespace (DCGM GPU series by `exported_namespace`, `kube_node_labels`, the controller's `llmsm_*`, and the `vllm:hisparse_` prefix). Give it the same `FROM`, `TO` and `CHUNK` as step 1 (they are in the export's `window.export.txt`), the kit's export folder as the existing export, and a new folder. It writes the new files to `<new>/new/` and the combined export to `<new>/combined/planner-export/` as hard links, without touching the kit's export. Hand over the combined one. A name the deployment does not export comes back with 0 series, which is not an error.

Then hand over:
- the exports;
- the run folders (`config.yml`, `run.txt`, `log.txt`, `stages.txt`, `window.txt`);
- the deployment record: engine flags of each role, router configuration, image digests, GPU type.

Before handing over, check in `planner-export-series.txt` that these are above 0:
- `vllm:num_requests_running`, `vllm:num_requests_waiting`, `vllm:kv_cache_usage_perc`;
- `vllm:inter_token_latency_seconds_sum`, `vllm:generation_tokens_total`;
- `vllm:cache_config_info`;
- with speculative decoding, also `vllm:spec_decode_num_accepted_tokens_total` and `vllm:spec_decode_num_drafts_total`.

## 6. Time and cost

| test | stages | GPU time, roughly |
|---|---|---|
| A | 8 | 1–1.5 h; dominated by the stages near the cap, where a lifetime is 4–6 min |
| B | 2 runs × 3 | 1–1.25 h, the 5-min ramps included |
| C | 4 levels × 20 min | about 1.5 h with the stage teardowns |

For a first look: test A up to E × n_cap only, and test B with L₂ only.

## 7. Notes

- **ITL is per step.** vLLM v1 records `vllm:inter_token_latency_seconds` once per engine step per request. With speculative decoding, a step emits 1 + accepted tokens, so the time per output token is ITL / (tokens per step). We read the tokens per step from the speculative-decoding counters.
- **Draft acceptance.** The prompts are corpus text, not production traffic, so acceptance differs from production. It is measured, not assumed.
- **Closed loop.** Past the cap, requests wait on the decode side rather than growing a queue at the router without bound. The run ends when every request has finished; `request_timeout` is 1 h.
- **Hybrid attention.** On a model whose layers hold different KV per token (sliding-window or compressed layers beside full attention), the fill does not grow strictly in proportion to the tokens held. The k ≈ n × L / C rule is then only a plan; the measured fill is what counts.
- **A simulator counts prompt tokens with its own tokenizer.** In a dry run against llm-d-inference-sim, its prompt-token counters do not match ISL. The output counts do.
- **Data-parallel balance.** The levels assume the router and the engine's data-parallel balancer spread sequences evenly over the E engines. `vllm:num_requests_running` per `engine` label shows whether they did.
