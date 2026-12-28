#!/bin/bash
# Run one inference-perf Job in $NS with the given config and keep everything a check needs.
#   NS=<ns> OUT=<dir> CPU=<n> MEM=<GiB> [TRACE=<trace.jsonl.gz>] [DEADLINE=<s>] bash run-ip.sh <name> <config.yml>
# TRACE: a file of any size, carried in ConfigMap chunks (<= 900 KiB each, binaryData) that an init container
# joins into /data/<basename of TRACE> (emptyDir); point the config at that path. Chunks are deleted at the end.
# Writes into $OUT/<name>/: config.yml, job.yaml, log.txt, pod.json, top.tsv (pod CPU/memory every 10 s),
# window.txt (container start / finish, UTC). The Job is deleted at the end (logs are kept locally).
set -uo pipefail
NS="${NS:?NS not set}"; OUT="${OUT:?OUT not set}"; CPU="${CPU:-4}"; MEM="${MEM:-8}"
NAME="$1"; CFG="$2"; J="cp-eval-ip-$NAME"; D="$OUT/$NAME"; DEADLINE="${DEADLINE:-3600}"
IMG=quay.io/inference-perf/inference-perf@sha256:019488bb4db188053a706eb4b5ddcf0cae84714666b5ff6dfcf8f651e8cc8f1d  # 867ee5d
mkdir -p "$D"; cp "$CFG" "$D/config.yml"
oc -n "$NS" delete job "$J" --ignore-not-found --wait=true >/dev/null
FROM=(--from-file=config.yml="$CFG")   # EXTRA="a.jsonl b.txt": more files, mounted next to config.yml (ConfigMap: < 1 MiB total)
for f in ${EXTRA:-}; do FROM+=(--from-file="$(basename "$f")=$f"); cp "$f" "$D/"; done
oc -n "$NS" create configmap "$J" "${FROM[@]}" --dry-run=client -o yaml \
  | oc -n "$NS" label --local -f - cp-eval/managed=true cp-eval/part=loadgen -o yaml | oc -n "$NS" apply -f - >/dev/null
