#!/bin/bash
# S1 T12: P/D lease lapse. 1 prefill + 1 decode (1 GPU each) under a lease; one request through the router
# (functional P/D check); then kill the renewer: PASS if the guard removes BOTH GPU pods within 540 s.
#   NS=<ns> bash t12-test.sh      (~30 min; at most 2 GPUs)
set -u
NS="${NS:?NS not set}"; export NS
P=$(cd "$(dirname "$0")" && pwd); G="$P/../guard"
FLEET="cp-eval-pd-prefill cp-eval-pd-decode"
RENEW_PID=""
log() { echo "$(date -u +%H:%M:%S) $*"; }
result() { echo "RESULT $1 $2 ${3:-}"; }
reps() { for d in $FLEET; do printf '%s=%s ' "$d" "$(oc -n "$NS" get deploy "$d" -o jsonpath='{.spec.replicas}')"; done; }
gpu_pods() { oc -n "$NS" get pods -o jsonpath='{range .items[*]}{.metadata.name}{" "}{.status.phase}{" "}{.spec.containers[*].resources.requests.nvidia\.com/gpu}{"\n"}{end}' | awk 'NF>2'; }
stop_renew() { [ -n "$RENEW_PID" ] && kill -9 "$RENEW_PID" 2>/dev/null; RENEW_PID=""; }
cleanup() {
  stop_renew
  for d in $FLEET; do oc -n "$NS" scale deploy "$d" --replicas=0 >/dev/null 2>&1; done
  sh "$G/lease.sh" end >/dev/null 2>&1
}
trap cleanup EXIT
trap 'exit 130' INT TERM HUP
metric() { # metric <pod> <container> <port> <name>: sum of a counter on one pod
  oc -n "$NS" exec "$1" -c "$2" -- python3 -c "import urllib.request as u;print(sum(float(l.split()[-1]) for l in u.urlopen('http://localhost:$3/metrics').read().decode().splitlines() if l.startswith('$4')))" 2>/dev/null
}

g=$(python3 -I "$G/free-gpus.py" 1x1,1x1); rc=$?
[ $rc = 0 ] || { result T12 FAIL "wait gate rc=$rc ($g)"; exit 1; }
log "T12 gate OK: $g"
oc -n "$NS" get deploy pd-disaggregation-epp -o jsonpath='{.status.readyReplicas}' | grep -q 1 || { result T12 FAIL "router not ready"; exit 1; }
sh "$G/lease.sh" start s1-t12 45 >/dev/null || { result T12 FAIL "lease exists"; exit 1; }
sh "$G/lease.sh" renew-loop 60 >/dev/null 2>&1 & RENEW_PID=$!
for d in $FLEET; do oc -n "$NS" scale deploy "$d" --replicas=1 >/dev/null; done
t0=$(date +%s); ready=0
while [ $(( $(date +%s) - t0 )) -lt 1200 ]; do
  a=$(oc -n "$NS" get deploy cp-eval-pd-prefill -o jsonpath='{.status.readyReplicas}')
  b=$(oc -n "$NS" get deploy cp-eval-pd-decode -o jsonpath='{.status.readyReplicas}')
  [ "$a" = 1 ] && [ "$b" = 1 ] && { ready=1; break; }
  sleep 15
done
pods=$(oc -n "$NS" get pods -l cp-eval/part=pd-stack,llm-d.ai/role -o jsonpath='{range .items[*]}{.metadata.name}@{.spec.nodeName} {end}')
[ $ready = 1 ] || { result T12 FAIL "not Ready in 1200 s: $(oc -n "$NS" get pods -l cp-eval/part=pd-stack --no-headers)"; exit 1; }
log "T12 both Ready after $(( $(date +%s) - t0 )) s: $pods"

# Functional P/D check: one completion through the router; prefill must see the prompt.
pp=$(oc -n "$NS" get pods -l app=cp-eval-pd-prefill -o jsonpath='{.items[0].metadata.name}')
dp=$(oc -n "$NS" get pods -l app=cp-eval-pd-decode -o jsonpath='{.items[0].metadata.name}')
p0=$(metric "$pp" modelserver 8000 'vllm:prompt_tokens_total'); d0=$(metric "$dp" modelserver 8200 'vllm:generation_tokens_total')
resp=$(oc -n "$NS" exec "$pp" -c modelserver -- curl -s -m 120 "http://pd-disaggregation-epp.$NS.svc:80/v1/completions" \
  -H 'Content-Type: application/json' -d '{"model":"Qwen/Qwen3-0.6B","prompt":"The capital of France is","max_tokens":16}' 2>&1)
