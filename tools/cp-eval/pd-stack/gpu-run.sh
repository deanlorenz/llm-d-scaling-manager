#!/bin/bash
# Run one command against the P/D fleet under a lease, then release the GPUs.
#   NS=<ns> FLEET=<fleet.yaml> MINUTES=<max, <= 60> [LOGDIR=<dir>] bash gpu-run.sh <run-id> <command> [args...]
# Steps: wait gate (1x1,1x1 free) -> router Ready -> apply FLEET (both Deployments must be at 0) ->
# lease start <run-id> MINUTES + renew loop -> scale both to 1 -> wait Ready (<= 1200 s) ->
# run <command> with PREFILL_POD, DECODE_POD, ROUTER_URL, MODEL exported -> scale both to 0, end lease,
# wait until no GPU pod is left (<= 300 s). Any exit or signal takes the same release path; if this
# script dies hard, the guard reaps the fleet within about 8 min of the last renewal.
# The command's wall time counts against MINUTES: the lease deadline is hard (guard enforced).
set -u
NS="${NS:?NS not set}"; FLEET="${FLEET:?FLEET not set}"; MINUTES="${MINUTES:-60}"; export NS
RUN="${1:?run id}"; shift
[ "$MINUTES" -le 60 ] || { echo "MINUTES > 60 (tooling cluster: 1-hour runs)" >&2; exit 2; }
P=$(cd "$(dirname "$0")" && pwd); G="$P/../guard"
DEPS="cp-eval-pd-prefill cp-eval-pd-decode"
RENEW_PID=""
log() { echo "$(date -u +%H:%M:%S) gpu-run $*"; }
reps() { for d in $DEPS; do oc -n "$NS" get deploy "$d" -o jsonpath='{.spec.replicas}' 2>/dev/null; echo -n " "; done; }
gpu_pods() { oc -n "$NS" get pods -l cp-eval/part=pd-stack -o jsonpath='{range .items[*]}{.metadata.name}{" "}{end}'; }
release() {
  [ -n "$RENEW_PID" ] && kill -9 "$RENEW_PID" 2>/dev/null; RENEW_PID=""
  if [ -n "${LOGDIR:-}" ]; then   # keep the engine and sidecar logs: the pods go away with the fleet
    mkdir -p "$LOGDIR"
    for p in $(oc -n "$NS" get pods -l cp-eval/part=pd-stack -o name 2>/dev/null); do
      for c in modelserver routing-proxy; do oc -n "$NS" logs "$p" -c "$c" > "$LOGDIR/${p#pod/}.$c.log" 2>/dev/null || rm -f "$LOGDIR/${p#pod/}.$c.log"; done
    done
  fi
  for d in $DEPS; do oc -n "$NS" scale deploy "$d" --replicas=0 >/dev/null 2>&1; done
  sh "$G/lease.sh" end >/dev/null 2>&1
  t=$(date +%s); while [ -n "$(gpu_pods)" ] && [ $(( $(date +%s) - t )) -lt 300 ]; do sleep 10; done
  log "released; GPU pods left: [$(gpu_pods)]"
}
trap release EXIT
trap 'exit 130' INT TERM HUP

[ "$(reps)" = "0 0 " ] || { log "FAIL fleet not at 0: $(reps)"; trap - EXIT; exit 1; }
g=$(python3 -I "$G/free-gpus.py" 1x1,1x1); rc=$?
[ $rc = 0 ] || { log "FAIL wait gate rc=$rc ($g)"; trap - EXIT; exit 1; }
log "gate OK: $g"
oc -n "$NS" get deploy pd-disaggregation-epp -o jsonpath='{.status.readyReplicas}' | grep -q 1 \
  || { log "FAIL router not ready"; trap - EXIT; exit 1; }
oc -n "$NS" apply -f "$FLEET" >/dev/null || { log "FAIL apply $FLEET"; trap - EXIT; exit 1; }
[ "$(reps)" = "0 0 " ] || { log "FAIL fleet not at 0 after apply: $(reps)"; exit 1; }
sh "$G/lease.sh" start "$RUN" "$MINUTES" >/dev/null || { log "FAIL lease exists"; trap - EXIT; exit 1; }
sh "$G/lease.sh" renew-loop 60 >/dev/null 2>&1 & RENEW_PID=$!
for d in $DEPS; do oc -n "$NS" scale deploy "$d" --replicas=1 >/dev/null; done
t0=$(date +%s); ready=0
while [ $(( $(date +%s) - t0 )) -lt 1200 ]; do
  a=$(oc -n "$NS" get deploy cp-eval-pd-prefill -o jsonpath='{.status.readyReplicas}')
  b=$(oc -n "$NS" get deploy cp-eval-pd-decode -o jsonpath='{.status.readyReplicas}')
  [ "$a" = 1 ] && [ "$b" = 1 ] && { ready=1; break; }
  rs=$(oc -n "$NS" get pods -l cp-eval/part=pd-stack -o jsonpath='{range .items[*]}{range .status.containerStatuses[*]}{.restartCount}{" "}{end}{end}')
  for r in $rs; do [ "$r" -ge 2 ] && { log "FAIL a container restarted $r times (crash loop): $(oc -n "$NS" get pods -l cp-eval/part=pd-stack --no-headers)"
    for p in $(oc -n "$NS" get pods -l cp-eval/part=pd-stack -o name); do oc -n "$NS" logs "$p" -c modelserver --previous 2>/dev/null | grep -iE "error|exception" | tail -3; done; exit 1; }; done
  sleep 15
done
[ $ready = 1 ] || { log "FAIL not Ready in 1200 s: $(oc -n "$NS" get pods -l cp-eval/part=pd-stack --no-headers)"; exit 1; }
PREFILL_POD=$(oc -n "$NS" get pods -l app=cp-eval-pd-prefill -o jsonpath='{.items[0].metadata.name}')
DECODE_POD=$(oc -n "$NS" get pods -l app=cp-eval-pd-decode -o jsonpath='{.items[0].metadata.name}')
MODEL=$(oc -n "$NS" get deploy cp-eval-pd-decode -o jsonpath='{.spec.template.spec.containers[?(@.name=="modelserver")].args}' \
  | python3 -I -c "import json,sys; a=json.load(sys.stdin); print(a[a.index('--model')+1] if '--model' in a else a[0])" 2>/dev/null)
ROUTER_URL="http://pd-disaggregation-epp.$NS.svc:80"
export PREFILL_POD DECODE_POD MODEL ROUTER_URL
log "placement (actual): prefill $(oc -n "$NS" get pod "$PREFILL_POD" -o jsonpath='{.spec.nodeName}') decode $(oc -n "$NS" get pod "$DECODE_POD" -o jsonpath='{.spec.nodeName}')"
log "Ready after $(( $(date +%s) - t0 )) s: prefill=$PREFILL_POD decode=$DECODE_POD model=$MODEL; lease deadline in $MINUTES min"
"$@"; rc=$?
log "command exit $rc"
exit $rc
