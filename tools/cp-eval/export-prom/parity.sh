#!/usr/bin/env bash
# Parity test for export-prom against the old path (converter -> promtool ->
# Prometheus 2.54.1). Three modes:
#
#   parity.sh sweep <export-dir> <tsdb-dir> <prometheus-bin> <cp-bin> <out-dir> \
#                   <reference-capture.jsonl.gz> <reference-recording.jsonl.gz> \
#                   [--lookback 240s] [--shim-bin <export-prom>]
#     Starts Prometheus 2.54.1 on the kept TSDB and the shim on the export,
#     runs the reference CP capture against the shim, replays every logged
#     request against both servers, compares parsed JSON results, then compares
#     the capture and `generate` output with the reference files.
#
#   parity.sh subset24h <export-dir> <converter.py> <promtool-bin> \
#                       <prometheus-bin> <cp-bin> <out-dir> <metrics-csv> \
#                       [--lookback 240s] [--shim-bin <export-prom>] \
#                       [--max-om-bytes N] [--chunks N]
#     Builds the old path for a few metrics over all chunks (or the first N
#     chunks), projecting the .om size first, then replays the fixed queries
#     for the chosen metrics against both servers.
#
#   parity.sh zip-parity <export-dir> <zip-file> <requests.jsonl> <out-dir> \
#                        [--lookback 240s] [--shim-bin <export-prom>]
#     Starts the shim on the export directory and on the packed zip archive
#     and replays logged CP requests against both (answers must be identical).
#
# Only the processes this script starts are stopped (trap). The shim is
# started WITHOUT --lookback; the script asserts its printed lookback equals
# the old server's --query.lookback-delta value before comparing.
set -euo pipefail

usage() {
  sed -n '2,29p' "$0" | sed 's/^# \{0,1\}//'
}

die() { printf 'parity: ERROR: %s\n' "$*" >&2; exit 2; }
log() { printf 'parity: %s\n' "$*" >&2; }

MODE="${1:-}"
[ -n "$MODE" ] || { usage; exit 2; }
shift

LOOKBACK="240s"
SHIM_BIN="${EXPORT_PROM_BIN:-}"
MAX_OM_BYTES="${MAX_OM_BYTES:-0}"
OLD_PORT="${OLD_PORT:-9091}"
SHIM_PORT="${SHIM_PORT:-9092}"
SUB_PORT="${SUB_PORT:-9093}"
ZIP_PORT="${ZIP_PORT:-9093}"
CHUNKS="${CHUNKS:-0}"

POS=()
while [ $# -gt 0 ]; do
  case "$1" in
    --lookback) LOOKBACK="$2"; shift 2 ;;
    --shim-bin) SHIM_BIN="$2"; shift 2 ;;
    --max-om-bytes) MAX_OM_BYTES="$2"; shift 2 ;;
    --chunks) CHUNKS="$2"; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) POS+=("$1"); shift ;;
  esac
done

PIDS=()
cleanup() {
  local pid
  for pid in ${PIDS[@]+"${PIDS[@]}"}; do
    if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then
      kill "$pid" 2>/dev/null || true
      wait "$pid" 2>/dev/null || true
    fi
  done
}
trap cleanup EXIT

wait_tcp() { # host port timeout_s
  python3 -I - "$1" "$2" "${3:-120}" <<'PY'
import socket, sys, time
host, port, timeout = sys.argv[1], int(sys.argv[2]), float(sys.argv[3])
deadline = time.time() + timeout
while time.time() < deadline:
    try:
        with socket.create_connection((host, port), timeout=1):
            sys.exit(0)
    except OSError:
        time.sleep(0.2)
sys.exit(1)
PY
}

duration_seconds() { # "240s" | "4m" | "240" -> seconds integer
  python3 -I - "$1" <<'PY'
import sys, re
s = sys.argv[1].strip()
if re.fullmatch(r"[0-9]+", s):
    print(int(s)); sys.exit(0)
total = 0
for num, unit in re.findall(r"([0-9]+)([smhd])", s):
    total += int(num) * {"s": 1, "m": 60, "h": 3600, "d": 86400}[unit]
print(total)
PY
}

resolve_shim() {
  if [ -z "$SHIM_BIN" ]; then
    local script_dir
    script_dir=$(cd "$(dirname "$0")" && pwd)
    SHIM_BIN="$OUT_DIR/export-prom"
    ( cd "$script_dir" && go build -o "$SHIM_BIN" . )
    log "built shim at $SHIM_BIN"
  fi
  [ -x "$SHIM_BIN" ] || die "shim binary not executable: $SHIM_BIN"
}

