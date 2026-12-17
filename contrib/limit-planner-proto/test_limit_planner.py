#!/usr/bin/env python3
"""Unit tests for the limit-planner prototype (no planner binary needed: a fake engine)."""
import copy
import math
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import limit_planner as lp  # noqa: E402


def cfg():
    return copy.deepcopy(lp.DEFAULTS)


class FakeEngine:
    """knee = KNEE_TOKENS / il r/s; TTFT grows with utilisation; TPOT = 20ms + 30ms x utilisation."""
    KNEE_TOKENS = 100000.0

    def __init__(self, ttft_priced=True, ttft_base=0.5, tpot_base=0.02):
        self.flags, self.calls, self.hits = set(), 0, 0
        self.ttft_priced, self.ttft_base, self.tpot_base = ttft_priced, ttft_base, tpot_base
        self.seen = []

    def price(self, il, ol, hit, loads, cv):
        self.seen.append((il, ol, hit, cv))
        knee = self.KNEE_TOKENS / il
        rows = []
        for ld in loads:
            rate = knee * float(ld[:-1]) / 100.0 if ld.endswith("%") else float(ld[:-3])
            u = rate / knee
            sat = u >= 1.0
            rows.append({"rate": rate, "ttft_s": None if (sat or not self.ttft_priced) else self.ttft_base / (1 - u) ** 0.5,
                         "tpot_s": None if sat else self.tpot_base + 0.03 * u,
                         "ttft_why": "Saturated" if sat else None, "tpot_why": "Saturated" if sat else None, "flags": []})
        return {"knee": knee, "prefill_knee": knee * 2, "decode_knee": knee, "rows": rows, "flags": [], "verdict": "", "load_shape": None}


class Bucket(unittest.TestCase):
    def cls(self, rate=5.0, il=1000.0, cv=1.0):
        return {"name": "X", "rate": rate, "il": il, "il_cv": cv, "ol": 100.0, "hit": 0.0}

    def test_generous_limits_admit_everything(self):
        ev = lp.gen_own(self.cls(), 5.0, 600.0, 1, 0)
        adm, dem = lp.bucket(ev, 50.0, 1e6, 1e6, 10.0)
        self.assertEqual(len(adm) + len(dem), len(ev))
        self.assertEqual(len(dem), 0)

    def test_conservation_and_demoted_take_no_tokens(self):
        ev = lp.gen_own(self.cls(), 5.0, 600.0, 1, 0)
        adm, dem = lp.bucket(ev, 2.0, 2000.0, 2000.0, 10.0)
        self.assertEqual(len(adm) + len(dem), len(ev))
        # admitted tokens never exceed the bucket's supply: capacity + refill over the horizon
        sup = 2000.0 * 10.0 + 2000.0 * ev[-1][0]
        self.assertLessEqual(sum(e[1] for e in adm), sup + 1e-6)

    def test_half_limit_admits_about_half_the_tokens_and_small_ones_first(self):
        ev = lp.gen_own(self.cls(), 5.0, 3000.0, 1, 0)
        st = lp.flow_stats(ev, 3000.0)
        L_in = 0.5 * st["rate"] * st["il"]
        adm, dem = lp.bucket(ev, 1e6, L_in, 1e9, 10.0)
        a = lp.flow_stats(adm, 3000.0)
        self.assertAlmostEqual(a["rate"] * a["il"] / L_in, 1.0, delta=0.06)  # token limit binds
        self.assertLess(a["il"], st["il"])                                    # admitted flow is lighter
        d = lp.flow_stats(dem, 3000.0)
        self.assertGreater(d["il"], st["il"])                                 # demoted flow is heavier

    def test_request_rate_dimension_binds(self):
        ev = lp.gen_own(self.cls(), 5.0, 3000.0, 1, 0)
        adm, _ = lp.bucket(ev, 2.0, 1e9, 1e9, 10.0)
        self.assertAlmostEqual(len(adm) / 3000.0, 2.0, delta=0.15)

    def test_uncached_dimension_uses_hit(self):
        c = dict(self.cls(), hit=0.5)
        ev = lp.gen_own(c, 5.0, 3000.0, 1, 0)
        st = lp.flow_stats(ev, 3000.0)
        L_unc = 0.5 * st["rate"] * st["il"] * 0.5
        adm, _ = lp.bucket(ev, 1e6, 1e9, L_unc, 10.0)
        a = lp.flow_stats(adm, 3000.0)
        self.assertAlmostEqual(a["rate"] * a["il"] * 0.5 / L_unc, 1.0, delta=0.06)

    def test_common_random_numbers(self):
        e1 = lp.gen_own(self.cls(), 2.0, 1000.0, 1, 0)
        e2 = lp.gen_own(self.cls(), 4.0, 1000.0, 1, 0)
        n = min(len(e1), len(e2), 200)
        self.assertEqual([round(e[1], 6) for e in e1[:n]], [round(e[1], 6) for e in e2[:n]])
        self.assertAlmostEqual(e1[0][0], 2 * e2[0][0], places=9)

    def test_size_mean_and_cv(self):
        ev = lp.gen_own(self.cls(rate=50, il=2000.0, cv=1.0), 50.0, 2000.0, 3, 0)
        st = lp.flow_stats(ev, 2000.0)
        self.assertAlmostEqual(st["il"] / 2000.0, 1.0, delta=0.05)
        cv = math.sqrt(st["il2"] - st["il"] ** 2) / st["il"]
        self.assertAlmostEqual(cv, 1.0, delta=0.15)


