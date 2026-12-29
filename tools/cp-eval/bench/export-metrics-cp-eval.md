# Metrics for a cp-eval run: BLIS, capacity planner and evaluation

> **cp-eval list (full, 152 metrics).** The export kit's default list (2026-12-27, 66 metrics, for the BLIS conversion) is kept below unchanged. The sections after it add what the capacity planner (release cd08487) and the cp-eval evaluation read; each added row says what the metric is used for and who reads it. Use: `make-planner-export.sh --f <this file>`. A metric the deployment does not export comes back with 0 series, which is not an error (the coordinator series on a fleet without a coordinator, the HPA series without an autoscaler). Left out on purpose: DCGM GPU series (the kit selects on `namespace`, DCGM series carry the Pod's namespace in `exported_namespace`), `vllm:hisparse_*`, SGLang, LMCache, `container_*`, and planner diagnostics the evaluation does not use.

`make-planner-export.sh` reads this file and exports the metrics named in the tables below, in this order. Give it another file with `--f FILE`.

**To add a metric,** add a row to a table: its Prometheus name in backticks, then a description. Rerun with the same
dates and chunk size, and only the new metric is fetched. **To stop exporting one,** delete its row.

- Only table rows whose first cell is a name in backticks count. Headings, text, code blocks and HTML comments are ignored, so notes can go
  anywhere. The first cell of any other table here must not start with a backtick.
- An invalid name, a duplicate or a file without metrics stops the script before it fetches anything. A missing description gives a warning.
- Write names without labels: the script adds the namespace and cluster. A histogram needs its `_bucket`, `_sum` and `_count` listed separately.
- To check the file, run `bash ./make-planner-export.sh --list`. It prints the metrics and contacts nothing.

Names starting with `vllm:` come from the vLLM engines, `llm_d_epp_` from the router, and `kube_` from Kubernetes. The rest are standard web
server and process metrics. "So far" means a counter that grows from the process's start; the scripts use its increase over time.

## Workload: what the clients send

The request rate, each client's share, token lengths, cache hits and speculative acceptance. The workload converter builds the BLIS workload from these.