read_window() { # export_dir: read keys as data, never source
  local e=$1 k v
  [ -f "$e/window.txt" ] || die "missing $e/window.txt"
  while IFS='=' read -r k v || [ -n "$k" ]; do
    v=${v%$'\r'}
    case "$k" in
      NAMESPACE|CAPTURE_FROM|TO|ENGINE|DECODE_ARGS|PREFILL_ARGS) printf -v "$k" '%s' "$v" ;;
    esac
  done < "$e/window.txt"
  for k in NAMESPACE CAPTURE_FROM TO ENGINE DECODE_ARGS PREFILL_ARGS; do
    [ -n "${!k:-}" ] || die "window.txt has no $k"
  done
}

start_prometheus() { # port tsdb_dir log_file
  local port=$1 tsdb=$2 logfile=$3
  "$PROM_BIN" --config.file="$OUT_DIR/empty.yml" --storage.tsdb.path="$tsdb" \
    --storage.tsdb.retention.time=10y --query.lookback-delta="$LOOKBACK" \
    --web.listen-address="127.0.0.1:$port" >"$logfile" 2>&1 &
  PIDS+=("$!")
  wait_tcp 127.0.0.1 "$port" 180 || { cat "$logfile" >&2; die "Prometheus on port $port did not start"; }
}

start_shim_port() { # port source log_file queries_file
  local port=$1 src=$2 logfile=$3 queries=$4
  rm -f "$queries"
  "$SHIM_BIN" --dir "$src" --listen "127.0.0.1:$port" \
    --log-queries "$queries" >"$logfile" 2>&1 &
  PIDS+=("$!")
  wait_tcp 127.0.0.1 "$port" 180 || { cat "$logfile" >&2; die "shim on port $port did not start"; }
}

start_shim() { # export_dir log_file
  start_shim_port "$SHIM_PORT" "$1" "$2" "$OUT_DIR/shim-queries.jsonl"
}

assert_lookback() { # shim_log
  local logfile=$1 secs
  secs=$(duration_seconds "$LOOKBACK")
  if ! grep -q "export-prom: lookback ${secs}s" "$logfile"; then
    cat "$logfile" >&2
    die "shim lookback does not equal the old server's --query.lookback-delta $LOOKBACK (${secs}s)"
  fi
  log "shim lookback equals old server flag ($LOOKBACK)"
}

