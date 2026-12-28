# Metrics for a cp-eval benchmark window

A metric list in the export kit's format (`make-planner-export.sh --f <this file>`): every metric `e2e/verify.py` reads, plus the
saturation and deployment-record series the comparison uses. Names only, no labels: the exporter adds namespace and cluster.
Histograms list `_bucket`, `_sum` and `_count` separately where the analysis needs them.

## Fidelity: did the servers see the intended workload

| Metric | Description |
|---|---|
| `vllm:request_generation_tokens_count` | requests finished (decode): count and rate checks. |
| `vllm:request_generation_tokens_bucket` | output length histogram (decode): OSL check. |
| `vllm:request_generation_tokens_sum` | output tokens summed (decode): OSL mean. |
| `vllm:request_prompt_tokens_bucket` | prompt length histogram (prefill): ISL check. |
| `vllm:request_prompt_tokens_sum` | prompt tokens summed (prefill): ISL mean. |
| `vllm:request_prompt_tokens_count` | prompts counted (prefill). |
| `vllm:request_success_total` | finished requests by finished_reason (stop, length, abort, error): error check. |
| `vllm:request_prefill_kv_computed_tokens_sum` | prompt tokens computed in prefill: not-computed (hit) fraction. |
| `vllm:prefix_cache_hits_total` | GPU prefix-cache hit tokens. |
| `vllm:prefix_cache_queries_total` | GPU prefix-cache queried tokens. |
| `vllm:external_prefix_cache_hits_total` | external (CPU / connector) prefix-cache hit tokens. |
| `vllm:external_prefix_cache_queries_total` | external prefix-cache queried tokens. |
| `vllm:prompt_tokens_by_source_total` | prompt tokens by source (computed, local hit, external). |
| `vllm:generation_tokens_total` | output tokens generated (decode): token throughput. |

## Latency and saturation, per engine

