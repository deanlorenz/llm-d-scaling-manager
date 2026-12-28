# cp-eval: the tooling-cluster environment (optional)

This page describes the small P/D environment we deploy on our own tooling cluster to test the benchmark tooling. The [runbook](runbook.md) does not need it. On any other environment, skip this page and follow the runbook from section 0.

## What is deployed, in one namespace we own

| part | where | notes |
|---|---|---|
| GPU guard | `tools/cp-eval/guard/` (see its README) | a lease that the run renews; if the run dies, the fleet is scaled to 0 within about 8 min. Runs are at most 60 min |
| namespace Prometheus v3.5.0 | `tools/cp-eval/prometheus/` | scrapes the engines and the client. It labels the P/D role `role`; `e2e/capture.py` renames it to `llm_d_ai_role` |
| P/D stack | `tools/cp-eval/pd-stack/install.sh` | plain Deployments at 0 replicas, plus the llm-d router Helm release (EPP + P/D sidecar), namespace-scoped only |
| fleet | `tools/cp-eval/pd-stack/pd-fleet-qwen3-8b.yaml` | 1 prefill + 1 decode, Qwen3-8B, vLLM v0.34.0, H100-80GB, NixlConnector over RDMA (`rdma/roce_gdr`), 131072 context through YaRN, decode `kv_load_failure_policy: recompute` |
| simulator | `tools/cp-eval/cpu-checks/sim.sh` | CPU-only llm-d inference simulator, for dry runs |

The YaRN override has to set `max_position_embeddings` as well as `rope_parameters`: vLLM v0.34.0 treats `max_position_embeddings` as already scaled. The 0.6B fleet `pd-fleet.yaml` is for quick mechanics checks.

## One run on this environment

`pd-stack/gpu-run.sh` wraps one benchmark run:
1. It gates on free GPUs and applies the fleet at 0 replicas.
2. It starts the lease and scales the fleet to 1P+1D. It fails fast if a container restarts twice.
3. It runs the command, with `PREFILL_POD`, `DECODE_POD`, `MODEL` and `ROUTER_URL` exported.
4. It always releases the GPUs.

`e2e/run-e2e.sh` does the runbook's sections 4 and 5 against this environment. It runs the client Job, captures from the namespace Prometheus (`e2e/capture.py`), then verifies.

```sh
cd tools/cp-eval/pd-stack
NS=<ns> FLEET=pd-fleet-qwen3-8b.yaml MINUTES=55 LOGDIR=<dir> TRACE=<trace.jsonl.gz> INTENDED=<trace.intended.json> OUT=<dir> \
  DEADLINE=<client s> CPU=8 MEM=16 bash gpu-run.sh <run-id> bash ../e2e/run-e2e.sh <name>
```

Set `DEADLINE` so that Ready time + `DEADLINE` + about 2 min fits inside `MINUTES`. The pod placement is logged from the pods themselves.

## Environment issues seen here

- KV transfers ran at about 0.7 GB/s each during the hour runs, against 10.6 GB/s for a single large transfer in the RDMA check.
- The NIC's GID table changed in bursts, about every 8 min.
- Some runs had NIXL `REMOTE_DISCONNECT` failures, followed by failed transfer setups. With `kv_load_failure_policy: fail`, the requests involved end with an error.

These belong to this environment, not to the benchmark.
