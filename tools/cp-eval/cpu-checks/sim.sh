#!/bin/bash
# (Re)deploy the CPU-only simulated vLLM server (llm-d-inference-sim) with the given simulator flags.
#   NS=<ns> bash sim.sh --max-num-seqs=4 --time-to-first-token=500ms ...
# A redeploy restarts the simulator (fresh queues and counters). Service: http://cp-eval-sim.$NS.svc:8000
set -euo pipefail
NS="${NS:?NS not set}"
ARGS=""
for a in "$@"; do ARGS="$ARGS            - \"$a\"
"; done
oc -n "$NS" apply -f - <<EOF
apiVersion: apps/v1
kind: Deployment
metadata:
  name: cp-eval-sim
  labels: {cp-eval/managed: "true", cp-eval/part: sim}
spec:
  replicas: 1
  strategy: {type: Recreate}
  selector: {matchLabels: {app: cp-eval-sim}}
  template:
    metadata:
      labels: {app: cp-eval-sim, cp-eval/managed: "true", cp-eval/part: sim}
      annotations: {prometheus.io/scrape: "true", prometheus.io/port: "8000", cp-eval/args-hash: "$(echo "$*" | sha1sum | cut -c1-12)"}
    spec:
      containers:
        - name: sim
          image: ghcr.io/llm-d/llm-d-inference-sim@sha256:d7d53cae99338eee030d79dd511ad1874916e0700d14b9860c39c7dfe7c7f617   # v1.1.0
          args:
            - "--model=Qwen/Qwen3-0.6B"
            - "--port=8000"
$ARGS
          env:   # the simulator's KV cache needs POD_IP
            - name: POD_IP
              valueFrom: {fieldRef: {fieldPath: status.podIP}}
            - name: POD_NAME
              valueFrom: {fieldRef: {fieldPath: metadata.name}}
          ports: [{containerPort: 8000, name: http}]
          readinessProbe: {httpGet: {path: /health, port: http}, periodSeconds: 2}
          resources:
            requests: {cpu: "4", memory: 2Gi}
            limits: {cpu: "8", memory: 8Gi}
---
apiVersion: v1
kind: Service
metadata:
  name: cp-eval-sim
  labels: {cp-eval/managed: "true", cp-eval/part: sim}
spec:
  selector: {app: cp-eval-sim}
  ports: [{name: http, port: 8000, targetPort: http}]
EOF
oc -n "$NS" rollout status deploy/cp-eval-sim --timeout=300s
