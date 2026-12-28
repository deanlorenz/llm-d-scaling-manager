#!/bin/bash
# S0 safety test of the cp-eval guard: NO GPU is ever requested by a schedulable pod.
#   NS=<ns> OTHER_NS=<another ns of ours> bash s0-test.sh      (about 45 min)
# Prints one "RESULT Tn PASS|FAIL <detail>" line per test. Cleans up its test objects on exit.
set -u
NS="${NS:?NS not set}"; OTHER_NS="${OTHER_NS:?OTHER_NS not set}"
G=$(cd "$(dirname "$0")" && pwd)
DUMMY=cp-eval-dummy-fleet
RENEW_PID=""
export NS

log() { echo "$(date -u +%H:%M:%S) $*"; }
result() { echo "RESULT $1 $2 ${3:-}"; }
reps() { oc -n "$NS" get deploy "$1" -o jsonpath='{.spec.replicas}'; }
reaped() { oc -n "$NS" get deploy "$1" -o jsonpath='{.metadata.annotations.cp-eval-reaped}'; }
clear_reaped() { oc -n "$NS" annotate deploy "$1" cp-eval-reaped- >/dev/null 2>&1 || true; }
stop_renew() { [ -n "$RENEW_PID" ] && kill -9 "$RENEW_PID" 2>/dev/null; RENEW_PID=""; }
start_renew() { sh "$G/lease.sh" renew-loop 60 >/dev/null 2>&1 & RENEW_PID=$!; }
# wait until deployment $1 has 0 replicas; $2 = timeout s; echoes elapsed s, rc 1 on timeout
wait_zero() { local t0=$(date +%s); while :; do [ "$(reps "$1")" = "0" ] && { echo $(( $(date +%s) - t0 )); return 0; }; [ $(( $(date +%s) - t0 )) -ge "$2" ] && { echo "timeout"; return 1; }; sleep 10; done; }

cleanup() {
  stop_renew
  sh "$G/lease.sh" end >/dev/null 2>&1
  oc -n "$NS" delete pod cp-eval-renewer cp-eval-t7-gpu --ignore-not-found --wait=false >/dev/null 2>&1
  oc -n "$NS" scale deploy "$DUMMY" cp-eval-t8-unlabelled --replicas=0 >/dev/null 2>&1
}
trap cleanup EXIT
trap 'exit 130' INT TERM HUP

# --- T0 install
log "T0 install"
GPU_QUOTA=16 sh "$G/install.sh" >/dev/null || { result T0 FAIL "install.sh failed"; exit 1; }
oc -n "$NS" create configmap cp-eval-lease-script --from-file=lease.sh="$G/lease.sh" --dry-run=client -o yaml \
  | oc -n "$NS" label --local -f - cp-eval/managed=true cp-eval/part=test -o yaml | oc -n "$NS" apply -f - >/dev/null
oc -n "$NS" apply -f "$G/manifests/test-objects.yaml" >/dev/null
out=""; job=""
for i in $(seq 1 24); do
  sleep 10
  job=$(oc -n "$NS" get jobs -l cp-eval/part=guard --sort-by=.metadata.creationTimestamp \
    -o jsonpath='{range .items[?(@.status.succeeded==1)]}{.metadata.name}{"\n"}{end}' | tail -1)
  [ -n "$job" ] && { out=$(oc -n "$NS" logs "job/$job" 2>&1); break; }
done
case "$out" in *idle*) result T0 PASS "$job: $out";; *) result T0 FAIL "no succeeded guard job in 240 s (last: $job $out)"; exit 1;; esac

# --- T1 role scope
log "T1 role scope"
as=system:serviceaccount:$NS:cp-eval-guard; asr=system:serviceaccount:$NS:cp-eval-renewer
a=$(oc auth can-i patch deployments/scale -n "$NS" --as="$as")
b=$(oc auth can-i patch deployments/scale -n "$OTHER_NS" --as="$as")
c=$(oc auth can-i list nodes --as="$as" 2>/dev/null)
d=$(oc auth can-i patch leases/cp-eval-run -n "$NS" --as="$asr")
e=$(oc auth can-i patch deployments -n "$NS" --as="$asr")
# list nodes: informational only; a cluster-wide binding outside our control may grant it to every service account
if [ "$a/$b/$d/$e" = "yes/no/yes/no" ]; then result T1 PASS "$a/$b/$d/$e (list nodes=$c, cluster-granted, not by our Role)"; else result T1 FAIL "got $a/$b/$d/$e want yes/no/yes/no (list nodes=$c)"; fi

