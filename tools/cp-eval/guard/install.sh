#!/bin/sh
# Install (or update) the cp-eval guard in one namespace. Namespace-scoped objects only.
#   NS=<namespace> GPU_QUOTA=16 sh install.sh
# Creates: ConfigMap cp-eval-guard-script, guard RBAC + CronJob, renewer RBAC,
# ResourceQuota cp-eval-gpu (requests.nvidia.com/gpu = GPU_QUOTA; namespace-wide!).
set -eu
NS="${NS:?NS not set}"
GPU_QUOTA="${GPU_QUOTA:?GPU_QUOTA not set}"
here=$(cd "$(dirname "$0")" && pwd)

oc -n "$NS" create configmap cp-eval-guard-script --from-file=guard.sh="$here/guard.sh" \
  --dry-run=client -o yaml | oc -n "$NS" label --local -f - cp-eval/managed=true cp-eval/part=guard -o yaml \
  | oc -n "$NS" apply -f -
oc -n "$NS" apply -f "$here/manifests/guard.yaml"
oc -n "$NS" apply -f - <<EOF
apiVersion: v1
kind: ResourceQuota
metadata:
  name: cp-eval-gpu
  labels: {cp-eval/managed: "true", cp-eval/part: guard}
spec:
  hard:
    requests.nvidia.com/gpu: "$GPU_QUOTA"
EOF
oc -n "$NS" get sa,role,rolebinding,cronjob,configmap,resourcequota -l cp-eval/part=guard