replay_compare() { # mode old_port shim_port arg [start end step]
  python3 -I - "$@" <<'PY'
import decimal, json, math, struct, sys, urllib.error, urllib.parse, urllib.request

mode, old_port, shim_port, arg = sys.argv[1], int(sys.argv[2]), int(sys.argv[3]), sys.argv[4]
D = decimal.Decimal

if mode == "log":
    reqs = []
    with open(arg, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            l = json.loads(line)
            fields = {k: l[k] for k in ("query", "start", "end", "step", "time") if l.get(k) not in (None, "")}
            reqs.append((l["endpoint"], fields))
else:
    start, end, step = sys.argv[5], sys.argv[6], sys.argv[7]
    reqs = []
    with open(arg, encoding="utf-8") as f:
        for line in f:
            q = line.strip()
            if not q or q.startswith("#"):
                continue
            reqs.append(("/api/v1/query_range", {"query": q, "start": start, "end": end, "step": step}))


def post(port, endpoint, fields):
    data = urllib.parse.urlencode(fields).encode()
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}{endpoint}", data=data,
        headers={"Content-Type": "application/x-www-form-urlencoded"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=900) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def valbits(v):
    if isinstance(v, str):
        if v == "NaN":
            return ("nan",)
        f = float(v)
    else:
        f = float(v)
    if math.isnan(f):
        return ("nan",)
    return ("bits", struct.pack(">d", f).hex())


def canonical(resp):
    if resp.get("status") != "success":
        return ("error", resp.get("errorType"), resp.get("error"))
    data = resp.get("data") or {}
    rt = data.get("resultType")
    if rt == "matrix":
        series = {}
        for s in data.get("result") or []:
            key = tuple(sorted((s.get("metric") or {}).items()))
            samples = []
            for ts, val in s.get("values") or []:
                samples.append((ts if isinstance(ts, D) else D(str(ts)), valbits(val)))
            series[key] = samples
        return ("success", rt, series)
    if rt == "vector":
        series = {}
        for s in data.get("result") or []:
            key = tuple(sorted((s.get("metric") or {}).items()))
            ts, val = s.get("value")
            series[key] = [(ts if isinstance(ts, D) else D(str(ts)), valbits(val))]
        return ("success", rt, series)
    return ("success", rt, data.get("result"))


def diff(a, b):
    if a[0] != b[0] or a[1] != b[1]:
        return f"status/type differ: old={a[:2]} shim={b[:2]}"
    if a[0] == "error":
        if a[2] != b[2]:
            return f"error differs: old={a[2]!r} shim={b[2]!r}"
        return None
    rt = a[1]
    if rt not in ("matrix", "vector"):
        return None if a[2] == b[2] else f"result differs: old={a[2]!r} shim={b[2]!r}"
    sa, sb = a[2], b[2]
    if sa.keys() != sb.keys():
        only_old = sorted(sa.keys() - sb.keys())
        only_shim = sorted(sb.keys() - sa.keys())
        return f"series sets differ: only_old={len(only_old)} only_shim={len(only_shim)}; e.g. {only_old[:1] or only_shim[:1]}"
    for key in sorted(sa.keys()):
        xa, xb = sa[key], sb[key]
        if len(xa) != len(xb):
            return f"series {key}: sample count old={len(xa)} shim={len(xb)}"
        for i, ((ta, va), (tb, vb)) in enumerate(zip(xa, xb)):
            if ta != tb or va != vb:
                return f"series {key}: first differing sample #{i}: old=({ta},{va}) shim=({tb},{vb})"
    return None


identical = 0
diffs = 0
for idx, (endpoint, fields) in enumerate(reqs):
    code_old, body_old = post(old_port, endpoint, fields)
    code_shim, body_shim = post(shim_port, endpoint, fields)
    if code_old != code_shim:
        diffs += 1
        print(f"DIFF request #{idx+1} endpoint={endpoint} query={fields.get('query','')!r}: HTTP old={code_old} shim={code_shim}")
        continue
    try:
        resp_old = json.loads(body_old, parse_float=D)
        resp_shim = json.loads(body_shim, parse_float=D)
    except Exception as e:
        diffs += 1
        print(f"DIFF request #{idx+1} endpoint={endpoint} query={fields.get('query','')!r}: JSON parse error: {e}")
        continue
    d = diff(canonical(resp_old), canonical(resp_shim))
    if d is None:
        identical += 1
    else:
        diffs += 1
        print(f"DIFF request #{idx+1} endpoint={endpoint} query={fields.get('query','')!r}")
        print(f"  {d}")
        print(f"  fields: start={fields.get('start','')} end={fields.get('end','')} step={fields.get('step','')} time={fields.get('time','')}")

print(f"parity: queries: {identical} identical / {len(reqs)} total")
sys.exit(0 if diffs == 0 else 1)
PY
}

compare_gz() { # label ref_file shim_file
  local label=$1 ref=$2 shim=$3 ta="$OUT_DIR/cmp_${1}_ref.jsonl" tb="$OUT_DIR/cmp_${1}_shim.jsonl"
  gzip -dc "$ref" > "$ta"
  gzip -dc "$shim" > "$tb"
  if cmp -s "$ta" "$tb"; then
    log "$label: identical ($(stat -c%s "$ta") bytes gunzipped)"
    return 0
  fi
  log "$label: NOT identical"
  python3 -I - "$ta" "$tb" <<'PY'
import sys
la = open(sys.argv[1], "rb").read().splitlines()
lb = open(sys.argv[2], "rb").read().splitlines()
print(f"parity: {sys.argv[1]} vs {sys.argv[2]}: lines ref={len(la)} shim={len(lb)}")
shown = 0
for i, (x, y) in enumerate(zip(la, lb)):
    if x != y:
        shown += 1
        print(f"  line {i+1} differs:")
        print("    ref :", x[:500].decode("utf-8", "replace"))
        print("    shim:", y[:500].decode("utf-8", "replace"))
        if shown >= 20:
            print("  ... (first 20 differing lines shown)")
            break
if len(la) != len(lb):
    extra = la[len(lb):] or lb[len(la):]
    print(f"  extra lines: {len(extra)}")
    if extra:
        print("    first extra:", extra[0][:500].decode("utf-8", "replace"))
PY
  return 1
}