| Metric | Description |
|---|---|
| `vllm:time_to_first_token_seconds_bucket` | engine TTFT histogram (on P/D the decode engine's starts after prefill and the KV transfer). |
| `vllm:time_to_first_token_seconds_sum` | engine TTFT summed. |
| `vllm:time_to_first_token_seconds_count` | engine TTFT counted. |
| `vllm:inter_token_latency_seconds_bucket` | inter-token latency histogram (decode). |
| `vllm:inter_token_latency_seconds_sum` | inter-token latency summed. |
| `vllm:inter_token_latency_seconds_count` | inter-token latency counted. |
| `vllm:request_time_per_output_token_seconds_bucket` | per-request TPOT histogram. |
| `vllm:request_queue_time_seconds_bucket` | time waiting in the engine queue. |
| `vllm:request_queue_time_seconds_sum` | engine queue time summed. |
| `vllm:request_queue_time_seconds_count` | engine queue time counted. |
| `vllm:request_prefill_time_seconds_bucket` | prefill compute time histogram. |
| `vllm:num_requests_running` | requests running per engine. |
| `vllm:num_requests_waiting` | requests waiting per engine. |
| `vllm:num_requests_waiting_by_reason` | waiting requests by reason. |
| `vllm:num_requests_kv_fetch_by_stage` | decode requests by KV-fetch stage (P/D hand-off backlog). |
| `vllm:kv_cache_usage_perc` | GPU KV-cache fill per engine. |
| `vllm:num_preemptions_total` | preemptions. |
| `vllm:nixl_xfer_time_seconds_count` | KV transfers (NIXL). |
| `vllm:nixl_xfer_time_seconds_sum` | KV transfer time summed. |
| `vllm:nixl_bytes_transferred_sum` | KV bytes transferred. |
| `vllm:nixl_num_failed_transfers_total` | failed KV transfers. |
| `vllm:cache_config_info` | engine cache configuration (block size, KV capacity). |

## Router: what the users saw

| Metric | Description |
|---|---|
| `llm_d_epp_request_ttft_seconds_bucket` | user-facing TTFT histogram at the router. |
| `llm_d_epp_request_ttft_seconds_sum` | router TTFT summed. |
| `llm_d_epp_request_ttft_seconds_count` | router TTFT counted (requests). |
| `llm_d_epp_request_streaming_tpot_seconds_bucket` | user-facing TPOT histogram at the router. |
| `llm_d_epp_request_streaming_tpot_seconds_sum` | router TPOT summed. |
| `llm_d_epp_request_streaming_tpot_seconds_count` | router TPOT counted. |
| `llm_d_epp_flow_control_queue_size` | router flow-control queue length. |
| `llm_d_epp_flow_control_requests_total` | router flow-control outcomes (dispatched, evicted, rejected). |

## Deployment record

| Metric | Description |
|---|---|
| `process_start_time_seconds` | process starts: flags and router config held through the window when none is inside it. |
| `kube_pod_info` | pods and nodes. |
| `kube_pod_labels` | pod labels (role). |
| `kube_pod_container_resource_requests` | GPUs and CPU per container. |

## Also read by the BLIS conversion (so one export serves both)

| Metric | Description |
|---|---|
| `llm_d_epp_request_input_tokens_bucket` | read by the export kit's BLIS conversion or its validation; kept so the same window feeds BLIS. |
| `llm_d_epp_request_input_tokens_sum` | read by the export kit's BLIS conversion or its validation; kept so the same window feeds BLIS. |
| `llm_d_epp_request_input_tokens_count` | read by the export kit's BLIS conversion or its validation; kept so the same window feeds BLIS. |
| `llm_d_epp_request_output_tokens_bucket` | read by the export kit's BLIS conversion or its validation; kept so the same window feeds BLIS. |
| `llm_d_epp_request_output_tokens_sum` | read by the export kit's BLIS conversion or its validation; kept so the same window feeds BLIS. |
| `llm_d_epp_request_output_tokens_count` | read by the export kit's BLIS conversion or its validation; kept so the same window feeds BLIS. |
| `llm_d_epp_request_cached_tokens_bucket` | read by the export kit's BLIS conversion or its validation; kept so the same window feeds BLIS. |
| `llm_d_epp_request_cached_tokens_sum` | read by the export kit's BLIS conversion or its validation; kept so the same window feeds BLIS. |
| `llm_d_epp_request_cached_tokens_count` | read by the export kit's BLIS conversion or its validation; kept so the same window feeds BLIS. |
| `vllm:request_prefill_kv_computed_tokens_bucket` | read by the export kit's BLIS conversion or its validation; kept so the same window feeds BLIS. |
| `vllm:spec_decode_num_accepted_tokens_total` | read by the export kit's BLIS conversion or its validation; kept so the same window feeds BLIS. |
| `http_request_duration_seconds_count` | read by the export kit's BLIS conversion or its validation; kept so the same window feeds BLIS. |
| `kube_pod_container_info` | read by the export kit's BLIS conversion or its validation; kept so the same window feeds BLIS. |
| `llm_d_epp_info` | read by the export kit's BLIS conversion or its validation; kept so the same window feeds BLIS. |
| `llm_d_epp_plugin_duration_seconds_count` | read by the export kit's BLIS conversion or its validation; kept so the same window feeds BLIS. |
| `llm_d_epp_token_producer_render_duration_seconds_count` | read by the export kit's BLIS conversion or its validation; kept so the same window feeds BLIS. |
| `vllm:request_prefill_time_seconds_sum` | read by the export kit's BLIS conversion or its validation; kept so the same window feeds BLIS. |
| `vllm:request_prefill_time_seconds_count` | read by the export kit's BLIS conversion or its validation; kept so the same window feeds BLIS. |
| `llm_d_epp_request_duration_seconds_sum` | read by the export kit's BLIS conversion or its validation; kept so the same window feeds BLIS. |
| `llm_d_epp_request_duration_seconds_count` | read by the export kit's BLIS conversion or its validation; kept so the same window feeds BLIS. |
| `vllm:kv_block_reuse_gap_seconds_bucket` | read by the export kit's BLIS conversion or its validation; kept so the same window feeds BLIS. |
| `vllm:kv_block_reuse_gap_seconds_sum` | read by the export kit's BLIS conversion or its validation; kept so the same window feeds BLIS. |
| `vllm:kv_block_reuse_gap_seconds_count` | read by the export kit's BLIS conversion or its validation; kept so the same window feeds BLIS. |
| `vllm:prompt_tokens_cached_by_source_total` | read by the export kit's BLIS conversion or its validation; kept so the same window feeds BLIS. |
| `vllm:spec_decode_num_drafts_total` | read by the export kit's BLIS conversion or its validation; kept so the same window feeds BLIS. |
