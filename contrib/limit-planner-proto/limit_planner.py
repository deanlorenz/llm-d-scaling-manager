#!/usr/bin/env python3
"""limit-planner PROTOTYPE (roadmap 2.5.1): per-class traffic limits for a FIXED P/D fleet.

For classes A (guaranteed), B (standard), C (best effort) it computes limits (req/s, input
tokens/s, uncached tokens/s) and the TTFT/TPOT percentile that can be promised to A, using the
capacity-planner v0.14.1 CLI (`at-replicas`) as the engine. Algorithm: plan.md section 2.3-2.4.

EVERY FIGURE IS AN ESTIMATE, OUTSIDE THE PLANNER'S VALIDATED REGION. Never present as a guarantee.
Stdlib only (python3). Prototype, not part of any release.

Usage:
  limit_planner.py --recording REC.jsonl.gz --config cfg.json [--json OUT.json]
  limit_planner.py --recording REC.jsonl.gz --demand-from-recording \
        --split A:0.2,B:0.3,C:0.5 --size A:0.5,B:1,C:2        # synthetic split of the recorded load
"""
import argparse
import copy
import hashlib
import json
import math
import os
import random
import subprocess
import sys
import tempfile

# the capacity-planner binary (v0.14.1 was the one used): set CAPACITY_PLANNER_BIN or put it on PATH
DEFAULT_BINARY = os.environ.get("CAPACITY_PLANNER_BIN", "capacity-planner")
CLASSES = ("A", "B", "C")
DEFAULTS = {
    "binary": DEFAULT_BINARY,
    "cache_dir": os.environ.get("LIMIT_PLANNER_CACHE", os.path.join(tempfile.gettempdir(), "limit-planner-cache")),
    # A's promise (the guaranteed class)
    "target": {"ttft_ms": 2000.0, "ttft_pct": 95, "tpot_ms": 50.0, "tpot_pct": 95},
    # cumulative caps as a fraction of the ceiling (placeholders; plan.md section 3 item 5)
    "caps": {"A": 0.5, "AB": 0.8},
    # token bucket (plan.md 2.1). rate_window_s is ASSUMED (not read from the router yet).
    "bucket": {"rate_window_s": 10.0, "sim_seconds": 1800.0, "max_events": 150000, "seed": 1,
               "worst_factor": 1.25, "flood_factor": 4.0, "demoted_metered_in_lower": True},
    # no commitment above this share of the fleet knee (the planner's own operating point is 0.85 x knee)
    "knee_headroom": 0.85,
    "limit_fill": True,        # B and C limits fill the capacity left under the caps (else: demand)
    "epp_replicas": 1,         # per-replica value of every limit (plan.md section 3 item 3)
    "assume": {"vp": None, "a": None, "prompt_cv": None, "flow_control": None, "extra_args": []},
    "iterations": 10,
    "guard_steps": 8,
    "tolerance": 0.03,
}