class Cascade(unittest.TestCase):
    def classes(self):
        return {c: {"rate": r, "il": il, "il_cv": 0.5, "ol": 100.0, "ol_cv": 0.3, "hit": 0.0}
                for c, r, il in (("A", 1.0, 1000.0), ("B", 2.0, 2000.0), ("C", 3.0, 4000.0))}

    def test_excess_flows_down_and_c_drops(self):
        c = cfg()
        cl = self.classes()
        off = {k: cl[k]["rate"] for k in lp.CLASSES}
        L = {"A": 0.5, "B": 1.0, "C": 1.0}
        hz = 1500.0
        res = lp.cascade(cl, off, L, c, hz)
        a, b, cc = res["A"], res["B"], res["C"]
        # B's offered = its own + A's demoted; C's offered = its own + B's demoted
        self.assertAlmostEqual(b["offered"]["rate"], 2.0 + a["demoted"]["rate"], delta=0.05)
        self.assertAlmostEqual(cc["offered"]["rate"], 3.0 + b["demoted"]["rate"], delta=0.05)
        self.assertAlmostEqual(a["admitted"]["rate"] + a["demoted"]["rate"], a["offered"]["rate"], places=9)
        self.assertGreater(cc["demoted"]["rate"], 0)  # dropped
        self.assertLessEqual(a["admitted"]["rate"], 0.5 * 1.05)

    def test_demoted_skip_lower_bucket(self):
        c = cfg()
        c["bucket"]["demoted_metered_in_lower"] = False
        cl = self.classes()
        off = {k: cl[k]["rate"] for k in lp.CLASSES}
        res = lp.cascade(cl, off, {"A": 0.5, "B": 0.1, "C": 0.1}, c, 1500.0)
        # B's bucket meters only its own requests; demoted A is admitted to B regardless
        self.assertGreater(res["B"]["admitted"]["rate"], res["A"]["demoted"]["rate"] * 0.99)

    def test_horizon_caps_events(self):
        bk = cfg()["bucket"]
        self.assertAlmostEqual(lp.horizon_for({"A": 1000.0, "B": 0, "C": 0}, bk), bk["max_events"] / 1000.0)
        self.assertEqual(lp.horizon_for({"A": 1.0}, bk), bk["sim_seconds"])