| Metric | Description | Read by |
|---|---|---|
| `llm_d_epp_request_ttft_seconds_count` | Number of requests, from the time-to-first-token histogram. Gives the request rate and each client's share, and is the divisor for the mean. | `planner-export-to-blis-workload.py`, `planner-bands.py` |
| `llm_d_epp_request_input_tokens_bucket` | Prompt length, as a histogram in tokens: how many requests were at or below each limit (label `le`). Measured at the router, per client. | `planner-export-to-blis-workload.py` |
| `llm_d_epp_request_input_tokens_sum` | Prompt length, added up over all requests, in tokens. Divided by the count it gives the mean. | `planner-export-to-blis-workload.py` |
| `llm_d_epp_request_input_tokens_count` | Number of requests counted in this histogram (prompt length). | `planner-export-to-blis-workload.py` |
| `llm_d_epp_request_output_tokens_bucket` | Output length, as a histogram in tokens: how many requests were at or below each limit (label `le`). Measured at the router, per client. | `planner-export-to-blis-workload.py` |
| `llm_d_epp_request_output_tokens_sum` | Output length, added up over all requests, in tokens. Divided by the count it gives the mean. | `planner-export-to-blis-workload.py` |
| `llm_d_epp_request_output_tokens_count` | Number of requests counted in this histogram (output length). | `planner-export-to-blis-workload.py` |
| `llm_d_epp_request_cached_tokens_bucket` | Prompt tokens read from cache, as a histogram in tokens: how many requests were at or below each limit (label `le`). As the model server reports them in its response; recorded at the router, per client. | `planner-export-to-blis-workload.py` |
| `llm_d_epp_request_cached_tokens_sum` | Prompt tokens read from cache, added up over all requests, in tokens. Divided by the count it gives the mean. | `planner-export-to-blis-workload.py` |
| `llm_d_epp_request_cached_tokens_count` | Number of requests counted in this histogram (prompt tokens read from cache). | `planner-export-to-blis-workload.py` |
| `vllm:request_prompt_tokens_bucket` | Prompt length, as a histogram in tokens: how many requests were at or below each limit (label `le`). Measured by vLLM, per engine. | `planner-export-to-blis-workload.py`, `planner-bands.py` |
| `vllm:request_prompt_tokens_sum` | Prompt length, added up over all requests, in tokens. Divided by the count it gives the mean. | `planner-export-to-blis-workload.py`, `planner-bands.py` |
| `vllm:request_prompt_tokens_count` | Number of requests counted in this histogram (prompt length). | `planner-export-to-blis-workload.py`, `planner-bands.py` |
| `vllm:request_generation_tokens_bucket` | Output length, as a histogram in tokens: how many requests were at or below each limit (label `le`). Measured by vLLM, per engine. | `planner-export-to-blis-workload.py`, `planner-bands.py` |
| `vllm:request_generation_tokens_sum` | Output length, added up over all requests, in tokens. Divided by the count it gives the mean. | `planner-export-to-blis-workload.py`, `planner-bands.py` |
| `vllm:request_generation_tokens_count` | Number of requests counted in this histogram (output length). | `planner-export-to-blis-workload.py`, `planner-bands.py` |
| `vllm:request_prefill_kv_computed_tokens_bucket` | Prompt tokens computed in prefill, without the cached ones, as a histogram in tokens: how many requests were at or below each limit (label `le`). Measured by vLLM, per engine. | `planner-export-to-blis-workload.py`, `planner-bands.py` |
| `vllm:request_prefill_kv_computed_tokens_sum` | Prompt tokens computed in prefill, without the cached ones, added up over all requests, in tokens. Divided by the prompt count (`vllm:request_prompt_tokens_count`) it gives the mean. | `planner-export-to-blis-workload.py`, `planner-bands.py` |
| `vllm:generation_tokens_total` | Output tokens generated so far. With the accepted draft tokens it gives the speculative acceptance. | `planner-export-to-blis-workload.py` |
| `vllm:spec_decode_num_accepted_tokens_total` | Draft tokens accepted by speculative decoding so far. | `planner-export-to-blis-workload.py`, `planner-export-window.py` |
| `vllm:prefix_cache_hits_total` | Prompt tokens found in the engine's own prefix cache so far. | `planner-export-to-blis-workload.py` |
| `vllm:prefix_cache_queries_total` | Prompt tokens looked up in the engine's own prefix cache so far. Hits ÷ queries is the hit rate. | `planner-export-to-blis-workload.py` |

## Deployment: what is running

Pods, roles, GPUs, cache settings, transfers between prefill and decode, router plugins and build, and restarts. They fill `window.txt`, which the BLIS scenario is built from.

| Metric | Description | Read by |
|---|---|---|
| `vllm:cache_config_info` | The engine's cache settings, held in the labels: block size, number of GPU blocks, memory share, offload backend and size. | `planner-export-window.py`, `fill-planner-export-window.py` |
| `vllm:nixl_xfer_time_seconds_count` | Number of cache transfers between engines over NIXL. Shows that prefill hands its cache to decode; empty without prefill/decode. | `planner-export-window.py` |
| `http_request_duration_seconds_count` | Number of HTTP requests, by address and handler. Shows which addresses serve completions and which serve the router's render calls. | `planner-export-window.py`, `planner_router_endpoints.py` |
| `kube_pod_info` | One series per pod, with its node. | `planner-export-window.py` |
| `kube_pod_labels` | The pods' Kubernetes labels: role, engine group and position in it. | `planner-export-window.py` |
| `kube_pod_container_info` | One series per container, with its image, which gives the vLLM version. | `planner-export-window.py` |
| `kube_pod_container_resource_requests` | Resources each container requests, GPUs among them. | `planner-export-window.py` |
| `llm_d_epp_info` | The router's build: commit and build reference, held in the labels. | `planner-export-window.py` |
| `llm_d_epp_plugin_duration_seconds_count` | Number of calls per router plugin. Shows which plugins are in use. | `planner-export-window.py` |
| `llm_d_epp_token_producer_render_duration_seconds_count` | Number of the router's render calls (turning a request into tokens), by result. | `planner-export-window.py`, `planner-export-to-blis-workload.py` |
| `process_start_time_seconds` | When each vLLM and router process started, as a Unix time. Shows restarts inside the window. | `make-planner-export.sh` (`restarts.txt`), `planner-export-window.py` |