# --------------------------------------------------------------------------- engine
class Engine:
    """Prices a request shape at rates with the capacity-planner CLI. Results cached on disk."""

    def __init__(self, cfg, recording):
        self.cfg, self.recording = cfg, recording
        self.calls = self.hits = 0
        os.makedirs(cfg["cache_dir"], exist_ok=True)
        self.notes = []  # engine flags seen (for the report)
        self.flags = set()

    def _run(self, shape_args, loads, prompt_cv):
        t, a = self.cfg["target"], self.cfg["assume"]
        args = [self.cfg["binary"], "at-replicas", "--recording", self.recording, "-o", "json",
                "--ttft", "%dms@p%d" % (round(t["ttft_ms"]), t["ttft_pct"]),
                "--tpot", "%dms@p%d" % (round(t["tpot_ms"]), t["tpot_pct"]),
                "--ttft-percentile", str(t["ttft_pct"]), "--tpot-percentile", str(t["tpot_pct"])]
        args += shape_args
        if a.get("vp"):
            args += ["--assume-vp", str(a["vp"])]
        if a.get("a"):
            args += ["--assume-a", str(a["a"])]
        if prompt_cv is not None:
            args += ["--assume-prompt-cv", "%.2f" % prompt_cv]
        if a.get("flow_control"):
            args += ["--flow-control", a["flow_control"]]
        args += list(a.get("extra_args") or [])
        for ld in loads:
            args += ["--load", ld]
        key = hashlib.sha1(("\0".join(args)).encode()).hexdigest()
        path = os.path.join(self.cfg["cache_dir"], key + ".json")
        if os.path.exists(path):
            self.hits += 1
            with open(path) as f:
                return json.load(f)
        self.calls += 1
        p = subprocess.run(args, capture_output=True, text=True)
        # exit 0..3 carry a verdict; anything else (or no JSON) is an error
        try:
            d = json.loads(p.stdout)
        except ValueError:
            raise RuntimeError("capacity-planner failed (rc=%d): %s" % (p.returncode, p.stderr.strip()[-600:]))
        tmp = "%s.%d.tmp" % (path, os.getpid())  # atomic: parallel runs share the cache
        with open(tmp, "w") as f:
            json.dump(d, f)
        os.replace(tmp, path)
        return d

    @staticmethod
    def _shape_arg(il, ol, hit):
        # rounded so near-identical mixes share one (minute-long) engine call
        return ["--shape", "%d/%d/%.2f" % (max(64, int(round(il / 64.0) * 64)), max(4, int(round(ol / 4.0) * 4)), min(max(round(hit / 0.02) * 0.02, 0.0), 0.98))]

    def price(self, il, ol, hit, loads, prompt_cv):
        """loads: strings ('50%' of knee, '2.5r/s'). Returns dict knee, rows[{rate, ttft, tpot, ok, why}]."""
        pc = None if prompt_cv is None else round(min(max(prompt_cv, 0.1), 3.0) / 0.1) * 0.1
        d = self._run(self._shape_arg(il, ol, hit), loads, pc)
        s = d["shapes"][0]
        self.flags.update(s.get("flags") or [])
        cap = s["capacity"]
        knee = (cap.get("fleetKnee") or {}).get("value")
        pk = (cap.get("prefillKnee") or {}).get("value")
        dk = (cap.get("decodeKnee") or {}).get("value")
        tpct = "p%d" % self.cfg["target"]["ttft_pct"]
        rows = []
        for r in s["table"]:
            tt = next((x for x in r["ttft"] if x.get("statistic") == tpct), None)
            tp = r.get("tpotPercentile") or {}
            row = {"rate": r["rate"], "ttft_s": (tt or {}).get("value"), "tpot_s": tp.get("value"),
                   "ttft_why": ((tt or {}).get("refused") or {}).get("reason"),
                   "tpot_why": (tp.get("refused") or {}).get("reason"),
                   "flags": sorted(set((tt or {}).get("flags") or []) | set(tp.get("flags") or []))}
            rows.append(row)
        return {"knee": knee, "prefill_knee": pk, "decode_knee": dk, "rows": rows,
                "flags": s.get("flags") or [], "verdict": (s.get("verdict") or {}).get("summary"),
                "load_shape": s.get("loadShape")}

    def baseline(self):
        """The recording's measured shape and load (no assumptions)."""
        d = self._run([], [], None)
        s = d["shapes"][0]
        ls = s.get("loadShape") or {}
        return {"rate": d["load"]["rate"]["value"], "il": ls.get("inputTokens") or s.get("inputTokens"),
                "ol": ls.get("outputTokens") or s.get("outputTokens"),
                "hit": ls.get("prefixHitRate") if ls.get("prefixHitRate") is not None else s.get("prefixHitRate", 0.0),
                "fleet": d["fleet"], "model": d["source"].get("model"), "window": (d["source"]["firstAt"], d["source"]["lastAt"])}


def meets(row, target, ttft_priced):
    """Does a priced row meet A's promise below the router queue onset?"""
    if row["tpot_s"] is None or row["tpot_s"] * 1000.0 > target["tpot_ms"]:
        return False
    if ttft_priced:
        if row["ttft_s"] is None or row["ttft_s"] * 1000.0 > target["ttft_ms"]:
            return False
        if "AboveFlowControlOnset" in row["flags"]:
            return False  # A never waits in the router queue (plan.md 2.3 step 6)
    return True


