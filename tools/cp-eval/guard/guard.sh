#!/bin/sh
# cp-eval GPU guard. Runs in-cluster every minute (CronJob). Namespace-scoped only.
# Scales every Deployment labelled cp-eval/gpu=true to 0 when the run Lease is
# missing, expired, or past its hard deadline. Never touches unlabelled objects.
set -eu
NS="${NS:?NS not set}"
LEASE="${LEASE:-cp-eval-run}"
SEL="cp-eval/gpu=true"
now=$(date -u +%s)
ts=$(date -u +%Y-%m-%dT%H:%M:%SZ)

fleet=$(oc -n "$NS" get deploy -l "$SEL" \
  -o jsonpath='{range .items[?(@.spec.replicas>0)]}{.metadata.name}{" "}{end}')
if [ -z "$fleet" ]; then
  echo "$ts idle (no $SEL deployment above 0)"
  exit 0
fi

reason=""
if ! oc -n "$NS" get lease "$LEASE" >/dev/null 2>&1; then
  reason="no-lease"
else
  renew=$(oc -n "$NS" get lease "$LEASE" -o jsonpath='{.spec.renewTime}')
  dur=$(oc -n "$NS" get lease "$LEASE" -o jsonpath='{.spec.leaseDurationSeconds}')
  hd=$(oc -n "$NS" get lease "$LEASE" -o jsonpath='{.metadata.annotations.cp-eval-hard-deadline}')
  holder=$(oc -n "$NS" get lease "$LEASE" -o jsonpath='{.spec.holderIdentity}')
  if [ -z "$renew" ] || [ -z "$dur" ] || [ -z "$hd" ]; then
    reason="lease-incomplete"
  else
    renew_s=$(date -u -d "$renew" +%s)
    hd_s=$(date -u -d "$hd" +%s)
    if [ "$now" -gt $((renew_s + dur)) ]; then
      reason="lease-expired"
    elif [ "$now" -gt "$hd_s" ]; then
      reason="hard-deadline"
    else
      echo "$ts ok: run=$holder renewed=$renew deadline=$hd fleet=[$fleet]"
      exit 0
    fi
  fi
fi

rc=0
for d in $fleet; do
  if oc -n "$NS" scale deploy "$d" --replicas=0 >/dev/null; then
    oc -n "$NS" annotate deploy "$d" --overwrite "cp-eval-reaped=$reason@$ts" >/dev/null || true
    echo "$ts REAPED $reason deploy/$d"
  else
    echo "$ts FAILED to scale deploy/$d ($reason)"; rc=1
  fi
done
exit $rc