## Validation: comparing BLIS with production

Measured latencies. The count of the time-to-first-token histogram is in the workload table.

| Metric | Description | Read by |
|---|---|---|
| `llm_d_epp_request_ttft_seconds_bucket` | Time to first token, as a histogram in seconds: how many requests were at or below each limit (label `le`). From the request reaching the router to the first response byte. For a non-streaming request this is its whole duration, so the scripts compare streaming requests only. | `planner-bands.py`, `planner-meanfit.py` |
| `llm_d_epp_request_ttft_seconds_sum` | Time to first token, added up over all requests, in seconds. Divided by the count it gives the mean. | `planner-bands.py`, `planner-meanfit.py` |
| `llm_d_epp_request_streaming_tpot_seconds_bucket` | Average time per output token, as a histogram in seconds: how many streaming requests were at or below each limit (label `le`). Measured at the router: (duration − time to first token) ÷ (output tokens − 1). | `planner-bands.py`, `planner-meanfit.py` |
| `llm_d_epp_request_streaming_tpot_seconds_sum` | Average time per output token, added up over all streaming requests, in seconds. Divided by the count it gives the mean. | `planner-bands.py`, `planner-meanfit.py` |
| `llm_d_epp_request_streaming_tpot_seconds_count` | Number of streaming requests counted in this histogram (average time per output token). | `planner-bands.py`, `planner-meanfit.py` |
| `vllm:request_prefill_time_seconds_sum` | Time in the prefill phase, added up over all requests, in seconds. Divided by the count it gives the mean. Measured by vLLM, per engine. | `planner-meanfit.py` |
| `vllm:request_prefill_time_seconds_count` | Number of requests counted in this histogram (time in the prefill phase). | `planner-meanfit.py` |
| `llm_d_epp_request_duration_seconds_sum` | End-to-end duration, added up over all requests, in seconds. Divided by the count it gives the mean. Measured at the router. | `planner-export-to-blis-workload.py`, `planner-bands.py` |
| `llm_d_epp_request_duration_seconds_count` | Number of requests counted in this histogram (end-to-end duration). | `planner-export-to-blis-workload.py`, `planner-bands.py` |

## Think time: the pause between conversation rounds

Think time is the mean reuse gap minus the mean request duration. These are empty unless vLLM runs with `--kv-cache-metrics`; the converter then uses 2 s.

| Metric | Description | Read by |
|---|---|---|
| `vllm:kv_block_reuse_gap_seconds_bucket` | Time between two uses of the same cached block, as a histogram in seconds: how many gaps were at or below each limit (label `le`). Sampled, most recent uses only. | `planner-export-to-blis-workload.py` |
| `vllm:kv_block_reuse_gap_seconds_sum` | Time between two uses of the same cached block, added up over all gaps, in seconds. Divided by the count it gives the mean. | `planner-export-to-blis-workload.py` |
| `vllm:kv_block_reuse_gap_seconds_count` | Number of gaps counted in this histogram (time between two uses of the same cached block). | `planner-export-to-blis-workload.py` |

## Cache state and session lives

For checking the modelled session lives and the cache state a simulation should start from. The two request counts also feed the dashboard's production load check. Fetched last, so the tables above are complete first.