def ceiling(engine, mix, cfg):
    """Largest total rate of the mixed shape meeting A's promise (below the onset). ONE engine call
    (a TTFT-priced call costs about a minute whatever the number of loads): 1%..99% of the fleet
    knee; the ceiling is the last load before the first miss (conservative, 1% of the knee steps)."""
    t = cfg["target"]
    il, ol, hit, cv = mix["il"], mix["ol"], mix["hit"], mix["cv"]
    r1 = engine.price(il, ol, hit, ["%d%%" % k for k in range(1, 100)], cv)
    rows = sorted(r1["rows"], key=lambda r: r["rate"])
    knee = r1["knee"]
    ttft_priced = any(r["ttft_s"] is not None for r in rows)
    out = {"knee": knee, "prefill_knee": r1["prefill_knee"], "decode_knee": r1["decode_knee"],
           "ttft_priced": ttft_priced, "flags": r1["flags"]}
    if not rows or not knee:
        out.update(rate=0.0, why="engine returned no rows or no knee")
        return out
    last_ok, bad = 0.0, False
    for r in rows:
        if meets(r, t, ttft_priced):
            last_ok = r["rate"]
        else:
            bad = True
            break
    hr = cfg["knee_headroom"] * knee
    if last_ok > hr:
        last_ok, bad = hr, True
        why_cap = "capped at %.0f%% of the fleet knee (headroom); " % (100 * cfg["knee_headroom"])
    else:
        why_cap = ""
    if last_ok == 0.0:
        out.update(rate=0.0, why="A's promise is not met even at 1%% of the knee (%.3f r/s): its floor is above the target" % rows[0]["rate"])
    elif not bad:
        out.update(rate=last_ok, why=why_cap + "meets A's promise up to 99% of the fleet knee")
    else:
        out.update(rate=last_ok, why=why_cap + "A's TTFT/TPOT promise holds up to this rate on the mixed shape (1% of knee steps)")
    return out


# --------------------------------------------------------------------------- token-bucket simulation
def lognormal(rng, mean, cv):
    if cv <= 0:
        return mean
    s2 = math.log(1.0 + cv * cv)
    return rng.lognormvariate(math.log(mean) - s2 / 2.0, math.sqrt(s2))


def gen_own(cls, rate, horizon, seed, idx):
    """Poisson stream of one class's own requests: [(t, il, ol, hit, origin)]. Common random numbers:
    the i-th request's sizes are the same at any rate."""
    rng = random.Random(seed * 1009 + idx)
    ev, t = [], 0.0
    while rate > 0:
        t += rng.expovariate(1.0) / rate
        if t >= horizon:
            break
        il = max(1.0, lognormal(rng, cls["il"], cls.get("il_cv", 1.0)))
        ol = max(1.0, lognormal(rng, cls["ol"], cls.get("ol_cv", 0.5)))
        ev.append((t, il, ol, cls.get("hit", 0.0), cls["name"]))
    return ev


def bucket(events, L_req, L_in, L_unc, window, size_limit=None):
    """Router token bucket (plan.md 2.1): capacity rate x window, starts full, a request is admitted
    if every dimension's level >= its cost; admit deducts; demoted requests take nothing."""
    cap = [L_req * window, L_in * window, L_unc * window]
    rate = [L_req, L_in, L_unc]
    lvl = list(cap)
    last = 0.0
    adm, dem = [], []
    for e in events:
        t, il, ol, hit, _ = e
        dt = t - last
        last = t
        for d in range(3):
            lvl[d] = min(cap[d], lvl[d] + rate[d] * dt)
        cost = (1.0, il, il * (1.0 - hit))
        if all(lvl[d] >= cost[d] for d in range(3)) and (size_limit is None or il <= size_limit):
            for d in range(3):
                lvl[d] -= cost[d]
            adm.append(e)
        else:
            dem.append(e)
    return adm, dem


