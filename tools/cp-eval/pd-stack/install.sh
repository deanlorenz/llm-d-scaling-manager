#!/bin/bash
# Install the small P/D stack into $NS (namespace-scoped objects only). GPU Deployments are created at 0 replicas.
#   NS=<ns> LLMD=<llm-d checkout> bash install.sh
# Needs the cp-eval guard already installed in $NS (tools/cp-eval/guard/install.sh).
set -euo pipefail
NS="${NS:?NS not set}"; LLMD="${LLMD:?LLMD = path to an llm-d checkout (guides/)}"
P=$(cd "$(dirname "$0")" && pwd)
CHART=oci://ghcr.io/llm-d/charts/llm-d-router-standalone; CHART_VERSION=v0
oc -n "$NS" get cronjob cp-eval-guard >/dev/null || { echo "guard not installed in $NS" >&2; exit 1; }
# Refuse anything cluster-scoped from the chart.
helm template pd-disaggregation "$CHART" --version "$CHART_VERSION" -n "$NS" \
  -f "$LLMD/guides/recipes/router/base.values.yaml" \
  -f "$LLMD/guides/pd-disaggregation/router/pd-disaggregation.values.yaml" \
  -f "$P/router-values.yaml" 2>/dev/null | grep -qE '^kind: (ClusterRole|ClusterRoleBinding|CustomResourceDefinition|Namespace)$' \
  && { echo "router chart renders cluster-scoped objects; refusing" >&2; exit 1; }
oc -n "$NS" apply -f "$P/pd-fleet.yaml"
helm upgrade --install pd-disaggregation "$CHART" --version "$CHART_VERSION" -n "$NS" \
  -f "$LLMD/guides/recipes/router/base.values.yaml" \
  -f "$LLMD/guides/pd-disaggregation/router/pd-disaggregation.values.yaml" \
  -f "$P/router-values.yaml"
oc -n "$NS" label deploy pd-disaggregation-epp cp-eval/managed=true cp-eval/part=pd-stack --overwrite
oc -n "$NS" rollout status deploy/pd-disaggregation-epp --timeout=300s
echo "P/D stack installed in $NS; GPU Deployments at 0 (scale only under a lease)."