| Metric | Description | Read by |
|---|---|---|
| `vllm:kv_block_lifetime_seconds_bucket` | Time a cached block lives, from allocation to eviction, as a histogram in seconds: how many evicted blocks were at or below each limit (label `le`). Sampled. Needs `--kv-cache-metrics`. | no script yet |
| `vllm:kv_block_lifetime_seconds_sum` | Time a cached block lives, from allocation to eviction, added up over all evicted blocks, in seconds. Divided by the count it gives the mean. | no script yet |
| `vllm:kv_block_lifetime_seconds_count` | Number of evicted blocks counted in this histogram (time a cached block lives, from allocation to eviction). | no script yet |
| `vllm:kv_block_idle_before_evict_seconds_bucket` | Time a cached block sits unused before it is evicted, as a histogram in seconds: how many evicted blocks were at or below each limit (label `le`). Sampled. Needs `--kv-cache-metrics`. | no script yet |
| `vllm:kv_block_idle_before_evict_seconds_sum` | Time a cached block sits unused before it is evicted, added up over all evicted blocks, in seconds. Divided by the count it gives the mean. | no script yet |
| `vllm:kv_block_idle_before_evict_seconds_count` | Number of evicted blocks counted in this histogram (time a cached block sits unused before it is evicted). | no script yet |
| `vllm:prompt_tokens_by_source_total` | Prompt tokens so far, by source: computed here, found in the local cache, or transferred from another engine. | no script yet |
| `vllm:prompt_tokens_cached_by_source_total` | Cached prompt tokens so far, by where they came from: GPU, CPU memory, disk, another vLLM instance, or unspecified. | no script yet |
| `vllm:kv_offload_store_bytes_total` | Bytes written from GPU memory to the offload tier so far. | no script yet |
| `vllm:kv_offload_load_bytes_total` | Bytes loaded from the offload tier back to GPU memory so far. | no script yet |
| `vllm:kv_offload_tiering_chunk_hits_total` | Cache chunks found in the offload tiers so far, by tier. | no script yet |
| `vllm:kv_offload_tiering_chunk_queries_total` | Cache chunks looked up in the offload tiers so far, by tier. | no script yet |
| `vllm:external_prefix_cache_hits_total` | Prompt tokens found in the external cache (through the KV connector) so far. | no script yet |
| `vllm:external_prefix_cache_queries_total` | Prompt tokens looked up in the external cache (through the KV connector) so far. | no script yet |
| `llm_d_epp_prefix_prompt_tokens_sum` | Prompt tokens the router checked against its record of the prefix caches, added up over all requests, in tokens. Divided by the count it gives the mean. | no script yet |
| `llm_d_epp_prefix_prompt_tokens_count` | Number of requests the router checked against its record of the prefix caches. It is the same for all four `llm_d_epp_prefix_` metrics, so only this one is fetched. | no script yet |
| `llm_d_epp_prefix_predicted_cached_tokens_sum` | Prompt tokens the router expected in the cache of the endpoint it chose, added up over all requests, in tokens. Divided by `llm_d_epp_prefix_prompt_tokens_count` it gives the mean. | no script yet |
| `llm_d_epp_prefix_best_predicted_cached_tokens_sum` | Highest expected cache hit among the endpoints the router chose from, added up over all requests, in tokens. Divided by `llm_d_epp_prefix_prompt_tokens_count` it gives the mean. | no script yet |
| `llm_d_epp_prefix_best_available_cached_tokens_sum` | Highest expected cache hit among all candidate endpoints, before the router filtered them, added up over all requests, in tokens. Divided by `llm_d_epp_prefix_prompt_tokens_count` it gives the mean. | no script yet |
| `vllm:num_requests_running` | Requests an engine is processing at that moment. | `planner_capacity_report.py` |
| `vllm:num_requests_waiting` | Requests waiting in an engine's queue at that moment. | `planner_capacity_report.py` |

## Capacity planner: required, TPOT and TTFT inputs

Without these the planner finds no replica (required) or refuses the TPOT or TTFT answer. CP `metrics.md` "Need" column.

| Metric | Use | Read by |
|---|---|---|
| `vllm:kv_cache_usage_perc` | KV-cache fill per engine. **Required**: the planner finds the replicas from it, and it is the x axis of the TPOT latency line. Without it capture stops (exit 2). | capacity planner |
| `vllm:inter_token_latency_seconds_sum` | Inter-token latency, added up. With the count: the mean ITL, the y axis of the TPOT latency line. | capacity planner (TPOT), cp-eval comparison |
| `vllm:inter_token_latency_seconds_count` | Number of inter-token intervals. Divisor for the mean; with the generated tokens, tokens per step under speculative decoding. | capacity planner (TPOT), cp-eval comparison |
| `vllm:request_inference_time_seconds_sum` | Engine service time per request, added up. Gives the fixed prefill latency `a` of the TTFT model. | capacity planner (TTFT) |
| `vllm:request_inference_time_seconds_count` | Requests counted in the service-time histogram. Divisor for the mean. | capacity planner (TTFT) |
| `llm_d_epp_flow_control_queue_size` | Requests held in the router's flow-control queue. Tells the planner whether flow control is on, the scheduler queue, and which pool serves the model. | capacity planner (TTFT), cp-eval comparison (saturation) |
| `inference_extension_flow_control_queue_size` | The same queue under the older router metric name. Read when `llm_d_epp_flow_control_queue_size` is absent. | capacity planner (TTFT) |