def flow_stats(ev, horizon):
    """Rate and mean shape of an event list."""
    n = len(ev)
    if n == 0:
        return {"rate": 0.0, "il": 0.0, "ol": 0.0, "hit": 0.0, "il2": 0.0, "n": 0}
    sil = sum(e[1] for e in ev)
    return {"rate": n / horizon, "il": sil / n, "ol": sum(e[2] for e in ev) / n,
            "hit": (sum(e[1] * e[3] for e in ev) / sil) if sil else 0.0,
            "il2": sum(e[1] ** 2 for e in ev) / n, "n": n}


def mix_of(stats_list):
    """Blend flows (rate-weighted): mean IL, OL, token-weighted hit, and the spread (cv) of the IL."""
    tot = sum(s["rate"] for s in stats_list)
    if tot <= 0:
        return None
    il = sum(s["rate"] * s["il"] for s in stats_list) / tot
    ol = sum(s["rate"] * s["ol"] for s in stats_list) / tot
    hit = sum(s["rate"] * s["il"] * s["hit"] for s in stats_list) / (tot * il) if il else 0.0
    m2 = sum(s["rate"] * s["il2"] for s in stats_list) / tot
    cv = math.sqrt(max(m2 - il * il, 0.0)) / il if il else 0.0
    return {"rate": tot, "il": il, "ol": ol, "hit": hit, "cv": cv}


def cascade(classes, offered_rate, limits, cfg, horizon):
    """A -> B -> C. limits: {c: req/s}. offered_rate: {c: own offered req/s}. Returns per class
    {offered, admitted, demoted events+stats, token limits}."""
    bk = cfg["bucket"]
    res, carry = {}, []
    for i, c in enumerate(CLASSES):
        own = gen_own(dict(classes[c], name=c), offered_rate[c], horizon, bk["seed"], i)
        if bk["demoted_metered_in_lower"] or not carry:
            offered = sorted(own + carry, key=lambda e: e[0])
            passthru = []
        else:  # demoted requests are not metered against the lower class (router doc reading, plan 2.1)
            offered = own
            passthru = carry
        os_ = flow_stats(offered, horizon)
        L = limits[c]
        L_in, L_unc = L * os_["il"], L * os_["il"] * (1.0 - os_["hit"])
        adm, dem = bucket(offered, max(L, 1e-12), max(L_in, 1e-9), max(L_unc, 1e-9), bk["rate_window_s"])
        adm = sorted(adm + passthru, key=lambda e: e[0])
        res[c] = {"limit_req": L, "limit_in": L_in, "limit_unc": L_unc,
                  "offered": os_, "admitted": flow_stats(adm, horizon), "demoted": flow_stats(dem, horizon),
                  "adm_ev": adm}
        carry = dem
    return res


def horizon_for(rates, bk):
    tot = max(sum(rates.values()), 1e-6)
    return min(bk["sim_seconds"], bk["max_events"] / tot)


