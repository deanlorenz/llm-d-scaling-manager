# cp-eval runbook: a synthetic agentic test on an existing environment

This runbook drives an existing inference endpoint with **closed-loop synthetic agent sessions**, using inference-perf's `synthetic_agentic` generator. Each session is an agent:
- it carries a shared system prompt and a tool catalog;
- it works in turns, and within a turn it runs a tool loop;
- its next request goes out only after the previous answer, plus a simulated tool or think time;
- its context grows over the session and is compacted when it gets too large.

The load knob is the number of **concurrent sessions**, one stage per level.

It complements the production replay of [runbook.md](runbook.md), it does not replace it:

| | production replay ([runbook.md](runbook.md)) | synthetic agentic (this page) |
|---|---|---|
| load | open loop: every request at its production timestamp | closed loop: a session's next request waits for the previous answer |
| matched to production | rate shape, prompt and output lengths, prefix reuse | only roughly, by hand, to fleet-wide averages; session shape is a guess |
| knob | request rate (trace timestamps) | concurrent sessions |
| tells us | the fleet under production's own traffic | the fleet under agent-style sessions; a second workload for checking the planner's predictions |

Like [runbook.md](runbook.md), it is environment-agnostic. It deploys nothing but one CPU-only client Job and one ConfigMap in a namespace you choose. It changes nothing in the serving stack.

## 0. What the environment provides

Everything in [runbook.md](runbook.md) §0, plus:
- the **chat** API (`/v1/chat/completions`) with streaming through the router;
- for the default workload, **tool calling**. The generator forces each tool step with a named `tool_choice`. vLLM accepts a named `tool_choice` only when the server runs a tool parser, that is, when it is started with `--enable-auto-tool-choice` and `--tool-call-parser` ([vLLM tool calling](https://docs.vllm.ai/en/latest/features/tool_calling.html)). If your server has no tool parser, use the no-tools workload (§1); do not change the server for this test.

## 1. Pre-check: which workload fits the server

Send one request with a named tool choice through the router, from a pod in the namespace or a port-forward:

```sh
curl -s $BASE_URL/v1/chat/completions -H 'content-type: application/json' -d '{
  "model": "'$MODEL'", "max_tokens": 50,
  "messages": [{"role": "user", "content": "read file a.py"}],
  "tools": [{"type": "function", "function": {"name": "read_file",
    "parameters": {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]}}}],
  "tool_choice": {"type": "function", "function": {"name": "read_file"}}}'
```

| answer | use |
|---|---|
| 200 with `tool_calls` | the tools workload |
| 400 naming a tool parser or `tool_choice` | the no-tools workload (tool loop depth 0) |
| tools work, but the run's log shows `Tool validation failed` (a schema keyword the server rejects) | the tools workload with `CLEAN_TOOLS=true` (inference-perf rewrites tool schemas into the subset such servers accept; it changes the prompt slightly) |

The workload files are YAML holding one `data:` block for `synthetic_agentic`. The two delivered with the test are hand-set to the production service's fleet-wide averages. They are confidential, because they are derived from production metrics.

## 2. Dry run (about 10 min)

```sh
NS=<ns> BASE_URL=<router URL> MODEL=<served model name> TOKENIZER=<HF id or path> [HF_SECRET=<secret>] \
  [KUBECTL=oc] WORKLOAD=<workload.yml> OUT=./runs LEVELS=2 STEP_S=300 CPU=8 MEM=32 [CLEAN_TOOLS=true] \
  bash tools/cp-eval/bench/run-agentic.sh ag-dryrun
```

It checks that:
- the tokenizer loads;
- the router takes chat requests with tools (or without, for the no-tools workload);
- sessions succeed.

Read the end of `runs/ag-dryrun/log.txt`: the session table (`Sessions Succeeded`, `request_failed`) and the per-stage success counts. Expect a short delay before the first request (under 30 s in our local check), while the tokenizer loads and inference-perf builds the first session graphs.

## 3. The concurrency ladder

```sh
... LEVELS=16,48,96 STEP_S=2400 bash tools/cp-eval/bench/run-agentic.sh ag-ladder
```

- **Levels.** A session sends roughly one request every 30 s on average (tool and think time plus service time), so 16 / 48 / 96 sessions give an order of 0.5 / 1.5 / 3 req/s. The measured rate is what counts. Choose the levels around your own knee.
- **Step length.** Sessions are long (tens of requests over tens of minutes), and every stage starts its sessions from scratch. So a stage is 40 min, and the analysis uses its second half.
- **Stage boundaries.** At the end of a stage, requests in flight finish and sessions still running are cut short. inference-perf records them as truncated and excludes them from the session counts. The next stage starts new sessions with fresh contexts.
- **Run time.** It runs about 2 h 15 min. For a shorter first look, run two levels.

When it ends:
- `runs/ag-ladder/stages.txt` has the start and end of every stage;
- `runs/ag-ladder/window.txt` has the metrics window to export (`EXPORT_FROM_ISO` / `EXPORT_TO_ISO`) and the client exit.

## 4. Export and analysis

Export the window with your environment's exporter, as in [runbook.md](runbook.md) §5, with the same two lists (`tools/cp-eval/bench/export-metrics-cp-full.md` through the kit, then `export-metrics-cp-special.txt` through `tools/cp-eval/recapture/fetch-missing.sh`). There is no intended workload to verify against: the closed loop decides how much is sent.

The analysis reads, per stage (second half), from the server side:
- the request rate achieved;
- prompt and output lengths;
- the prefix-cache hit rate;
- the KV usage on prefill and decode;
- queueing;
- TTFT and TPOT at the engines and at the router.

It also reads inference-perf's session metrics (session duration, failed and truncated sessions). These recordings feed the capacity-planner comparison in [analysis-playbook.md](analysis-playbook.md), with the achieved rate standing in for the request rate.

Hand over:
- the export;
- the folder `runs/ag-ladder/` (`config.yml`, `run.txt`, `log.txt`, `stages.txt`, `window.txt`);
- the engine flags and router configuration of the run, including whether a tool parser was on.

## 5. Notes

- **Closed loop.** A slower server slows the sessions, so the offered rate falls as the fleet saturates. Above the knee this shows up as longer sessions and lower throughput, not as a growing queue of open-loop requests.
- **Synthetic text and speculative decoding.** Prompts are synthetic, and outputs are real model text fed back into the next turn. A server with speculative decoding will see a different draft acceptance than in production. Report the acceptance from the server metrics next to the results; do not change the server for it.
- **Forced tool calls** use the server's structured-output backend. The first use of each tool schema compiles a grammar, which adds latency to those requests.
- **Output lengths.** `ignore_eos` is on by default (`IGNORE_EOS=true`), so plain answers have the workload's lengths. Tool-call turns are sized by the call itself, so they are short.
- **Client resources.** inference-perf builds session graphs on demand and frees them when a session ends. Memory grows with the number of concurrent sessions and their context. `CPU=8 MEM=32` is the starting point. Our local checks ran only a few sessions, so it is not yet checked at 96 sessions. If the log shows memory trouble or requests falling behind at the top level, rerun with `CPU=16 MEM=64`.
- **Local check without a cluster.** `LOCAL=podman` runs the same image with podman against a local endpoint, for example the llm-d inference simulator. The simulator accepts tool calls and needs `CLEAN_TOOLS=true`.
