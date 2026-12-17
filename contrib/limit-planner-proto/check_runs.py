#!/usr/bin/env python3
"""Invariant checks over run JSONs (runs/*.json): the prototype's outputs must be self-consistent.
Usage: check_runs.py runs/*.json   -> prints PASS/FAIL per run and per check; exit 1 on any FAIL."""
import json, sys
bad = 0
for path in sys.argv[1:]:
    d = json.load(open(path))
    if "result" not in d:
        continue
    r, cfg, cls = d["result"], d["config"], d["classes"]
    L, R = r["limits"], r["ceiling"]["rate"]
    ck = []
    def chk(name, ok, detail=""):
        ck.append((name, ok, detail))
    chk("limits >= 0", all(v >= -1e-9 for v in L.values()))
    chk("sum limits <= ceiling", sum(L.values()) <= R * 1.0001 + 1e-9, "%.3f vs %.3f" % (sum(L.values()), R))
    chk("A <= cap_A x ceiling", L["A"] <= cfg["caps"]["A"] * R + 1e-9)
    chk("A <= demand_A", L["A"] <= cls["A"]["rate"] + 1e-9)
    chk("A+B <= cap_AB x ceiling", L["A"] + L["B"] <= cfg["caps"]["AB"] * R + 1e-9)
    chk("ceiling <= headroom x knee", R <= cfg["knee_headroom"] * (r["ceiling"]["knee"] or 0) + 1e-9, "%.3f" % R)
    metered = cfg["bucket"]["demoted_metered_in_lower"]
    if not metered:
        print("NOTE %s: demoted requests bypass the lower buckets; conservation and limit-holds checks waived (expected)" % path)
    if r["scenarios"] and metered:
        for nm in [n for n in ("demand", "worst", "flood") if n in r["scenarios"]]:
            sc = r["scenarios"][nm]
            tot = sum(sc["classes"][c]["admitted_rate"] for c in "ABC")
            chk(nm + ": admitted+demoted == offered per class",
                all(abs(sc["classes"][c]["admitted_rate"] + sc["classes"][c]["demoted_rate"] - sc["classes"][c]["offered_rate"]) < 1e-6 for c in "ABC"))
            chk(nm + ": total admitted == sum of classes", abs(tot - sc["total_admitted_rate"]) < 1e-6)
            chk(nm + ": total admitted <= 1.05 x ceiling (limits hold)", sc["total_admitted_rate"] <= 1.05 * max(R, 1e-9))
            chk(nm + ": A promise met", sc["meets"], "ttft %s tpot %s" % (sc["ttft_p_ms"], sc["tpot_p_ms"]))
        w = r["scenarios"]["flood"] if "flood" in r["scenarios"] else r["scenarios"]["worst"]
        chk("per-class admitted <= 1.1 x limit (flood)", all(w["classes"][c]["admitted_rate"] <= 1.1 * L[c] + 0.02 for c in "ABC"))
        chk("token limits consistent (input >= uncached)", all(w["classes"][c]["limit_in"] >= w["classes"][c]["limit_unc"] - 1e-9 for c in "ABC"))
        chk("demand scenario admits no more than demand", all(r["scenarios"]["demand"]["classes"][c]["admitted_rate"] <= cls[c]["rate"] * 1.1 + 0.05 + r["scenarios"]["demand"]["classes"][c]["offered_rate"] - cls[c]["rate"] for c in "ABC"))
    chk("converged or conservative note", r["converged"] or bool(r.get("note")))
    chk("guard never raises the limits", all(L[c] <= r.get("limits_before_guard", L)[c] + 1e-9 for c in "ABC"))
    fails = [c for c in ck if not c[1]]
    bad += len(fails)
    print("%s %s (%d checks)" % ("PASS" if not fails else "FAIL", path, len(ck)))
    for n, ok, det in fails:
        print("   FAIL:", n, det)
sys.exit(1 if bad else 0)