class Mix(unittest.TestCase):
    def test_mix_weights_and_cv(self):
        a = {"rate": 1.0, "il": 1000.0, "ol": 100.0, "hit": 0.5, "il2": 1000.0 ** 2, "n": 10}
        b = {"rate": 3.0, "il": 3000.0, "ol": 300.0, "hit": 0.0, "il2": 3000.0 ** 2, "n": 30}
        m = lp.mix_of([a, b])
        self.assertAlmostEqual(m["il"], 2500.0)
        self.assertAlmostEqual(m["ol"], 250.0)
        self.assertAlmostEqual(m["hit"], 1000.0 * 0.5 / (4 * 2500.0))  # token-weighted
        mean2 = (1 * 1000.0 ** 2 + 3 * 3000.0 ** 2) / 4
        self.assertAlmostEqual(m["cv"], math.sqrt(mean2 - 2500.0 ** 2) / 2500.0)

    def test_empty(self):
        self.assertIsNone(lp.mix_of([{"rate": 0.0, "il": 0, "ol": 0, "hit": 0, "il2": 0}]))

    def test_demand_from_recording_preserves_mean(self):
        base = {"rate": 4.0, "il": 8000.0, "ol": 100.0, "hit": 0.2}
        cl = lp.demand_from_recording(base, {"A": 2, "B": 3, "C": 5}, {"A": 0.5, "B": 1, "C": 2}, 1.0, 1.0)
        tot = sum(cl[c]["rate"] for c in lp.CLASSES)
        self.assertAlmostEqual(tot, 4.0)
        self.assertAlmostEqual(sum(cl[c]["rate"] * cl[c]["il"] for c in lp.CLASSES) / tot, 8000.0)
        self.assertAlmostEqual(sum(cl[c]["rate"] * cl[c]["ol"] for c in lp.CLASSES) / tot, 100.0)
        self.assertLess(cl["A"]["il"], cl["B"]["il"])
        cl2 = lp.demand_from_recording(base, {"A": 1, "B": 1, "C": 1}, {"A": 1, "B": 1, "C": 1}, 1.0, 1.0, total_rate=9.0)
        self.assertAlmostEqual(sum(cl2[c]["rate"] for c in lp.CLASSES), 9.0)


class Meets(unittest.TestCase):
    T = {"ttft_ms": 2000.0, "ttft_pct": 95, "tpot_ms": 50.0, "tpot_pct": 95}

    def row(self, ttft=1.0, tpot=0.03, flags=()):
        return {"rate": 1, "ttft_s": ttft, "tpot_s": tpot, "flags": list(flags)}

    def test_basic(self):
        self.assertTrue(lp.meets(self.row(), self.T, True))
        self.assertFalse(lp.meets(self.row(ttft=2.5), self.T, True))
        self.assertFalse(lp.meets(self.row(tpot=0.06), self.T, True))
        self.assertFalse(lp.meets(self.row(ttft=None), self.T, True))
        self.assertTrue(lp.meets(self.row(ttft=None), self.T, False))  # TTFT not priced: TPOT only

    def test_flow_control_onset_is_a_miss(self):
        self.assertFalse(lp.meets(self.row(flags=["AboveFlowControlOnset"]), self.T, True))
        self.assertTrue(lp.meets(self.row(flags=["AboveFlowControlOnset"]), self.T, False))

    def test_saturated_row(self):
        self.assertFalse(lp.meets(self.row(ttft=None, tpot=None), self.T, True))


