#!/usr/bin/env bash
# Fetch the planner metrics an existing planner export lacks, with the same
# selectors, chunking and file naming as the record-for-capacity-planner guide's
# fetch step, into a NEW folder; then build a combined export by hard-linking the
# existing files and the new ones (the existing export is never modified).
#
# Read-only against the source: instant queries with a range selector through the
# Grafana datasource proxy. The session cookie is read from COOKIE_FILE before
# every request and never written (another process may rotate it).
#
# Usage:
#   GRAFANA=https://... DS_UID=... NAMESPACE=... FROM=<epoch> TO=<epoch> CHUNK=900 \
#   COOKIE_FILE=/path/cookie.txt  (a line "Cookie: grafana_session=<value>")  \
#   [COOKIE_ENV=1 with GRAFANA_SESSION set instead of COOKIE_FILE] \
#   [DCGM_SELECTOR="exported_namespace='ns'"] [SLEEP=0.2] \
#   fetch-missing.sh NAMES_FILE EXISTING_EXPORT_DIR OUT_DIR
# NAMES_FILE: one metric name per line (original names, with ':'); a name ending
# in '_' is fetched as a __name__ regex, as in the guide.
set -u
names=$1; existing=$2; out=$3
: "${GRAFANA:?}" "${DS_UID:?}" "${NAMESPACE:?}" "${FROM:?}" "${TO:?}" "${CHUNK:?}"
SLEEP=${SLEEP:-0.2}
[ -n "${DCGM_SELECTOR:-}" ] || DCGM_SELECTOR="exported_namespace='${NAMESPACE}'"
PROM_URL="${GRAFANA}/api/datasources/proxy/uid/${DS_UID}"
umask 077
mkdir -p "$out/new" "$out/combined/planner-export"
log="$out/fetch.log"; : > "$log"

cookie() {
  if [ "${COOKIE_ENV:-0}" = 1 ]; then printf '%s' "${GRAFANA_SESSION:?}"
  else sed -n 's/^Cookie: *grafana_session=//p' "${COOKIE_FILE:?}" | tr -d '\r\n'; fi
}

get() { # $1 query, $2 time, $3 outfile
  local c; c=$(cookie)
  curl -sS --fail-with-body -m 120 -H "Cookie: grafana_session=${c}" -G "${PROM_URL}/api/v1/query" \
    -o "$3" --data-urlencode "query=$1" --data-urlencode "time=$2"
}

controller=" llmsm_replicas_suggested llmsm_replicas_provided llmsm_replicas_short llmsm_slo_predicted_ttft_seconds llmsm_slo_predicted_tpot_seconds "
failed=0; n=0
while IFS= read -r m; do
  [ -z "$m" ] && continue
  case "$m" in \#*) continue ;; esac
  t=$FROM
  while [ "$t" -lt "$TO" ]; do
    end=$(( t + CHUNK )); [ "$end" -gt "$TO" ] && end=$TO
    if [[ "$controller" == *" $m "* ]]; then
      for name in "$m" "$m-own"; do
        sel="${m}{exported_namespace='${NAMESPACE}'}"
        [ "$name" = "$m" ] || sel="${m}{namespace='${NAMESPACE}',exported_namespace=''}"
        f="$out/new/${name//:/_}.${t}.json"
        get "${sel}[$(( end - t ))s]" "$end" "$f" || { echo "FAILED: $name at $t" | tee -a "$log"; failed=1; }
        n=$((n+1)); sleep "$SLEEP"
      done
    else
      sel="${m}{namespace='${NAMESPACE}'}"
      [ "$m" = kube_node_labels ] && sel="$m"
      case "$m" in
        DCGM_*) sel="${m}{${DCGM_SELECTOR}}" ;;
        *_) sel="{__name__=~'${m}.+',namespace='${NAMESPACE}'}" ;;
      esac
      f="$out/new/${m//:/_}.${t}.json"
      get "${sel}[$(( end - t ))s]" "$end" "$f" || { echo "FAILED: $m at $t" | tee -a "$log"; failed=1; }
      n=$((n+1)); sleep "$SLEEP"
    fi
    t=$end
  done
  echo "$(date -u +%FT%TZ) done $m" >> "$log"
done < "$names"
echo "requests=$n failed=$failed" | tee -a "$log"

# Every new file must be a success; count series per file.
bad=0
for f in "$out"/new/*.json; do
  python3 -I -c 'import json,sys; d=json.load(open(sys.argv[1])); sys.exit(0 if d.get("status")=="success" else 1)' "$f" \
    || { echo "BAD: $f" | tee -a "$log"; bad=1; }
done
echo "bad=$bad" | tee -a "$log"

# Combined export: hard links only; refuse to overwrite an existing file.
for f in "$existing"/*; do ln "$f" "$out/combined/planner-export/" || exit 1; done
for f in "$out"/new/*.json; do
  b=$(basename "$f")
  [ -e "$out/combined/planner-export/$b" ] && { echo "CONFLICT: $b exists in the old export" | tee -a "$log"; exit 1; }
  ln "$f" "$out/combined/planner-export/$b" || exit 1
done
echo "combined: $(ls "$out/combined/planner-export" | wc -l) files" | tee -a "$log"
[ "$failed" = 0 ] && [ "$bad" = 0 ]