# --------------------------------------------------------------------------- the planner
def plan(classes, engine, cfg, log=lambda *a: None):
    bk, caps = cfg["bucket"], cfg["caps"]
    demand = {c: classes[c]["rate"] for c in CLASSES}
    horizon = horizon_for({c: max(demand[c], 1e-3) * 4 for c in CLASSES}, bk)
    L = dict(demand)
    hist, props = [], []
    R = None
    for it in range(cfg["iterations"]):
        # worst case: every class offers at least worst_factor x its limit
        offered = {c: max(demand[c], bk["worst_factor"] * L[c]) for c in CLASSES}
        sim = cascade(classes, offered, L, cfg, horizon_for(offered, bk))
        hz = horizon_for(offered, bk)
        mix = mix_of([flow_stats(sim[c]["adm_ev"], hz) for c in CLASSES])
        if mix is None:  # nothing admitted (all limits 0): price the offered mix instead
            mix = mix_of([sim[c]["offered"] for c in CLASSES])
        if mix is None:
            raise RuntimeError("no offered traffic: check the demand")
        cv = cfg["assume"]["prompt_cv"] if cfg["assume"].get("prompt_cv") else mix["cv"]
        mix["cv"] = cv
        ceil = ceiling(engine, mix, cfg)
        R = ceil["rate"]
        nl = {}
        if R <= 0.0:
            nl = {c: 0.0 for c in CLASSES}
            hist.append({"iter": it + 1, "ceiling": R, "limits": dict(nl), "change": 0.0,
                         "mix": {k: mix[k] for k in ("il", "ol", "hit", "cv")}})
            log("  it %d: ceiling 0: A's promise cannot be met on this mix" % (it + 1))
            L = nl
            break
        nl["A"] = min(demand["A"], caps["A"] * R)
        if cfg["limit_fill"]:
            nl["B"] = max(0.0, caps["AB"] * R - nl["A"])
            nl["C"] = max(0.0, R - nl["A"] - nl["B"])
        else:
            exA = max(0.0, demand["A"] - nl["A"])
            nl["B"] = max(0.0, min(demand["B"] + exA, caps["AB"] * R - nl["A"]))
            exB = max(0.0, demand["B"] + exA - nl["B"])
            nl["C"] = max(0.0, min(demand["C"] + exB, R - nl["A"] - nl["B"]))
        props.append(dict(nl))
        change = max(abs(nl[c] - L[c]) / max(L[c], 1e-9, nl[c]) for c in CLASSES)
        hist.append({"iter": it + 1, "ceiling": R, "limits": dict(nl), "change": change,
                     "mix": {k: mix[k] for k in ("il", "ol", "hit", "cv")}})
        log("  it %d: ceiling %.3f r/s, limits A %.3f B %.3f C %.3f (change %.1f%%)" % (
            it + 1, R, nl["A"], nl["B"], nl["C"], 100 * change))
        L = {c: 0.5 * L[c] + 0.5 * nl[c] for c in CLASSES} if it < cfg["iterations"] - 1 else nl
        if change < cfg["tolerance"]:
            L = nl
            break
    converged = hist[-1]["change"] < cfg["tolerance"]
    note = None
    if not converged and R > 0.0 and len(props) >= 2:
        # the engine's ceiling is a step function of the mix (1% knee steps, TPOT buckets): the fixed
        # point can be a 2-cycle. Take the elementwise minimum of the last proposals (conservative).
        tail = props[-4:]
        L = {c: min(p[c] for p in tail) for c in CLASSES}
        note = "iteration did not settle (oscillating): limits are the minimum of the last %d proposals" % len(tail)
        log("  " + note)
    out = {"ceiling": ceil, "limits": L, "iterations": hist, "converged": converged, "demand": demand, "note": note,
           "guard_scale": 1.0, "limits_before_guard": dict(L), "scenarios": {}}
    if R <= 0.0:
        out["engine_flags"] = sorted(engine.flags)
        return out

    def evaluate(Lx):
        scs = {}
        for name, off in (("demand", dict(demand)),
                          ("worst", {c: max(demand[c], bk["worst_factor"] * Lx[c]) for c in CLASSES}),
                          ("flood", {c: max(demand[c], bk["flood_factor"] * Lx[c]) for c in CLASSES})):
            hz = horizon_for(off, bk)
            sim = cascade(classes, off, Lx, cfg, hz)
            mix = mix_of([flow_stats(sim[c]["adm_ev"], hz) for c in CLASSES])
            if mix is None:
                continue
            if cfg["assume"].get("prompt_cv"):
                mix["cv"] = cfg["assume"]["prompt_cv"]
            a_at = engine.price(mix["il"], mix["ol"], mix["hit"], ["%.4fr/s" % mix["rate"]], mix["cv"])
            row = a_at["rows"][0] if a_at["rows"] else {}
            scs[name] = {
                "offered": off, "total_admitted_rate": mix["rate"], "mix": {k: mix[k] for k in ("il", "ol", "hit", "cv")},
                "knee": a_at["knee"], "share_of_knee": (mix["rate"] / a_at["knee"]) if a_at["knee"] else None,
                "ttft_p_ms": None if row.get("ttft_s") is None else row["ttft_s"] * 1000.0,
                "tpot_p_ms": None if row.get("tpot_s") is None else row["tpot_s"] * 1000.0,
                "ttft_why": row.get("ttft_why"), "tpot_why": row.get("tpot_why"),
                "meets": bool(row) and meets(row, cfg["target"], ceil["ttft_priced"]),
                "classes": {c: {k: sim[c][k] for k in ("limit_req", "limit_in", "limit_unc")} |
                            {"offered_rate": sim[c]["offered"]["rate"], "admitted_rate": sim[c]["admitted"]["rate"],
                             "demoted_rate": sim[c]["demoted"]["rate"],
                             "admitted_il": sim[c]["admitted"]["il"], "demoted_il": sim[c]["demoted"]["il"]}
                            for c in CLASSES}}
        return scs

    # guard: A's promise must hold in every scenario (at the demand, every class 1.25x over its limit,
    # and a flood); the mix differs between them and the engine's figures are step-like, so scale all
    # limits down by 5% until it does (a limit set that holds only at one mix is no commitment).
    scale = 1.0
    for _ in range(cfg["guard_steps"] + 1):
        Ls = {c: L[c] * scale for c in CLASSES}
        out["scenarios"] = evaluate(Ls)
        if not bk["demoted_metered_in_lower"] or all(sc["meets"] for sc in out["scenarios"].values()):
            break
        scale *= 0.95
        log("  guard: a scenario misses A's promise; scaling every limit to %.0f%% of the fixed point" % (100 * scale))
    out["guard_scale"] = scale
    out["limits"] = {c: L[c] * scale for c in CLASSES}
    out["engine_flags"] = sorted(engine.flags)
    return out