## Capacity planner: arrival rate at the router

The router latency the planner is scored against (`llm_d_epp_request_ttft_seconds_*`, `llm_d_epp_request_streaming_tpot_seconds_*`) is already in the default list above.

| Metric | Use | Read by |
|---|---|---|
| `llm_d_epp_scheduler_attempts_total` | Scheduling attempts by status. With `status="success"`: the arrival rate when flow control is off; also the requests the router placed on each Pod, and which router serves which model. | capacity planner, cp-eval comparison (work: req/s) |

## Capacity planner: behind a coordinator

A coordinator in front of the router sends each disaggregated request to the router twice, once per phase, so every router counter counts it twice. The planner then takes the arrival rate from `llm_d_coordinator_request_total` and refuses the recording without it ("the engine rows do not stand for the fleet", CP `troubleshooting.md`). Absent (0 series) on a deployment without a coordinator, which is fine.

| Metric | Use | Read by |
|---|---|---|
| `llm_d_coordinator_request_total` | Requests the coordinator received, each counted once. **Needed behind a coordinator**: the arrival rate the planner checks the engines against. | capacity planner, cp-eval comparison (work: req/s) |
| `llm_d_coordinator_request_ttft_seconds_bucket` | The client's TTFT as the coordinator measures it, as a histogram (label `le`). The end-to-end TTFT the planner and the comparison score against; without it the planner combines the phases. | capacity planner (TTFT), cp-eval comparison (measured TTFT) |
| `llm_d_coordinator_request_ttft_seconds_sum` | The client's TTFT, added up. With the count: the mean. | capacity planner, cp-eval comparison |
| `llm_d_coordinator_request_ttft_seconds_count` | Requests counted in the TTFT histogram. Divisor for the mean. | capacity planner, cp-eval comparison |
| `llm_d_coordinator_request_duration_seconds_sum` | Whole-request time at the coordinator, added up. Less every router call's duration, it gives the coordinator's own time (render, hops), which the planner adds when it combines TTFT from the phases. | capacity planner |
| `llm_d_coordinator_request_duration_seconds_count` | Requests counted in the duration histogram. Divisor for the mean. | capacity planner |
| `llm_d_epp_request_duration_seconds_bucket` | Router request duration as a histogram, per router (`job`). For routers that serve only the prefill phase it is the prefill share of the client's TTFT; its percentiles are needed when the coordinator exports no TTFT of its own. | capacity planner (TTFT) |
| `llm_d_coordinator_request_error_total` | Requests the coordinator failed. Errors are excluded from the measured SLO and reported beside it. | capacity planner (diagnostic), cp-eval comparison (errors) |
| `llm_d_coordinator_upstream_request_total` | Calls the coordinator made per phase (label `upstream`). Checks the per-phase doubling of router counts. | capacity planner (diagnostic) |
| `llm_d_coordinator_execution_path_total` | Which phases each request took (label `path`): P/D, decode only, ... Explains a mix of disaggregated and direct requests. | capacity planner (diagnostic) |

## Capacity planner: fleet record from kube-state-metrics

Read with `capture --kube-state-metrics`. Without them the planner needs `--role-of` and assumes every Pod is Ready. `kube_pod_info`, `kube_pod_labels`, `kube_pod_container_info` and `kube_pod_container_resource_requests` are in the default list above.