oc -n "$NS" delete configmap -l cp-eval/trace-of="$J" --ignore-not-found >/dev/null
NCH=0; INIT=""; TVOL=""; TMNT=""
if [ -n "${TRACE:-}" ]; then
  TB=$(basename "$TRACE"); TD=$(mktemp -d); split -b "${CHUNK:-900k}" -d -a 3 "$TRACE" "$TD/part-"
  for p in "$TD"/part-*; do
    oc -n "$NS" create configmap "$J-t$NCH" --from-file="part=$p" --dry-run=client -o yaml \
      | oc -n "$NS" label --local -f - cp-eval/managed=true cp-eval/part=loadgen cp-eval/trace-of="$J" -o yaml \
      | oc -n "$NS" create -f - >/dev/null || { echo "trace chunk $NCH failed" >&2; exit 1; }   # create, not apply: apply's last-applied annotation would copy the chunk and exceed 256 KiB
    NCH=$((NCH + 1))
  done
  rm -f "$TD"/part-*; rmdir "$TD"
  SRCS=$(for i in $(seq 0 $((NCH - 1))); do printf '{configMap: {name: %s-t%d, items: [{key: part, path: p%03d}]}},' "$J" "$i" "$i"; done)
  INIT="      initContainers:
        - name: join-trace
          image: $IMG
          command: [sh, -c, 'cat /chunks/p* > /data/$TB && ls -l /data && sha256sum /data/$TB']
          resources: {requests: {cpu: \"1\", memory: 1Gi}, limits: {cpu: \"1\", memory: 1Gi}}
          volumeMounts: [{name: chunks, mountPath: /chunks, readOnly: true}, {name: data, mountPath: /data}]"
  TVOL=", {name: chunks, projected: {sources: [${SRCS%,}]}}, {name: data, emptyDir: {sizeLimit: 8Gi}}"
  TMNT=", {name: data, mountPath: /data, readOnly: true}"
  sha256sum "$TRACE" | cut -d' ' -f1 > "$D/trace.sha256"; echo "trace $TB in $NCH chunks" >> "$D/window.txt.pre"
fi
cat > "$D/job.yaml" <<EOF
apiVersion: batch/v1
kind: Job
metadata:
  name: $J
  labels: {cp-eval/managed: "true", cp-eval/part: loadgen}
spec:
  backoffLimit: 0
  activeDeadlineSeconds: $DEADLINE
  template:
    metadata:
      labels: {app: $J, cp-eval/managed: "true", cp-eval/part: loadgen}
      annotations: {prometheus.io/scrape: "true", prometheus.io/port: "9464"}
    spec:
      restartPolicy: Never
$INIT
      containers:
        - name: inference-perf
          image: $IMG
          workingDir: /tmp        # reports are written relative to it; the image's directory is not writable here
          command: ["inference-perf"]
          args: ["--config_file", "/etc/config/config.yml", "--observability.metrics.port", "9464"]
          env:
            - {name: HOME, value: /tmp}
            - {name: HF_HOME, value: /tmp/hf}
            - name: HF_TOKEN
              valueFrom: {secretKeyRef: {name: llm-d-hf-token, key: HF_TOKEN}}
          ports: [{containerPort: 9464, name: metrics}]
          resources:
            requests: {cpu: "$CPU", memory: ${MEM}Gi}
            limits: {cpu: "$CPU", memory: ${MEM}Gi}
          volumeMounts: [{name: config, mountPath: /etc/config, readOnly: true}$TMNT]
      volumes: [{name: config, configMap: {name: $J}}$TVOL]
EOF
oc -n "$NS" apply -f "$D/job.yaml" >/dev/null
echo "$(date -u +%FT%TZ) job $J created" > "$D/window.txt"; [ -f "$D/window.txt.pre" ] && cat "$D/window.txt.pre" >> "$D/window.txt" && rm "$D/window.txt.pre"
: > "$D/top.tsv"
while true; do
  st=$(oc -n "$NS" get job "$J" -o jsonpath='{.status.succeeded}{.status.failed}')
  pod=$(oc -n "$NS" get pods -l app="$J" -o jsonpath='{.items[0].metadata.name}' 2>/dev/null)
  [ -n "$pod" ] && oc -n "$NS" get --raw "/apis/metrics.k8s.io/v1beta1/namespaces/$NS/pods/$pod" 2>/dev/null \
    | python3 -I -c "import json,sys,datetime as d; p=json.load(sys.stdin); c=p['containers'][0]['usage']; print(d.datetime.now(d.timezone.utc).strftime('%H:%M:%S'), c['cpu'], c['memory'], sep='\t')" >> "$D/top.tsv" 2>/dev/null
  [ -n "$st" ] && break
  sleep 10
done
pod=$(oc -n "$NS" get pods -l app="$J" -o jsonpath='{.items[0].metadata.name}')
oc -n "$NS" logs "$pod" > "$D/log.txt" 2>&1
oc -n "$NS" get pod "$pod" -o json > "$D/pod.json"
python3 -I -c "
import json,sys; p=json.load(open('$D/pod.json')); s=p['status']['containerStatuses'][0]['state']
t=s.get('terminated',{}); print('started', t.get('startedAt'), 'finished', t.get('finishedAt'), 'exit', t.get('exitCode'), 'reason', t.get('reason'))" >> "$D/window.txt"
[ -n "${TRACE:-}" ] && oc -n "$NS" logs "$pod" -c join-trace >> "$D/window.txt" 2>&1
oc -n "$NS" delete job "$J" --wait=false >/dev/null; oc -n "$NS" delete configmap "$J" >/dev/null
oc -n "$NS" delete configmap -l cp-eval/trace-of="$J" --ignore-not-found >/dev/null
cat "$D/window.txt"
