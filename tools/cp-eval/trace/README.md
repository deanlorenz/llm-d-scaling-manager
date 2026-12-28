# Trace synthesizer

Turns a workload spec (numbers only) into a Mooncake JSONL trace for inference-perf (`data.trace.format: Mooncake`).

| File | What |
|---|---|
| `extract_export.py` | Reduces a planner metrics export (Prometheus `query_range` JSON per metric and time chunk) to small aggregates: histogram and counter increases by role, a few time-binned counters, gauge means. Its output holds production numbers: git-ignored places only. |
| `derive_spec.py` | aggregates → workload summary + a `synth.py` spec. It separates what is measured (rates, ISL/OSL histograms, prompt tokens by source, reuse gaps, cache sizes) from what is modelled (`--model` JSON: groups, system prefix, `p_new`, live contexts, arrival steps). |
| `hour_spec.py` | "Production hour" mode: from `extract_export.py --bin-s 60 --bin-all` aggregates, picks one clock hour (default: the hour with the median request count) and writes its spec: the rate series per 60 s bin, plus that hour's ISL/OSL histograms, hit target and reuse-gap mean |
| `synth.py` | spec JSON → trace JSONL(.gz) + `<trace>.intended.json`. Options, all off by default: `--rate-scale`, `--max-model-len`, `--duration-s`, `--warmup-s`, `--ladder r1,r2,.. --step-s --gap-s`, `--lru-blocks`, `--vllm-buckets`. See the docstring. |
| `check.py` | Reads a trace and reports ISL/OSL, rate per step, prefix hit rate with an infinite cache and with an LRU block cache of N blocks, and block reuse gaps, against the spec |
| `example-spec.json` | Example spec. Every number in it is made up. |

```
python3 -I synth.py example-spec.json /tmp/t.jsonl
python3 -I check.py /tmp/t.jsonl --spec example-spec.json --lru-blocks 2000,10000
```

## End-to-end: production hour → trace → intended → verify

```
python3 -I extract_export.py <export-dir> agg-60s.json --bin-s 60 --bin-all
python3 -I hour_spec.py agg-60s.json hour-summary.json hour-spec.json [--model model.json]
# calibration ladder for an environment (same lengths and prefix model):
python3 -I synth.py hour-spec.json ladder.jsonl --ladder 0.5,1,2,4,8 --step-s 180 --gap-s 60 --warmup-s 120 \
    --max-model-len 32768 --lru-blocks 25000 --vllm-buckets agg.json
# the hour itself, rate-scaled to the environment's capacity (production-identical prompts: omit --max-model-len):
python3 -I synth.py hour-spec.json hour.jsonl --rate-scale S --duration-s 2700 --warmup-s 300 \
    --max-model-len 32768 --lru-blocks 25000 --vllm-buckets agg.json
```

`<trace>.intended.json` is what the server should observe in the measured window (timestamps ≥ the warm-up) if the system keeps up:
- requests per 60 s and per 300 s;
- ISL and OSL histograms in vLLM's bucket boundaries;
- ISL/OSL mean, p50 and p95;
- ideal and LRU token-weighted hit rates;
- how much of the ISL was capped.

Feed the trace to inference-perf as one stage. Both `load.trace` and `data.trace` use `format: Mooncake`, and `data.trace` also sets `block_size` to the spec's value:

```yaml
load:
  type: trace_replay
  trace: {file: /data/trace.jsonl.gz, format: Mooncake}
data:
  type: random
  trace: {file: /data/trace.jsonl.gz, format: Mooncake, block_size: 128}
```

`server.ignore_eos` defaults to true, so the server generates `output_length` tokens.

## Two inference-perf facts that shape the design (pinned 867ee5d)

- **Every stage starts the rows over from line 0.** Each `constant`/`poisson` stage calls `get_data()` again (`load_generator.py`; `config.md`: "each stage starts the data over"). In a multi-stage run, stage 2 resends stage 1's prompts.
- **Tokens past the named blocks come from `(load.base_seed, line number)`.** So the same line number means the same tail, even across two trace files.

**Consequences:**
- Every row names all its blocks, `ceil(input_length / block_size)` hash ids, so a prompt is fixed by its hash ids alone.
- A ladder with fresh prompts per step needs either one `trace_replay` stage, with the ladder baked into the timestamps (Poisson per step and empty gaps; this is what `synth.py` writes), or one inference-perf run per step, each with its own trace file and the same `base_seed`. Shared blocks then stay identical, so the cache stays warm.

## Prefix model: live contexts

What production metrics give:
- the ISL and OSL histograms;
- the token-weighted hit rate (`prefix_cache_hits/queries`, by role);
- per-request cached tokens (EPP histogram);
- KV block reuse gaps.

They do not give which requests share which blocks. That part is a model:

- G tenant groups, each with a fixed system prefix of S tokens, shared by the group.
- K live contexts (conversations or agent sessions). A row opens a new context with probability `p_new`, sharing only its group's system prefix. Otherwise it continues a live context: it reuses the first `h · ISL` tokens, with h drawn from a Beta distribution around `h_reuse`, and then appends new blocks.
  - Among 16 random live contexts it picks the shortest one that is long enough, which keeps the ISL distribution as specified.
  - The context then becomes this row.
- `h_reuse` is calibrated (bisection) so that the infinite-cache, token-weighted hit rate meets `prefix.hit_target`.
- K and the rate set how far back in time reuse reaches, i.e. how the hit rate drops with a smaller cache. `check.py --lru-blocks` shows that curve.