# --------------------------------------------------------------------------- config and report
def deep_merge(a, b):
    r = dict(a)
    for k, v in (b or {}).items():
        r[k] = deep_merge(r[k], v) if isinstance(v, dict) and isinstance(r.get(k), dict) else v
    return r


def demand_from_recording(base, split, size, scale, cv, total_rate=None):
    """Synthetic A/B/C demand from the recording's measured load: rate fractions `split`, relative
    mean-IL multipliers `size` (normalised so the rate-weighted mean IL equals the recording's)."""
    w = {c: split[c] / sum(split.values()) for c in CLASSES}
    norm = sum(w[c] * size[c] for c in CLASSES)
    total = total_rate if total_rate else base["rate"] * scale
    return {c: {"rate": total * w[c], "il": base["il"] * size[c] / norm, "il_cv": cv,
                "ol": base["ol"] * size[c] / norm, "ol_cv": 0.5, "hit": base["hit"]} for c in CLASSES}


def parse_kv(s, cast=float):
    return {k: cast(v) for k, v in (p.split(":") for p in s.split(","))}


def report(res, base, cfg, classes, recording):
    n = cfg["epp_replicas"]
    if not res["scenarios"]:
        return "\n".join(["limit-planner PROTOTYPE -- ESTIMATES, NOT A GUARANTEE",
                          "NO LIMITS: A's promise cannot be met on this fleet and mix (%s)." % res["ceiling"]["why"],
                          "engine flags: " + ", ".join(res["engine_flags"])])
    wc, dm = res["scenarios"]["worst"], res["scenarios"]["demand"]
    P = []
    P.append("limit-planner PROTOTYPE -- ESTIMATES, OUTSIDE THE PLANNER'S VALIDATED REGION; NOT A GUARANTEE")
    f = base["fleet"]
    P.append("recording %s: %s, %dP+%dD, window %s .. %s" % (os.path.basename(recording), base["model"], f["prefill"], f["decode"], base["window"][0], base["window"][1]))
    t = cfg["target"]
    P.append("A's promise: TTFT p%d <= %g ms, TPOT p%d <= %g ms (below the router's flow-control onset)" % (t["ttft_pct"], t["ttft_ms"], t["tpot_pct"], t["tpot_ms"]))
    ce = res["ceiling"]
    P.append("ceiling (largest total admitted rate of the final mix meeting A's promise): %.3f r/s  [fleet knee %s, prefill knee %s, decode knee %s]" % (
        ce["rate"], fmt(ce["knee"]), fmt(ce["prefill_knee"]), fmt(ce["decode_knee"])))
    P.append("  " + ce["why"])
    if not ce["ttft_priced"]:
        P.append("  !! TTFT NOT PRICED by the engine for this recording (no prefill speed learned): the ceiling uses TPOT only. Pass --assume-vp/--assume-a (placeholders) to price TTFT.")
    P.append("caps (fraction of ceiling): A <= %g, A+B <= %g;  B/C limits %s;  bucket window %g s (ASSUMED);  demoted metered in lower class: %s" % (
        cfg["caps"]["A"], cfg["caps"]["AB"], "fill the capacity under the caps" if cfg["limit_fill"] else "capped by demand",
        cfg["bucket"]["rate_window_s"], cfg["bucket"]["demoted_metered_in_lower"]))
    P.append("converged: %s after %d iterations%s" % (res["converged"], len(res["iterations"]), ("; " + res["note"]) if res.get("note") else ""))
    if res["guard_scale"] < 1.0:
        P.append("guard: A's promise missed in a scenario at the fixed point; every limit scaled to %.0f%% of it" % (100 * res["guard_scale"]))
    if not cfg["bucket"]["demoted_metered_in_lower"]:
        P.append("!! demoted requests bypass the lower classes' buckets in this run: a flood of A adds on top of B and C's limits, so these limits do NOT bound the total load (no guard applied)")
    P.append("")
    hdr = "%-3s %9s %12s %12s %9s %9s %8s %8s" % ("cls", "req/s", "input tok/s", "uncach tok/s", "demand", "adm@dem", "demoted", "adm@lim")
    P.append(hdr + "   (totals over the fleet)")
    for c in CLASSES:
        w, d = wc["classes"][c], dm["classes"][c]
        P.append("%-3s %9.3f %12.0f %12.0f %9.3f %9.3f %8.3f %8.3f" % (
            c, res["limits"][c], w["limit_in"], w["limit_unc"], res["demand"][c], d["admitted_rate"], d["demoted_rate"], w["admitted_rate"]))
    if n > 1:
        P.append("per EPP replica (each router replica holds its own bucket; %d replicas, even split assumed):" % n)
        for c in CLASSES:
            w = wc["classes"][c]
            P.append("%-3s %9.3f %12.0f %12.0f" % (c, res["limits"][c] / n, w["limit_in"] / n, w["limit_unc"] / n))
    P.append("")
    for name, sc in (("at the demand", dm), ("worst case, every class offers 1.25x its limit", wc),
                     ("flood, every class offers 4x its limit", res["scenarios"].get("flood", wc))):
        P.append("A's figures %s: total admitted %.3f r/s (%s of the fleet knee); mix IL %.0f OL %.0f hit %.2f cv %.2f" % (
            name, sc["total_admitted_rate"], pct(sc["share_of_knee"]), sc["mix"]["il"], sc["mix"]["ol"], sc["mix"]["hit"], sc["mix"]["cv"]))
        P.append("    TTFT p%d %s ms | TPOT p%d %s ms | promise %s" % (
            t["ttft_pct"], fmt(sc["ttft_p_ms"], sc["ttft_why"]), t["tpot_pct"], fmt(sc["tpot_p_ms"], sc["tpot_why"]),
            "MET" if sc["meets"] else "NOT MET"))
    for c in CLASSES:  # a request larger than the bucket's capacity (limit x window) can never be admitted
        cv = classes[c].get("il_cv", 1.0)
        s2 = math.log(1.0 + cv * cv)
        p95 = math.exp(math.log(classes[c]["il"]) - s2 / 2.0 + 1.645 * math.sqrt(s2))
        capt = wc["classes"][c]["limit_in"] * cfg["bucket"]["rate_window_s"]
        if capt < p95:
            P.append("!! class %s: input-token bucket capacity %.0f tokens (limit x %g s window) is below its own p95 prompt %.0f tokens: the larger prompts can never be admitted (raise the window or the limit)" % (
                c, capt, cfg["bucket"]["rate_window_s"], p95))
    P.append("B, C: service-side TTFT/TPOT same as A at the same mix (shared stack); router queue wait NOT priced (lower bound 0 s); no guarantee.")
    P.append("engine flags: " + ", ".join(res["engine_flags"]))
    P.append("class inputs (mean): " + "; ".join("%s rate %.3g IL %.0f(cv %.1f) OL %.0f hit %.2f" % (
        c, classes[c]["rate"], classes[c]["il"], classes[c].get("il_cv", 1.0), classes[c]["ol"], classes[c].get("hit", 0.0)) for c in CLASSES))
    return "\n".join(P)