run_sweep() {
  [ "${#POS[@]}" -eq 7 ] || { usage; die "sweep needs 7 positional arguments"; }
  local export_dir="${POS[0]}" tsdb_dir="${POS[1]}" prom_bin="${POS[2]}" cp_bin="${POS[3]}"
  local out_dir="${POS[4]}" ref_capture="${POS[5]}" ref_recording="${POS[6]}"
  OUT_DIR="$out_dir"; PROM_BIN="$prom_bin"
  mkdir -p "$OUT_DIR"
  : > "$OUT_DIR/empty.yml"
  resolve_shim
  log "starting Prometheus on kept TSDB (port $OLD_PORT)"
  start_prometheus "$OLD_PORT" "$tsdb_dir" "$OUT_DIR/prometheus.log"
  log "starting shim on export (port $SHIM_PORT)"
  start_shim "$export_dir" "$OUT_DIR/shim.log"
  assert_lookback "$OUT_DIR/shim.log"

  read_window "$export_dir"
  local capture="$OUT_DIR/shim.capture.jsonl.gz"
  log "running CP capture against the shim"
  "$cp_bin" capture --prometheus "http://127.0.0.1:$SHIM_PORT" --namespace "$NAMESPACE" \
    --kube-state-metrics --from "$CAPTURE_FROM" --to "$TO" --engine "$ENGINE" \
    --engine-args "$DECODE_ARGS" --prefill-engine-args "$PREFILL_ARGS" \
    -o "$capture" >"$OUT_DIR/capture.log" 2>&1 || { cat "$OUT_DIR/capture.log" >&2; die "CP capture failed"; }

  cp "$OUT_DIR/shim-queries.jsonl" "$OUT_DIR/requests.jsonl"
  local fail=0
  log "replaying $(wc -l < "$OUT_DIR/requests.jsonl") logged requests against both servers"
  replay_compare log "$OLD_PORT" "$SHIM_PORT" "$OUT_DIR/requests.jsonl" || fail=1
  compare_gz capture "$ref_capture" "$capture" || fail=1
  log "running CP generate on the shim capture"
  "$cp_bin" generate -in "$capture" -o "$OUT_DIR/shim.jsonl.gz" >"$OUT_DIR/generate.log" 2>&1 || { cat "$OUT_DIR/generate.log" >&2; die "CP generate failed"; }
  compare_gz recording "$ref_recording" "$OUT_DIR/shim.jsonl.gz" || fail=1
  if [ "$fail" -eq 0 ]; then
    log "sweep parity: OK"
  else
    log "sweep parity: FAILED"
  fi
  return "$fail"
}