class Ceiling(unittest.TestCase):
    def mix(self, il=1000.0):
        return {"il": il, "ol": 100.0, "hit": 0.0, "cv": 1.0}

    def test_ttft_binds_before_knee(self):
        c = cfg()
        c["knee_headroom"] = 1.0
        out = lp.ceiling(FakeEngine(), self.mix(), c)
        knee = 100.0
        # ttft = 0.5/sqrt(1-u) <= 2.0  ->  u <= 1 - 1/16 = 0.9375
        self.assertAlmostEqual(out["rate"] / knee, 0.9375, delta=0.011)
        self.assertTrue(out["ttft_priced"])

    def test_headroom_caps(self):
        c = cfg()  # 0.85
        out = lp.ceiling(FakeEngine(), self.mix(), c)
        self.assertAlmostEqual(out["rate"], 0.85 * 100.0, places=6)
        self.assertIn("headroom", out["why"])

    def test_tpot_binds(self):
        c = cfg()
        c["knee_headroom"] = 1.0
        out = lp.ceiling(FakeEngine(ttft_priced=True, tpot_base=0.035), self.mix(), c)  # 35+30u <= 50 -> u<=0.5
        self.assertAlmostEqual(out["rate"] / 100.0, 0.5, delta=0.011)

    def test_not_met_at_trickle(self):
        c = cfg()
        out = lp.ceiling(FakeEngine(ttft_base=3.0), self.mix(), c)  # floor 3 s > 2 s
        self.assertEqual(out["rate"], 0.0)
        self.assertIn("floor", out["why"])

    def test_ttft_unpriced_uses_tpot_only(self):
        c = cfg()
        c["knee_headroom"] = 1.0
        out = lp.ceiling(FakeEngine(ttft_priced=False), self.mix(), c)
        self.assertFalse(out["ttft_priced"])
        self.assertAlmostEqual(out["rate"] / 100.0, 0.98, delta=0.011)  # up to 99% of the knee (saturation at 100%)

    def test_single_engine_call(self):
        e = FakeEngine()
        lp.ceiling(e, self.mix(), cfg())
        self.assertEqual(len(e.seen), 1)


class Plan(unittest.TestCase):
    def classes(self, ra=1.0, rb=2.0, rc=3.0):
        return {c: {"rate": r, "il": 1000.0, "il_cv": 0.3, "ol": 100.0, "ol_cv": 0.2, "hit": 0.0}
                for c, r in (("A", ra), ("B", rb), ("C", rc))}

    def run_plan(self, classes, **over):
        c = cfg()
        c["bucket"]["sim_seconds"] = 600.0
        c.update(over)
        e = FakeEngine()
        return lp.plan(classes, e, c), e, c

    def test_fill_limits_sum_to_ceiling_and_respect_caps(self):
        res, e, c = self.run_plan(self.classes())
        R = res["ceiling"]["rate"]
        L = res["limits"]
        self.assertAlmostEqual(L["A"], min(1.0, c["caps"]["A"] * R), places=6)
        self.assertAlmostEqual(L["A"] + L["B"], c["caps"]["AB"] * R, places=6)
        self.assertAlmostEqual(L["A"] + L["B"] + L["C"], R, places=6)
        self.assertTrue(res["converged"])

    def test_a_limit_is_capped_when_demand_is_large(self):
        res, _, c = self.run_plan(self.classes(ra=500.0, rb=1.0, rc=1.0))
        R = res["ceiling"]["rate"]
        self.assertAlmostEqual(res["limits"]["A"], c["caps"]["A"] * R, places=6)

    def test_worst_case_meets_the_promise(self):
        res, _, _ = self.run_plan(self.classes())
        self.assertTrue(res["scenarios"]["worst"]["meets"])
        self.assertTrue(res["scenarios"]["demand"]["meets"])
        # worst case admits about the ceiling
        w = res["scenarios"]["worst"]
        self.assertAlmostEqual(w["total_admitted_rate"], res["ceiling"]["rate"], delta=0.15 * res["ceiling"]["rate"])

    def test_no_fill_limits_follow_demand(self):
        res, _, _ = self.run_plan(self.classes(ra=0.5, rb=0.5, rc=0.5), limit_fill=False)
        L = res["limits"]
        self.assertAlmostEqual(L["A"], 0.5, places=6)
        self.assertLessEqual(L["B"], 0.5 + 1e-6 + (0.5 - L["A"]))
        self.assertLessEqual(L["A"] + L["B"] + L["C"], res["ceiling"]["rate"] + 1e-9)

    def test_heavier_classes_lower_the_ceiling(self):
        light, _, _ = self.run_plan(self.classes())
        heavy_cl = self.classes()
        for k in heavy_cl:
            heavy_cl[k]["il"] = 4000.0
        heavy, _, _ = self.run_plan(heavy_cl)
        self.assertLess(heavy["ceiling"]["rate"], light["ceiling"]["rate"] * 0.5)

    def test_unattainable_promise_gives_zero_limits(self):
        c = cfg()
        c["bucket"]["sim_seconds"] = 300.0
        e = FakeEngine(ttft_base=3.0)
        res = lp.plan(self.classes(), e, c)
        self.assertEqual(res["ceiling"]["rate"], 0.0)
        self.assertEqual(sum(res["limits"].values()), 0.0)