def fmt(v, why=None):
    return ("n/a(%s)" % why if why else "n/a") if v is None else "%.4g" % v


def pct(v):
    return "n/a" if v is None else "%.0f%%" % (100 * v)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--recording", required=True)
    ap.add_argument("--config", help="JSON file; keys as DEFAULTS plus classes{A,B,C:{rate,il,il_cv,ol,ol_cv,hit}}")
    ap.add_argument("--demand-from-recording", action="store_true")
    ap.add_argument("--split", default="A:0.2,B:0.3,C:0.5", help="rate fractions of the recorded load")
    ap.add_argument("--size", default="A:0.5,B:1,C:2", help="relative mean IL/OL per class")
    ap.add_argument("--scale", type=float, default=1.0, help="multiply the recorded load")
    ap.add_argument("--total-rate", type=float, help="total offered r/s (instead of the recorded load)")
    ap.add_argument("--il-cv", type=float, default=1.0)
    ap.add_argument("--assume-vp", type=float)
    ap.add_argument("--assume-a")
    ap.add_argument("--flow-control", choices=("on", "off"))
    ap.add_argument("--caps", help="A:0.5,AB:0.8")
    ap.add_argument("--ttft-ms", type=float)
    ap.add_argument("--tpot-ms", type=float)
    ap.add_argument("--epp-replicas", type=int)
    ap.add_argument("--no-fill", action="store_true")
    ap.add_argument("--demoted-skip-lower-bucket", action="store_true")
    ap.add_argument("--binary")
    ap.add_argument("--json", help="write the full result here")
    ap.add_argument("-q", "--quiet", action="store_true")
    a = ap.parse_args(argv)

    cfg = copy.deepcopy(DEFAULTS)
    user = {}
    if a.config:
        with open(a.config) as f:
            user = json.load(f)
    cfg = deep_merge(cfg, {k: v for k, v in user.items() if k != "classes"})
    if a.assume_vp: cfg["assume"]["vp"] = a.assume_vp
    if a.assume_a: cfg["assume"]["a"] = a.assume_a
    if a.flow_control: cfg["assume"]["flow_control"] = a.flow_control
    if a.caps: cfg["caps"].update(parse_kv(a.caps))
    if a.ttft_ms: cfg["target"]["ttft_ms"] = a.ttft_ms
    if a.tpot_ms: cfg["target"]["tpot_ms"] = a.tpot_ms
    if a.epp_replicas: cfg["epp_replicas"] = a.epp_replicas
    if a.no_fill: cfg["limit_fill"] = False
    if a.demoted_skip_lower_bucket: cfg["bucket"]["demoted_metered_in_lower"] = False
    if a.binary: cfg["binary"] = a.binary

    eng = Engine(cfg, a.recording)
    base = eng.baseline()
    log = (lambda *x: None) if a.quiet else (lambda s: print(s, file=sys.stderr))
    if user.get("classes"):
        classes = user["classes"]
        for c in CLASSES:
            classes[c].setdefault("hit", 0.0)
    elif a.demand_from_recording:
        classes = demand_from_recording(base, parse_kv(a.split), parse_kv(a.size), a.scale, a.il_cv, a.total_rate)
    else:
        ap.error("give --config with classes, or --demand-from-recording")
    log("recording load: %.3f r/s, IL %.0f OL %.0f hit %.2f" % (base["rate"], base["il"], base["ol"], base["hit"]))
    res = plan(classes, eng, cfg, log)
    res["engine_calls"] = {"run": eng.calls, "cached": eng.hits}
    print(report(res, base, cfg, classes, a.recording))
    if a.json:
        with open(a.json, "w") as f:
            json.dump({"recording": a.recording, "base": base, "config": cfg, "classes": classes, "result": res}, f, indent=1, default=str)
    return 0


if __name__ == "__main__":
    sys.exit(main())