| Metric | Use | Read by |
|---|---|---|
| `kube_pod_owner` | The ReplicaSet (or other owner) behind each Pod: links a Pod to its variant. | capacity planner |
| `kube_replicaset_owner` | The Deployment behind each ReplicaSet: which variant a Pod belongs to. | capacity planner |
| `kube_pod_status_phase` | Pod phase (Running, Pending, ...): which replicas existed at each step. | capacity planner |
| `kube_pod_status_ready` | Pod Ready condition: which replicas could serve at each step. | capacity planner |
| `kube_pod_status_ready_time` | When each Pod became Ready: start-up time of new replicas. | capacity planner |
| `kube_pod_created` | Pod creation time. | capacity planner |
| `kube_pod_start_time` | Pod start time. | capacity planner |
| `kube_pod_deletion_timestamp` | A Pod being deleted: dropped from the fleet from then on. | capacity planner |
| `kube_pod_container_resource_limits` | Each container's resource limits: the CPU and memory rows of the planner's resource check. | capacity planner |
| `kube_node_labels` | Node labels: the accelerator type and its memory (needs kube-state-metrics to export the `nvidia.com/gpu.*` labels). Without it give `--accelerator`. | capacity planner |
| `kube_deployment_spec_replicas` | Desired replicas per Deployment: variants parked at zero. | capacity planner |
| `kube_deployment_annotations` | The vLLM release and model config if the Deployment is annotated for the planner. Without it give `--vllm-version`. | capacity planner |
| `kube_horizontalpodautoscaler_info` | Which variant each HPA (or KEDA ScaledObject) scales. Absent without an autoscaler. | capacity planner |
| `kube_horizontalpodautoscaler_labels` | HPA labels: the ScaledObject behind an HPA. | capacity planner |
| `kube_horizontalpodautoscaler_spec_min_replicas` | The autoscaler's floor, applied when the planner replays the controller. | capacity planner |
| `kube_horizontalpodautoscaler_spec_max_replicas` | The autoscaler's ceiling, applied when the planner replays the controller. | capacity planner |
| `kube_pod_container_status_restarts_total` | Container restarts: a restart inside the window breaks the run's comparability. | capacity planner (diagnostic), cp-eval comparison |
| `kube_pod_container_status_last_terminated_reason` | Why a container last stopped (for example OOMKilled). | capacity planner (diagnostic), cp-eval comparison |

## Capacity planner: cached fleets (CPU KV tier, P/D transfer)

The planner's tier "needed for TTFT on cached fleets": which tier served a prompt's cached tokens and what loading them cost. The rest of this family is in the default list above.

| Metric | Use | Read by |
|---|---|---|
| `vllm:prompt_tokens_cached_total` | Prompt tokens served from any cache. Cross-checks the per-source counts. | capacity planner, cp-eval comparison (work: computed tokens) |
| `vllm:kv_offload_load_time_total` | Time spent loading KV from the offload tier (CPU). With the bytes loaded: load cost per token. | capacity planner |
| `vllm:kv_offload_store_time_total` | Time spent storing KV to the offload tier. | capacity planner |
| `vllm:kv_offload_total_bytes_total` | All bytes the offload connector moved. | capacity planner |
| `vllm:kv_offload_total_time_total` | All time the offload connector spent moving them. | capacity planner |
| `vllm:kv_offload_tiering_read_bytes_total` | Bytes read from the lower tiers of a tiered offload store. | capacity planner |
| `vllm:kv_offload_tiering_read_time_total` | Time spent on those reads. | capacity planner |
| `vllm:kv_offload_config_info` | The offload configuration (tier sizes and backend), as labels. | capacity planner |
| `vllm:kv_offload_tiering_promotion_latency_seconds_sum` | Promotion latency (lower tier to a higher one), added up. | capacity planner |
| `vllm:kv_offload_tiering_promotion_latency_seconds_count` | Promotions counted. Divisor for the mean. | capacity planner |
| `vllm:nixl_xfer_time_seconds_sum` | KV transfer time between prefill and decode, added up ("required today" on P/D). With the count: mean transfer time, part of TTFT. | capacity planner, cp-eval comparison |
| `vllm:nixl_bytes_transferred_sum` | Bytes NIXL moved. With the transfer time: load time per token of a peer hit. | capacity planner, cp-eval comparison |
| `vllm:nixl_bytes_transferred_count` | Transfers counted. | capacity planner |
| `vllm:num_preemptions_total` | Preemptions ("required today"): preemption recompute is checked from it; also a saturation signal. | capacity planner, `verify.py`, cp-eval comparison (saturation) |

## Evaluation: measured latency (the SLO side)

What the comparison plots as measured SLO against the planner's predictions: TTFT and TPOT at the engine, next to the router and coordinator figures above.