class StrictAtRate(FakeEngine):
    """Passes the ceiling sweep (loads in %) but misses TPOT when asked at an absolute rate above thr."""
    def __init__(self, thr):
        super().__init__()
        self.thr = thr

    def price(self, il, ol, hit, loads, cv):
        out = super().price(il, ol, hit, loads, cv)
        if loads and loads[0].endswith("r/s"):
            for r in out["rows"]:
                if r["rate"] > self.thr:
                    r["tpot_s"] = 0.06
        return out


class Guard(unittest.TestCase):
    def test_guard_scales_limits_until_every_scenario_meets(self):
        c = cfg()
        c["bucket"]["sim_seconds"] = 400.0
        cl = Plan().classes()
        res = lp.plan(cl, StrictAtRate(thr=70.0), c)
        self.assertLess(res["guard_scale"], 1.0)
        self.assertTrue(all(sc["meets"] for sc in res["scenarios"].values()))
        for k in lp.CLASSES:
            self.assertAlmostEqual(res["limits"][k], res["limits_before_guard"][k] * res["guard_scale"], places=9)

    def test_no_guard_when_all_meet(self):
        c = cfg()
        c["bucket"]["sim_seconds"] = 400.0
        res = lp.plan(Plan().classes(), FakeEngine(), c)
        self.assertEqual(res["guard_scale"], 1.0)
        self.assertEqual(set(res["scenarios"]), {"demand", "worst", "flood"})

    def test_oscillation_takes_conservative_limits(self):
        class Flip(FakeEngine):
            n = 0
            def price(self, il, ol, hit, loads, cv):
                out = super().price(il, ol, hit, loads, cv)
                if loads[0].endswith("%"):
                    Flip.n += 1
                    if Flip.n % 2:  # every other sweep the knee reads 30% higher
                        out["knee"] *= 1.3
                        for r in out["rows"]:
                            r["rate"] *= 1.3
                return out
        c = cfg()
        c["bucket"]["sim_seconds"] = 300.0
        c["knee_headroom"] = 1.0
        res = lp.plan(Plan().classes(), Flip(), c)
        self.assertFalse(res["converged"])
        self.assertIsNotNone(res["note"])
        self.assertLessEqual(sum(res["limits_before_guard"].values()), res["ceiling"]["rate"] * 1.3)


class Report(unittest.TestCase):
    def test_report_renders(self):
        c = cfg()
        c["bucket"]["sim_seconds"] = 300.0
        cl = Plan().classes()
        res = lp.plan(cl, FakeEngine(), c)
        res["engine_flags"] = []
        base = {"fleet": {"prefill": 2, "decode": 1}, "model": "m", "window": ("a", "b")}
        txt = lp.report(res, base, c, cl, "x.rec")
        self.assertIn("NOT A GUARANTEE", txt)
        self.assertIn("A's promise", txt)
        for k in lp.CLASSES:
            self.assertIn("\n" + k + " ", txt)


if __name__ == "__main__":
    unittest.main(verbosity=1)