run_subset24h() {
  [ "${#POS[@]}" -eq 7 ] || { usage; die "subset24h needs 7 positional arguments"; }
  local export_dir="${POS[0]}" converter="${POS[1]}" promtool="${POS[2]}" prom_bin="${POS[3]}"
  local cp_bin="${POS[4]}" out_dir="${POS[5]}" metrics_csv="${POS[6]}"
  OUT_DIR="$out_dir"; PROM_BIN="$prom_bin"
  mkdir -p "$OUT_DIR"
  : > "$OUT_DIR/empty.yml"
  resolve_shim

  log "selecting metric files and projecting the .om size (one streaming pass over the selected files)"
  python3 -I - "$export_dir" "$OUT_DIR" "$metrics_csv" "$MAX_OM_BYTES" "$CHUNKS" <<'PY'
import decimal, json, os, re, sys
export_dir, out_dir, metrics_csv, max_om = sys.argv[1], sys.argv[2], sys.argv[3], int(sys.argv[4] or 0)
max_chunks = int(sys.argv[5] or 0)
metrics = [m for m in metrics_csv.split(",") if m]
D = decimal.Decimal
chunk_re = re.compile(r"^([^.]+)\.(\d+)\.json$")

def escape(v):
    return str(v).replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')

files = []
starts_by_metric = {}
for m in metrics:
    fk = m.replace(":", "_")
    fs = []
    starts = set()
    for name in sorted(os.listdir(export_dir)):
        mm = chunk_re.match(name)
        if not mm or mm.group(1) != fk:
            continue
        st = int(mm.group(2))
        starts.add(st)
        fs.append((st, os.path.join(export_dir, name)))
    if not fs:
        print(f"no files for metric {m}", file=sys.stderr)
        sys.exit(2)
    starts_by_metric[m] = starts
    files.extend(fs)
sets = list(starts_by_metric.values())
if any(s != sets[0] for s in sets):
    print("chunk starts differ across the selected metrics", file=sys.stderr)
    sys.exit(2)
starts_sorted = sorted(sets[0])
if max_chunks and len(starts_sorted) > max_chunks:
    keep = set(starts_sorted[:max_chunks])
    starts_sorted = starts_sorted[:max_chunks]
    files = [(st, p) for st, p in files if st in keep]
spacing = starts_sorted[1] - starts_sorted[0] if len(starts_sorted) > 1 else 0
window_start = starts_sorted[0]
window_end = starts_sorted[-1] + spacing

total_samples = 0
total_bytes = 0
series_set = set()
for _, path in sorted(files):
    with open(path, encoding="utf-8", errors="replace") as f:
        doc = json.load(f, parse_float=D)
    if doc.get("status") != "success" or (doc.get("data") or {}).get("resultType") != "matrix":
        print(f"unexpected answer in {path}", file=sys.stderr)
        sys.exit(2)
    for s in doc["data"].get("result") or []:
        metric = s.get("metric") or {}
        name = metric.get("__name__") or ""
        labels = ",".join(f'{k}="{escape(v)}"' for k, v in sorted(metric.items()) if k != "__name__")
        head = f"{name}{{{labels}}}" if labels else name
        series_set.add(tuple(sorted(metric.items())))
        for ts, val in s.get("values") or []:
            total_samples += 1
            total_bytes += len(head) + 1 + len(str(val)) + 1 + len(str(ts)) + 1

with open(os.path.join(out_dir, "subset-files.txt"), "w", encoding="utf-8") as out:
    for _, p in sorted(files):
        out.write(p + "\n")
with open(os.path.join(out_dir, "subset-summary.txt"), "w", encoding="utf-8") as out:
    out.write(f"files={len(files)}\n")
    out.write(f"samples={total_samples}\n")
    out.write(f"series={len(series_set)}\n")
    out.write(f"projected_om_bytes={total_bytes}\n")
    out.write(f"window_start_sec={window_start}\n")
    out.write(f"window_end_sec={window_end}\n")
print(f"parity: projected .om size {total_bytes} bytes ({total_samples} samples, {len(series_set)} series, {len(files)} files); window {window_start}..{window_end}")
if max_om and total_bytes > max_om:
    print(f"parity: ERROR: projected .om size {total_bytes} exceeds --max-om-bytes {max_om}; not running the old path", file=sys.stderr)
    sys.exit(3)
PY

  local FILE_COUNT="" SAMPLE_COUNT="" SERIES_COUNT="" PROJECTED_OM_BYTES="" WINDOW_START_SEC="" WINDOW_END_SEC="" k v
  while IFS='=' read -r k v || [ -n "$k" ]; do
    case "$k" in
      files) FILE_COUNT=$v ;;
      samples) SAMPLE_COUNT=$v ;;
      series) SERIES_COUNT=$v ;;
      projected_om_bytes) PROJECTED_OM_BYTES=$v ;;
      window_start_sec) WINDOW_START_SEC=$v ;;
      window_end_sec) WINDOW_END_SEC=$v ;;
    esac
  done < "$OUT_DIR/subset-summary.txt"
  log "old-path cost: projected .om size ${PROJECTED_OM_BYTES} bytes (${FILE_COUNT} files, ${SAMPLE_COUNT} samples, ${SERIES_COUNT} series)"

  mapfile -t FILES < "$OUT_DIR/subset-files.txt"
  log "building the old path for ${#FILES[@]} files (converter -> promtool, ulimit -v 8000000)"
  ( ulimit -v 8000000; /usr/bin/time -v -o "$OUT_DIR/converter.time" python3 -I "$converter" -o "$OUT_DIR/subset.om" "${FILES[@]}" ) >"$OUT_DIR/converter.log" 2>&1 || { cat "$OUT_DIR/converter.log" >&2; cat "$OUT_DIR/converter.time" >&2 || true; die "converter failed"; }
  log "converter: $(grep -E 'Maximum resident set size|Elapsed \(wall clock\)' "$OUT_DIR/converter.time" 2>/dev/null | tr '\n' ' ')"
  if [ -e "$OUT_DIR/subset-tsdb" ]; then
    die "subset-tsdb already exists under $OUT_DIR; use a fresh output directory"
  fi
  ( ulimit -v 8000000; /usr/bin/time -v -o "$OUT_DIR/promtool.time" "$promtool" tsdb create-blocks-from openmetrics "$OUT_DIR/subset.om" "$OUT_DIR/subset-tsdb" ) >"$OUT_DIR/promtool.log" 2>&1 || { cat "$OUT_DIR/promtool.log" >&2; cat "$OUT_DIR/promtool.time" >&2 || true; die "promtool failed"; }
  log "promtool: $(grep -E 'Maximum resident set size|Elapsed \(wall clock\)' "$OUT_DIR/promtool.time" 2>/dev/null | tr '\n' ' ')"

  log "starting subset Prometheus (port $SUB_PORT) and shim (port $SHIM_PORT)"
  start_prometheus "$SUB_PORT" "$OUT_DIR/subset-tsdb" "$OUT_DIR/prometheus-subset.log"
  start_shim "$export_dir" "$OUT_DIR/shim.log"
  assert_lookback "$OUT_DIR/shim.log"

  {
    case ",$metrics_csv," in
      *",vllm:prompt_tokens_by_source_total,"*)
        printf '%s\n' 'sum by (pod) (rate(vllm:prompt_tokens_by_source_total[5m]))'
        printf '%s\n' 'sum by (pod) (increase(vllm:prompt_tokens_by_source_total[1m]))' ;;
    esac
    case ",$metrics_csv," in
      *",vllm:num_requests_waiting,"*)
        printf '%s\n' 'max by (pod) (max_over_time(vllm:num_requests_waiting[1m]))'
        printf '%s\n' 'avg_over_time(vllm:num_requests_waiting[5m])'
        printf '%s\n' 'vllm:num_requests_waiting > 0' ;;
    esac
    case ",$metrics_csv," in
      *",llm_d_epp_request_output_tokens_bucket,"*)
        printf '%s\n' 'histogram_quantile(0.95, sum by (le, pod) (rate(llm_d_epp_request_output_tokens_bucket[5m])))' ;;
    esac
    case ",$metrics_csv," in
      *",kube_pod_labels,"*)
        printf '%s\n' 'count by (pod) (kube_pod_labels)'
        printf '%s\n' 'kube_pod_labels' ;;
    esac
  } > "$OUT_DIR/subset-queries.txt"
  local fail=0
  log "replaying $(grep -c . "$OUT_DIR/subset-queries.txt") fixed range queries (step 15s, window ${WINDOW_START_SEC}..${WINDOW_END_SEC})"
  replay_compare fixed "$SUB_PORT" "$SHIM_PORT" "$OUT_DIR/subset-queries.txt" \
    "$WINDOW_START_SEC" "$WINDOW_END_SEC" "15" || fail=1
  if [ "$fail" -eq 0 ]; then
    log "subset24h parity: OK"
  else
    log "subset24h parity: FAILED"
  fi
  return "$fail"
}

