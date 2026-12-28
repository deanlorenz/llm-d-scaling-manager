#!/bin/bash
# G1: does a client disconnect free the server? Run under gpu-run.sh (needs NS, PREFILL_POD, DECODE_POD,
# MODEL, ROUTER_URL).  OUT=<dir> bash g1-disconnect.sh
# A client in the prefill pod sends N unique long prompts at once through the router (more than the
# engines run at once, so both queues fill), then drops every connection after CUT seconds.
# Prefill and decode running/waiting and the finished-reason counters are sampled every ~3 s from
# before the burst to HOLD seconds after the cut.
# PASS if, within 30 s of the client's end, running + waiting on both engines are 0 and the decode engine
# completed (stop + length) fewer than N/10 requests: the rest were dropped because the client left.
# vllm:request_success_total{finished_reason="abort"} does NOT count disconnect aborts (G1 run 1: +0 while
# ~180 queued decode requests vanished), so aborts are inferred from the gauges and the completion counters.
# Run the client somewhere with CPU to spare: in run 1 (client inside the prefill pod) the 300 sends were
# spread over ~140 s.
set -u
NS="${NS:?}"; OUT="${OUT:?OUT not set}"
N="${N:-300}"; PROMPT_WORDS="${PROMPT_WORDS:-6000}"; MAX_TOKENS="${MAX_TOKENS:-1500}"; CUT="${CUT:-15}"; HOLD="${HOLD:-90}"
mkdir -p "$OUT"
log() { echo "$(date -u +%H:%M:%S) g1 $*"; }
sample() { # one TSV line: time, then running/waiting/abort/stop/length for prefill and for decode
  local row; row="$(date -u +%H:%M:%S)"
  for spec in "$PREFILL_POD:8000" "$DECODE_POD:8200"; do
    row="$row	$(oc -n "$NS" exec "${spec%%:*}" -c modelserver -- python3 -c "
import urllib.request as u
t = u.urlopen('http://localhost:${spec##*:}/metrics').read().decode().splitlines()
def s(p): return int(sum(float(l.split()[-1]) for l in t if l.startswith(p)))
def r(x): return s('vllm:request_success_total{') and int(sum(float(l.split()[-1]) for l in t if l.startswith('vllm:request_success_total{') and 'finished_reason=\"' + x + '\"' in l))
print(s('vllm:num_requests_running{'), s('vllm:num_requests_waiting{'), r('abort'), r('stop'), r('length'), sep='/')" 2>/dev/null)"
  done
  echo "$row"
}
echo -e "time\tprefill run/wait/abort/stop/length\tdecode run/wait/abort/stop/length" > "$OUT/samples.tsv"
sample >> "$OUT/samples.tsv"
log "burst: N=$N words=$PROMPT_WORDS max_tokens=$MAX_TOKENS cut=${CUT}s"
oc -n "$NS" exec "$PREFILL_POD" -c modelserver -- python3 -c "
import json, random, threading, time, urllib.request as u
W = 'time year people way day man thing woman life child world school state family student group country problem hand part place case week company system program question work government number night point home water room mother area money story fact month lot right study book eye job word business issue side kind head house service friend father power hour game line end member law car city community name president team minute idea kid body information back parent face others level office door health person art war history party result change morning reason research girl guy moment air teacher force education'.split()
res = {'ok': 0, 'err': 0}
def one(i):
    r = random.Random(i)
    body = json.dumps({'model': '$MODEL', 'prompt': ' '.join(r.choice(W) for _ in range($PROMPT_WORDS)),
                       'max_tokens': $MAX_TOKENS, 'ignore_eos': True}).encode()
    try:
        u.urlopen(u.Request('$ROUTER_URL/v1/completions', body, {'Content-Type': 'application/json'}), timeout=$CUT).read()
        res['ok'] += 1
    except Exception:
        res['err'] += 1
ts = [threading.Thread(target=one, args=(i,), daemon=True) for i in range($N)]
[t.start() for t in ts]; [t.join() for t in ts]
print('client done: completed', res['ok'], 'timed out / failed', res['err'])
" > "$OUT/client.txt" 2>&1 &
CPID=$!
tb=$(date +%s)
while kill -0 $CPID 2>/dev/null; do sample >> "$OUT/samples.tsv"; sleep 2; done
tc=$(date +%s); log "client finished $(( tc - tb )) s after start: $(cat "$OUT/client.txt" | tail -1)"
zero=""
while [ $(( $(date +%s) - tc )) -lt "$HOLD" ]; do
  l=$(sample); echo "$l" >> "$OUT/samples.tsv"
  if [ -z "$zero" ] && echo "$l" | awk -F'\t' '{split($2,a,"/"); split($3,b,"/"); exit !(a[1]+a[2]+b[1]+b[2]==0)}'; then
    zero=$(( $(date +%s) - tc ))
  fi
  sleep 2
done
column -t -s $'\t' "$OUT/samples.tsv" | tail -n +1 | head -80
oc -n "$NS" logs "$DECODE_POD" -c modelserver --since=10m > "$OUT/decode.log" 2>&1
oc -n "$NS" logs "$PREFILL_POD" -c modelserver --since=10m > "$OUT/prefill.log" 2>&1
oc -n "$NS" logs "$DECODE_POD" -c routing-proxy --since=10m > "$OUT/sidecar.log" 2>&1 || true
first=$(sed -n 2p "$OUT/samples.tsv"); last=$(tail -1 "$OUT/samples.tsv")
dab=$(( $(echo "$last" | cut -f3 | cut -d/ -f3) - $(echo "$first" | cut -f3 | cut -d/ -f3) ))
dco=$(( $(echo "$last" | cut -f3 | cut -d/ -f4) + $(echo "$last" | cut -f3 | cut -d/ -f5) - $(echo "$first" | cut -f3 | cut -d/ -f4) - $(echo "$first" | cut -f3 | cut -d/ -f5) ))
pab=$(( $(echo "$last" | cut -f2 | cut -d/ -f3) - $(echo "$first" | cut -f2 | cut -d/ -f3) ))
log "engines idle ${zero:-never} s after the cut; aborts: prefill +$pab decode +$dab"
if [ -n "$zero" ] && [ "$zero" -le 30 ] && [ "$dco" -lt $(( N / 10 )) ]; then
  echo "RESULT G1 PASS idle ${zero}s after the client ended; decode completed $dco of $N (abort counter prefill +$pab decode +$dab)"
else
  echo "RESULT G1 FAIL idle=${zero:-never}s decode completed $dco of $N (abort counter prefill +$pab decode +$dab; see samples.tsv)"
fi
