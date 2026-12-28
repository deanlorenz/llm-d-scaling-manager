#!/bin/sh
# cp-eval run lease. Usage:
#   lease.sh start <run-id> <max-minutes>   create the Lease (fails if one exists)
#   lease.sh renew-loop [period-s]          renew every period (default 60 s) until killed
#   lease.sh end                            delete the Lease (the guard then reaps any fleet)
# Needs NS. Works from a workstation (oc login) or in-cluster (service account).
set -eu
NS="${NS:?NS not set}"
LEASE="${LEASE:-cp-eval-run}"
TTL="${TTL:-300}"
micro() { date -u +%Y-%m-%dT%H:%M:%S.%6NZ; }

case "${1:-}" in
  start)
    run="${2:?run id}"; mins="${3:?max minutes}"
    deadline=$(date -u -d "+${mins} minutes" +%Y-%m-%dT%H:%M:%SZ)
    oc -n "$NS" create -f - <<EOF
apiVersion: coordination.k8s.io/v1
kind: Lease
metadata:
  name: $LEASE
  labels: {cp-eval/managed: "true"}
  annotations: {cp-eval-hard-deadline: "$deadline"}
spec:
  holderIdentity: "$run"
  leaseDurationSeconds: $TTL
  renewTime: "$(micro)"
EOF
    echo "lease $LEASE run=$run deadline=$deadline ttl=${TTL}s"
    ;;
  renew-loop)
    period="${2:-60}"
    while :; do
      oc -n "$NS" patch lease "$LEASE" --type merge \
        -p "{\"spec\":{\"renewTime\":\"$(micro)\"}}" >/dev/null \
        && echo "$(date -u +%H:%M:%S) renewed" || echo "$(date -u +%H:%M:%S) renew FAILED"
      sleep "$period"
    done
    ;;
  end)
    oc -n "$NS" delete lease "$LEASE" --ignore-not-found
    ;;
  *) echo "usage: lease.sh start <run-id> <max-minutes> | renew-loop [s] | end" >&2; exit 2 ;;
esac