| Metric | Use | Read by |
|---|---|---|
| `vllm:time_to_first_token_seconds_bucket` | Engine TTFT histogram. On P/D the decode engine's TTFT starts after prefill and the KV transfer; the prefill engine's is the prefill part. | `verify.py`, cp-eval comparison, capacity planner (recorded) |
| `vllm:time_to_first_token_seconds_sum` | Engine TTFT, added up. | `verify.py`, cp-eval comparison, capacity planner |
| `vllm:time_to_first_token_seconds_count` | Requests counted in the engine TTFT histogram. | `verify.py`, cp-eval comparison, capacity planner |
| `vllm:inter_token_latency_seconds_bucket` | Inter-token latency histogram (decode): ITL percentiles. | `verify.py`, cp-eval comparison |
| `vllm:request_time_per_output_token_seconds_bucket` | Per-request TPOT histogram (decode): TPOT percentiles per request. | `verify.py`, cp-eval comparison, capacity planner (recorded) |
| `vllm:request_time_per_output_token_seconds_sum` | Per-request TPOT, added up: the mean per request. | cp-eval comparison |
| `vllm:request_time_per_output_token_seconds_count` | Requests counted in the TPOT histogram. | cp-eval comparison |
| `vllm:request_queue_time_seconds_bucket` | Time waiting in the engine queue, histogram: the queueing part of TTFT. | `verify.py`, cp-eval comparison, capacity planner (recorded) |
| `vllm:request_queue_time_seconds_sum` | Engine queue time, added up. | `verify.py`, cp-eval comparison |
| `vllm:request_queue_time_seconds_count` | Requests counted in the queue-time histogram. | `verify.py`, cp-eval comparison |
| `vllm:request_prefill_time_seconds_bucket` | Prefill compute time histogram, queue wait excluded. | `verify.py`, cp-eval comparison, capacity planner (recorded) |
| `vllm:request_decode_time_seconds_bucket` | Decode time histogram, first token to last. | cp-eval comparison, capacity planner (recorded) |
| `vllm:request_decode_time_seconds_sum` | Decode time, added up. | cp-eval comparison |
| `vllm:request_decode_time_seconds_count` | Requests counted in the decode-time histogram. | cp-eval comparison |
| `vllm:e2e_request_latency_seconds_sum` | Engine end-to-end time per request, added up. With the HTTP handler's time: API-server time outside the engine. | cp-eval comparison, capacity planner |
| `vllm:e2e_request_latency_seconds_count` | Requests counted in the end-to-end histogram. | cp-eval comparison, capacity planner |
| `llm_d_epp_flow_control_request_queue_duration_seconds_bucket` | Time a request waited in router flow control: the router part of TTFT before dispatch. | cp-eval comparison, capacity planner |

## Evaluation: work, saturation and errors

The x axes of the comparison (requests/s, tokens/s, computed prompt tokens/s are built from rows of the default list above, plus these) and the signals that a run is past its knee.