run_zip_parity() {
  [ "${#POS[@]}" -eq 4 ] || { usage; die "zip-parity needs 4 positional arguments"; }
  local export_dir="${POS[0]}" zip_file="${POS[1]}" requests="${POS[2]}"
  OUT_DIR="${POS[3]}"
  mkdir -p "$OUT_DIR"
  resolve_shim
  log "starting shim on export directory (port $SHIM_PORT) and packed zip (port $ZIP_PORT)"
  start_shim_port "$SHIM_PORT" "$export_dir" "$OUT_DIR/shim-dir.log" "$OUT_DIR/shim-dir-queries.jsonl"
  start_shim_port "$ZIP_PORT" "$zip_file" "$OUT_DIR/shim-zip.log" "$OUT_DIR/shim-zip-queries.jsonl"
  assert_lookback "$OUT_DIR/shim-dir.log"
  assert_lookback "$OUT_DIR/shim-zip.log"
  local fail=0
  log "replaying $(grep -c . "$requests") logged requests: directory vs packed zip"
  replay_compare log "$SHIM_PORT" "$ZIP_PORT" "$requests" || fail=1
  if [ "$fail" -eq 0 ]; then
    log "zip parity: OK"
  else
    log "zip parity: FAILED"
  fi
  return "$fail"
}

case "$MODE" in
  sweep) run_sweep ;;
  subset24h) run_subset24h ;;
  zip-parity) run_zip_parity ;;
  *) usage; die "unknown mode $MODE" ;;
esac
