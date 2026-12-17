#!/usr/bin/env python3
"""V0 screen (verification-plan.md): per recording, which roles the planner v0.14.1 prices.
Usage: screen.py REC... > ../verify/screen.tsv   (runs at-replicas with no assumptions, shape 'load')"""
import json, subprocess, sys, os
BIN = os.environ.get("CAPACITY_PLANNER_BIN", "capacity-planner")
cols = ["recording", "model", "P", "D", "window_h", "load_rps", "IL", "OL", "hit", "prefill_priced", "prefill_refusal",
        "decode_source", "decode_knee_rps", "decode_fit_kvfill_top", "selfcheck", "verdict", "flags"]
print("\t".join(cols))
for rec in sys.argv[1:]:
    p = subprocess.run([BIN, "at-replicas", "--recording", rec, "--ttft", "2s@p95", "--tpot", "50ms@p95", "-o", "json"],
                       capture_output=True, text=True)
    d = json.loads(p.stdout)
    s = d["shapes"][0]
    ls = s.get("loadShape") or {}
    pk = s["capacity"].get("prefillKnee") or {}
    dk = s["capacity"].get("decodeKnee") or {}
    from datetime import datetime
    f = lambda t: datetime.fromisoformat(t.replace("Z", "+00:00"))
    hrs = (f(d["source"]["lastAt"]) - f(d["source"]["firstAt"])).total_seconds() / 3600
    row = [os.path.basename(rec), d["source"]["model"], d["fleet"]["prefill"], d["fleet"]["decode"], "%.2f" % hrs,
           "%.2f" % d["load"]["rate"]["value"], "%.0f" % (ls.get("inputTokens") or 0), "%.0f" % (ls.get("outputTokens") or 0),
           "%.2f" % (ls.get("prefixHitRate") or 0), "yes" if "value" in pk else "no",
           (pk.get("refused") or {}).get("reason", ""), (dk.get("estimate") or {}).get("source", ""),
           "%.2f" % dk.get("value", 0), (s["capacity"].get("binds") or "")[:40] if False else (dk.get("binds") or ""),
           (d.get("selfCheck") or {}).get("status", ""), (s["verdict"] or {}).get("verdict", ""), ",".join(s.get("flags") or [])]
    print("\t".join(str(x) for x in row))