| Metric | Use | Read by |
|---|---|---|
| `vllm:request_success_total` | Finished requests by `finished_reason` (stop, length, abort, error): completed req/s and the error check. | `verify.py`, cp-eval comparison (work, errors) |
| `vllm:num_requests_waiting_by_reason` | Waiting requests by reason (KV space, batch slot). The planner counts only these as a prefill queue when published. | `verify.py`, capacity planner, cp-eval comparison (saturation) |
| `vllm:num_requests_kv_fetch_by_stage` | P/D decode requests waiting for their KV to land or for a batch slot. | `verify.py`, capacity planner, cp-eval comparison (saturation) |
| `vllm:iteration_tokens_total_bucket` | Tokens per engine step: whether `--max-num-batched-tokens` binds. | capacity planner, cp-eval comparison |
| `vllm:nixl_num_failed_transfers_total` | Failed KV transfers: requests that errored or were recomputed. | `verify.py`, cp-eval comparison (errors) |
| `vllm:nixl_num_kv_expired_reqs_total` | KV that expired on prefill before decode pulled it. | cp-eval comparison (errors) |
| `vllm:nixl_num_failed_notifications_total` | Lost transfer notifications. | cp-eval comparison (errors) |
| `vllm:spec_decode_num_drafts_total` | Speculative-decoding drafts: with the accepted tokens, the acceptance rate behind TPOT. | `verify.py`, capacity planner, cp-eval comparison |
| `vllm:spec_decode_num_draft_tokens_total` | Draft tokens proposed: the draft length actually used. | capacity planner, cp-eval comparison |
| `vllm:spec_decode_num_accepted_tokens_per_pos_total` | Accepted tokens at each draft position: the spread of tokens per step. | capacity planner, cp-eval comparison |
| `llm_d_epp_request_total` | Requests at each router: work at the router, and the per-phase doubling behind a coordinator. | cp-eval comparison, capacity planner (diagnostic) |
| `llm_d_epp_request_error_total` | Requests the router failed (including 429 from flow control): errors next to the measured SLO. | cp-eval comparison (errors) |
| `llm_d_epp_flow_control_requests_total` | Flow-control outcomes (dispatched, rejected, evicted by TTL): where the router starts shedding. | `verify.py`, capacity planner, cp-eval comparison (saturation) |
| `llm_d_epp_flow_control_pool_saturation` | The router's saturation estimate for the pool. | capacity planner, cp-eval comparison (saturation) |
| `llm_d_epp_flow_control_detector_saturation` | The saturation detector's reading. | cp-eval comparison (saturation) |
| `llm_d_epp_inflight_requests` | Requests the router holds in flight per Pod: concurrency against the decode guard. | capacity planner (recorded), cp-eval comparison |
| `llm_d_epp_inflight_tokens` | Uncached prompt tokens in flight per Pod. | capacity planner (recorded), cp-eval comparison |
| `llm_d_epp_per_endpoint_queue_size` | Each Pod's queue as the router reads it. | capacity planner (recorded), cp-eval comparison |
| `llm_d_epp_ready_endpoints` | Pods the router could pick: a drop means an engine left the pool. | cp-eval comparison (diagnostic) |

## Rows of the default list that the planner and the evaluation also read

Already exported by the default list above (a bullet list, so the kit does not read it again). Their use beyond BLIS:

- `vllm:cache_config_info`: KV capacity in tokens (`num_gpu_blocks` × `block_size`): turns KV fill into tokens. TPOT input.
- `vllm:generation_tokens_total`: Output token rate: the TPOT line check. Comparison x axis: output tok/s.
- `vllm:request_prompt_tokens_sum / _count`: Mean prompt length: KV per request (TPOT input). Comparison x axis: prompt tok/s.
- `vllm:request_generation_tokens_sum / _count`: Mean output length and request rate per replica (TPOT input). Comparison x axis: req/s.
- `vllm:num_requests_waiting`: Engine queue; its least value in each minute gives the prefill busy minutes (TTFT input `V_P`). Saturation signal.
- `vllm:request_prefill_kv_computed_tokens_sum`: Computed prompt tokens per second: prefill capacity `V_P` (TTFT input). Comparison x axis: computed input tok/s.
- `vllm:prefix_cache_hits_total / _queries_total`: GPU prefix-cache hit rate ("required today").
- `vllm:nixl_xfer_time_seconds_count`: KV transfers counted: mean transfer time ("required today" on P/D).
- `llm_d_epp_request_ttft_seconds_bucket / _sum / _count`: The router's TTFT, which the planner's backtest scores against (with label `streaming`). Behind a coordinator it is the decode phase only.
- `llm_d_epp_request_streaming_tpot_seconds_bucket / _sum / _count`: The router's TPOT: the bucket is a TPOT input (percentile from the mean), all three are what the backtest scores against.
- `llm_d_epp_request_output_tokens_sum / _count`: Behind a coordinator: a router serving only the prefill phase reports one output token per request, which is how the planner tells the phases apart.
- `llm_d_epp_request_duration_seconds_sum / _count`: Behind a coordinator: the prefill phase's mean share of TTFT.
- `kube_pod_info`, `kube_pod_labels`, `kube_pod_container_info`, `kube_pod_container_resource_requests`: Pods, their role (`llm-d.ai/role` label), containers (a `coordinator` container is detected here) and GPU requests.
- `vllm:prompt_tokens_by_source_total`, `vllm:prompt_tokens_cached_by_source_total`, `vllm:external_prefix_cache_*`, `vllm:kv_offload_*`: Cached tokens by tier: needed for TTFT on cached fleets; computed vs cached share in the comparison.
- `vllm:num_requests_running`: Running requests per engine: concurrency in the comparison.
- `process_start_time_seconds`: Restarts inside the window (`restarts.txt`).