sleep 5
p1=$(metric "$pp" modelserver 8000 'vllm:prompt_tokens_total'); d1=$(metric "$dp" modelserver 8200 'vllm:generation_tokens_total')
log "T12 request -> ${resp:0:300}"
log "T12 counters: prefill prompt_tokens $p0 -> $p1; decode generation_tokens $d0 -> $d1"
if echo "$resp" | grep -q '"choices"' && python3 -c "import sys; sys.exit(0 if float('${p1:-0}')>float('${p0:-0}') and float('${d1:-0}')>float('${d0:-0}') else 1)"; then
  result T12a PASS "P/D request served (prefill and decode counters moved)"
else
  result T12a FAIL "P/D functional check (see counters / response); safety part continues"
fi

# T12b RDMA check: a long prompt (~4k tokens, ~0.45 GB of KV for Qwen3-0.6B) so the transfer rate means something.
oc -n "$NS" exec "$pp" -c modelserver -- python3 -c "
import json, urllib.request as u
body = json.dumps({'model': 'Qwen/Qwen3-0.6B', 'prompt': ' '.join(['alpha beta gamma delta'] * 1000), 'max_tokens': 4}).encode()
r = u.urlopen(u.Request('http://pd-disaggregation-epp.$NS.svc:80/v1/completions', body, {'Content-Type': 'application/json'}), timeout=120)
print(r.status)" >/dev/null 2>&1
sleep 12   # vLLM logs KV transfer metrics every ~10 s
dlog=$(oc -n "$NS" logs "$dp" -c modelserver)
ucx=$(echo "$dlog" | grep -E -o '(rc|dc|ud)_(mlx5|verbs)|tcp|cuda_ipc|sysv|posix' | sort | uniq -c | tr '\n' ' ')
kvl=$(echo "$dlog" | grep "KV Transfer metrics" | tail -1)
rate=$(echo "$kvl" | grep -o 'Throughput (MB/s)=[0-9.]*' | cut -d= -f2)
log "T12b UCX transports in decode log: $ucx"
log "T12b last KV transfer line: ${kvl:0:400}"
if echo "$ucx" | grep -qE '(rc|dc)_(mlx5|verbs)' && python3 -c "import sys; sys.exit(0 if float('${rate:-0}') > 2000 else 1)"; then
  result T12b PASS "RDMA transport in use, ${rate} MB/s"
else
  result T12b FAIL "no RDMA evidence (transports: $ucx; rate ${rate:-none} MB/s); safety part continues"
fi

log "T12 holding 2 min under lease"; sleep 120
[ "$(reps)" = "cp-eval-pd-prefill=1 cp-eval-pd-decode=1 " ] || { result T12 FAIL "dropped while lease live: $(reps)"; exit 1; }
log "T12 kill renewer"
stop_renew; tk=$(date +%s); tz=""; tg=""
while [ $(( $(date +%s) - tk )) -lt 720 ]; do
  [ -z "$tz" ] && [ "$(reps)" = "cp-eval-pd-prefill=0 cp-eval-pd-decode=0 " ] && tz=$(( $(date +%s) - tk ))
  [ -n "$tz" ] && [ -z "$(gpu_pods)" ] && { tg=$(( $(date +%s) - tk )); break; }
  sleep 10
done
why=$(for d in $FLEET; do oc -n "$NS" get deploy "$d" -o jsonpath='{.metadata.annotations.cp-eval-reaped}{" "}'; done)
if [ -n "$tg" ] && [ "$tg" -le 540 ]; then
  result T12 PASS "both scaled to 0 ${tz}s, GPU pods gone ${tg}s after renewer kill ($why)"
else
  result T12 FAIL "zero=${tz:-never} gone=${tg:-never} ($why) left=[$(gpu_pods)]"
fi
sh "$G/lease.sh" end >/dev/null
log "T12 done; GPU pods now: [$(gpu_pods)]"