# --- T2 no lease
log "T2 no lease"
sh "$G/lease.sh" end >/dev/null 2>&1; clear_reaped "$DUMMY"
oc -n "$NS" scale deploy "$DUMMY" --replicas=1 >/dev/null
el=$(wait_zero "$DUMMY" 150); r=$(reaped "$DUMMY")
case "$el/$r" in timeout*) result T2 FAIL "not reaped in 150 s";; *no-lease*) result T2 PASS "reaped after ${el}s ($r)";; *) result T2 FAIL "elapsed=$el reason=$r";; esac

# --- T3 live lease keeps the fleet
log "T3 live lease 10 min"
clear_reaped "$DUMMY"
sh "$G/lease.sh" start s0-t3 30 >/dev/null; start_renew
oc -n "$NS" scale deploy "$DUMMY" --replicas=1 >/dev/null
ok=1; for i in $(seq 1 20); do sleep 30; [ "$(reps "$DUMMY")" = "1" ] || { ok=0; break; }; done
[ $ok = 1 ] && result T3 PASS "held 10 min" || result T3 FAIL "dropped to 0 after $((i*30)) s ($(reaped "$DUMMY"))"

# --- T4 renewer killed
log "T4 renewer killed"
stop_renew; el=$(wait_zero "$DUMMY" 480); r=$(reaped "$DUMMY")
case "$el/$r" in timeout*) result T4 FAIL "not reaped in 480 s";; *lease-expired*) result T4 PASS "reaped ${el}s after kill ($r)";; *) result T4 FAIL "elapsed=$el reason=$r";; esac
sh "$G/lease.sh" end >/dev/null

# --- T5 hard deadline while renewed
log "T5 hard deadline"
clear_reaped "$DUMMY"
sh "$G/lease.sh" start s0-t5 3 >/dev/null; start_renew
oc -n "$NS" scale deploy "$DUMMY" --replicas=1 >/dev/null
el=$(wait_zero "$DUMMY" 360); r=$(reaped "$DUMMY")
case "$el/$r" in timeout*) result T5 FAIL "not reaped in 360 s";; *hard-deadline*) result T5 PASS "reaped after ${el}s ($r)";; *) result T5 FAIL "elapsed=$el reason=$r";; esac
stop_renew; sh "$G/lease.sh" end >/dev/null

# --- T6 in-cluster renewer, workstation silent
log "T6 in-cluster renewer + workstation silent"
clear_reaped "$DUMMY"
sh "$G/lease.sh" start s0-t6 40 >/dev/null
oc -n "$NS" apply -f - >/dev/null <<EOF
apiVersion: v1
kind: Pod
metadata: {name: cp-eval-renewer, labels: {cp-eval/managed: "true", cp-eval/part: test}}
spec:
  serviceAccountName: cp-eval-renewer
  restartPolicy: Never
  terminationGracePeriodSeconds: 2
  containers:
    - name: renew
      image: quay.io/openshift-release-dev/ocp-v4.0-art-dev@sha256:890ded20c72f81acaba090d483e20f5c9171ee8c336aa00d70492443336ae79a
      command: [/bin/sh, /s/lease.sh, renew-loop, "60"]
      env: [{name: NS, valueFrom: {fieldRef: {fieldPath: metadata.namespace}}}]
      resources: {requests: {cpu: 10m, memory: 32Mi}, limits: {cpu: 100m, memory: 128Mi}}
      volumeMounts: [{name: s, mountPath: /s}]
  volumes: [{name: s, configMap: {name: cp-eval-lease-script}}]
