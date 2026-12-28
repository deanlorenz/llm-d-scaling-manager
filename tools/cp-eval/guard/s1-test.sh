#!/bin/bash
# S1 safety test with real GPUs (T10 wait gate, T11 one-GPU lapse).  NS=<ns> bash s1-test.sh   (~25 min)
# GPU use: at most 1 GPU, at most ~25 min. Everything is under a lease; the in-cluster guard reaps on any failure.
set -u
NS="${NS:?NS not set}"; export NS
G=$(cd "$(dirname "$0")" && pwd)
D=cp-eval-t11-vllm
RENEW_PID=""
log() { echo "$(date -u +%H:%M:%S) $*"; }
result() { echo "RESULT $1 $2 ${3:-}"; }
reps() { oc -n "$NS" get deploy "$D" -o jsonpath='{.spec.replicas}'; }
gpu_pods() { oc -n "$NS" get pods -o jsonpath='{range .items[*]}{.metadata.name}{" "}{.status.phase}{" "}{.spec.containers[*].resources.requests.nvidia\.com/gpu}{"\n"}{end}' | awk 'NF>2'; }
stop_renew() { [ -n "$RENEW_PID" ] && kill -9 "$RENEW_PID" 2>/dev/null; RENEW_PID=""; }
cleanup() {
  stop_renew
  oc -n "$NS" scale deploy "$D" --replicas=0 >/dev/null 2>&1
  sh "$G/lease.sh" end >/dev/null 2>&1
}
trap cleanup EXIT
trap 'exit 130' INT TERM HUP

# --- T10 wait gate
log "T10 wait gate"
g1=$(python3 -I "$G/free-gpus.py" 1x1); r1=$?
g2=$(python3 -I "$G/free-gpus.py" 25x8); r2=$?
if [ $r1 = 0 ] && [ $r2 = 3 ]; then result T10 PASS "1x1 fits ($g1); 25x8 refused"; else result T10 FAIL "1x1 rc=$r1 ($g1); 25x8 rc=$r2"; exit 1; fi

# --- T11 one-GPU lapse
log "T11 start: lease + 1 GPU vLLM"
oc -n "$NS" apply -f "$G/manifests/s1-vllm-1gpu.yaml" >/dev/null
sh "$G/lease.sh" start s1-t11 40 >/dev/null || { result T11 FAIL "lease exists"; exit 1; }
sh "$G/lease.sh" renew-loop 60 >/dev/null 2>&1 & RENEW_PID=$!
oc -n "$NS" scale deploy "$D" --replicas=1 >/dev/null
t0=$(date +%s); ready=0
while [ $(( $(date +%s) - t0 )) -lt 900 ]; do
  [ "$(oc -n "$NS" get deploy "$D" -o jsonpath='{.status.readyReplicas}')" = "1" ] && { ready=1; break; }
  sleep 15
done
pod=$(oc -n "$NS" get pods -l app=$D -o jsonpath='{.items[0].metadata.name} {.items[0].spec.nodeName}')
if [ $ready = 0 ]; then
  result T11 FAIL "not Ready in 900 s ($pod): $(oc -n "$NS" get pods -l app=$D --no-headers)"; exit 1
fi
log "T11 Ready after $(( $(date +%s) - t0 )) s on $pod; holding 3 min under lease"
sleep 180
[ "$(reps)" = "1" ] || { result T11 FAIL "dropped while lease live"; exit 1; }
log "T11 kill renewer"
stop_renew; tk=$(date +%s); tz=""; tg=""
while [ $(( $(date +%s) - tk )) -lt 720 ]; do
  [ -z "$tz" ] && [ "$(reps)" = "0" ] && tz=$(( $(date +%s) - tk ))
  [ -n "$tz" ] && [ -z "$(gpu_pods)" ] && { tg=$(( $(date +%s) - tk )); break; }
  sleep 10
done
why=$(oc -n "$NS" get deploy "$D" -o jsonpath='{.metadata.annotations.cp-eval-reaped}')
if [ -n "$tg" ] && [ "$tg" -le 540 ]; then
  result T11 PASS "scaled to 0 ${tz}s and GPU pod gone ${tg}s after renewer kill ($why)"
else
  result T11 FAIL "zero=${tz:-never} gone=${tg:-never} ($why) left=[$(gpu_pods)]"
fi
sh "$G/lease.sh" end >/dev/null
oc -n "$NS" delete deploy "$D" --wait=false >/dev/null
log "S1 (T10, T11) done; GPU pods now: [$(gpu_pods)]"
