#!/bin/bash
# Query the namespace Prometheus from a workstation (through the Prometheus pod; no port-forward).
#   NS=<ns> bash prom.sh query '<promql>'
#   NS=<ns> bash prom.sh range '<promql>' <start RFC3339> <end RFC3339> [step=5s]
#   NS=<ns> bash prom.sh targets
set -euo pipefail
NS="${NS:?NS not set}"
P=$(oc -n "$NS" get pods -l app=cp-eval-prometheus -o jsonpath='{.items[0].metadata.name}')
enc() { python3 -I -c 'import sys,urllib.parse as u; print(u.quote(sys.argv[1], safe=""))' "$1"; }
case "$1" in
  query)   oc -n "$NS" exec "$P" -- wget -qO- "http://localhost:9090/api/v1/query?query=$(enc "$2")" ;;
  range)   oc -n "$NS" exec "$P" -- wget -qO- "http://localhost:9090/api/v1/query_range?query=$(enc "$2")&start=$3&end=$4&step=${5:-5s}" ;;
  targets) oc -n "$NS" exec "$P" -- wget -qO- "http://localhost:9090/api/v1/targets?state=active" ;;
  *) echo "usage: prom.sh query|range|targets ..." >&2; exit 2 ;;
esac
