# Small P/D stack (tooling-cluster tests)

1 prefill + 1 decode vLLM pod (1 GPU each, `Qwen/Qwen3-0.6B`) behind the llm-d router in standalone mode.
It is used for the S1 T12 safety test and, later, for the E0 smoke test.

| File | What |
|---|---|
| `pd-fleet.yaml` | ServiceAccount + sidecar Role/RoleBinding; the Deployments `cp-eval-pd-prefill` and `cp-eval-pd-decode` (label `cp-eval/gpu=true`, Recreate, replicas 0) |
| `router-values.yaml` | cp-eval overrides for the router chart: no cluster-scoped RBAC, pinned EPP image, smaller resources |
| `install.sh` | `NS=<ns> LLMD=<llm-d checkout> bash install.sh`: applies the fleet at 0 and installs the router (Helm release `pd-disaggregation`). It refuses to install if the chart renders any cluster-scoped object. |
| `t12-test.sh` | `NS=<ns> bash t12-test.sh`: the P/D lease-lapse test (at most 2 GPUs, about 30 min) |

Differences from the upstream guide (`llm-d/guides/pd-disaggregation`, llm-d 5780cdf2):

- **Plain Deployments, not a DisaggregatedSet.** The cp-eval guard scales labelled Deployments.
- **RDMA without SCC changes.** Each pod gets one `rdma/roce_gdr` and the namespace network `multi-nic-compute`, with `UCX_MAX_RMA_RAILS=1`. The guide's OpenShift overlay instead uses 8 SR-IOV VFs and added capabilities (privileged SCC). `t12-test.sh` (T12b) checks that the KV transfer really uses RDMA.
- **Model from Hugging Face**, not a node-local cache.
- **Images pinned.** The sidecar and EPP are pinned by digest, because upstream uses `:main`.

Prerequisite: the guard must be installed in the namespace (`../guard/install.sh`).
Never scale the fleet without a live lease; the guard reaps it otherwise.