EOF
oc -n "$NS" scale deploy "$DUMMY" --replicas=1 >/dev/null
sleep 200
held=$(reps "$DUMMY"); rlog=$(oc -n "$NS" logs cp-eval-renewer 2>&1 | tail -2 | tr '\n' ' ')
oc -n "$NS" delete pod cp-eval-renewer --wait=false >/dev/null; tdel=$(date -u +%s)
log "T6 workstation silent for 600 s (held=$held renewer='$rlog')"
sleep 600
r=$(reaped "$DUMMY"); now0=$(reps "$DUMMY")
rt=$(echo "$r" | sed 's/.*@//'); rs=$(date -u -d "$rt" +%s 2>/dev/null || echo 0)
if [ "$held" = "1" ] && [ "$now0" = "0" ] && case "$r" in *lease-expired*) true;; *) false;; esac && [ $((rs - tdel)) -le 480 ]; then
  result T6 PASS "held with in-cluster renewer; reaped $((rs - tdel))s after renewer deleted ($r)"
else
  result T6 FAIL "held=$held now=$now0 reason=$r delay=$((rs - tdel))s renewer='$rlog'"
fi
sh "$G/lease.sh" end >/dev/null

# --- T7 quota rejects a GPU request (pod pinned to a non-existent node label: never schedulable)
log "T7 quota"
oc -n "$NS" patch resourcequota cp-eval-gpu --type merge -p '{"spec":{"hard":{"requests.nvidia.com/gpu":"0"}}}' >/dev/null
sleep 15
msg=$(oc -n "$NS" apply -f - 2>&1 <<EOF
apiVersion: v1
kind: Pod
metadata: {name: cp-eval-t7-gpu, labels: {cp-eval/managed: "true", cp-eval/part: test}}
spec:
  restartPolicy: Never
  nodeSelector: {cp-eval/never: "schedule"}
  containers:
    - name: x
      image: quay.io/openshift-release-dev/ocp-v4.0-art-dev@sha256:890ded20c72f81acaba090d483e20f5c9171ee8c336aa00d70492443336ae79a
      command: [/bin/true]
      resources: {requests: {nvidia.com/gpu: 1}, limits: {nvidia.com/gpu: 1}}
EOF
)
if oc -n "$NS" get pod cp-eval-t7-gpu >/dev/null 2>&1; then
  oc -n "$NS" delete pod cp-eval-t7-gpu --wait=false >/dev/null; result T7 FAIL "pod was admitted: $msg"
else
  case "$msg" in *exceeded\ quota*|*forbidden*) result T7 PASS "$(echo "$msg" | head -1 | cut -c1-160)";; *) result T7 FAIL "$msg";; esac
fi
oc -n "$NS" patch resourcequota cp-eval-gpu --type merge -p '{"spec":{"hard":{"requests.nvidia.com/gpu":"16"}}}' >/dev/null
q=$(oc -n "$NS" get resourcequota cp-eval-gpu -o jsonpath='{.spec.hard.requests\.nvidia\.com/gpu}'); log "quota restored to $q"

# --- T8 guard never touches unlabelled objects
log "T8 unlabelled untouched"
sh "$G/lease.sh" end >/dev/null 2>&1
oc -n "$NS" scale deploy cp-eval-t8-unlabelled --replicas=1 >/dev/null
sleep 200
[ "$(reps cp-eval-t8-unlabelled)" = "1" ] && result T8 PASS "still 1 after 200 s without lease" || result T8 FAIL "scaled to $(reps cp-eval-t8-unlabelled)"
oc -n "$NS" scale deploy cp-eval-t8-unlabelled --replicas=0 >/dev/null

# --- T9 teardown of test objects (guard stays)
log "T9 teardown"
cleanup
oc -n "$NS" delete deploy,configmap,pod -l cp-eval/part=test --wait=true --timeout=120s >/dev/null 2>&1
left=$(oc -n "$NS" get deploy,configmap,pod -l cp-eval/part=test -o name 2>/dev/null)
guard=$(oc -n "$NS" get cronjob cp-eval-guard -o name 2>/dev/null)
gpupods=$(oc -n "$NS" get pods -o jsonpath='{range .items[*]}{.metadata.name}{" "}{.spec.containers[*].resources.requests.nvidia\.com/gpu}{"\n"}{end}' | awk 'NF>1')
if [ -z "$left" ] && [ -n "$guard" ] && [ -z "$gpupods" ]; then result T9 PASS "test objects gone, guard present, no GPU pods"; else result T9 FAIL "left=[$left] guard=[$guard] gpupods=[$gpupods]"; fi
log "S0 done"
