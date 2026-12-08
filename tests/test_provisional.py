"""Provisional track: explicit buckets, named ordering components, labels, separation from the qualified lists."""
import os
import tempfile
import unittest

from wallet_judge.models import Candidate, Coverage, VaultLink
from wallet_judge.store import Store
from wallet_judge.web import manager as mg
from wallet_judge.web import provisional as pv
from tests.test_manager import A, NOW, month, report

D = 86_400_000


def cov(days=200, complete="complete", n=1000):
    return Coverage(A[0], "fills", NOW - days * D, NOW, n, complete == "truncated", notes=[]) if True else None


def ev(nets, days=200, complete="complete", fit=None, tier2=None, flags=(), n=1000):
    months = [month(f"2026-{i + 1:02d}", "equity_unavailable", net=v, reason="no perp account-value point within 6h of month start") for i, v in enumerate(nets)]
    months.append(month("2026-12", "ok", 1.0, 5.0))                                        # current month: excluded from the dollar series
    for m in months:
        m["fills"] = 3
    rep = report(A[0], "insufficient", 0, months=months, flags=flags)
    c = Coverage(A[0], "fills", NOW - days * D, NOW, n, complete == "truncated", notes=[]); c.completeness = complete
    return pv.provisional_evidence(rep, tier2, c, fit or {"status": "pending_assets"}, NOW, list(flags))


class Evidence(unittest.TestCase):
    def test_dollar_series_excludes_current_month_and_drawdown_is_peak_to_trough(self):
        e = ev([100, -50, 200, -300, 50])
        self.assertEqual((e["active_months"], e["positive_months"], e["net_usd"]), (5, 3, 0.0))
        self.assertEqual(e["positive_share"], 0.6); self.assertEqual(e["positive_band"], "about half")
        self.assertEqual(e["max_drawdown_usd"], 300.0)              # peak 250 (after +200) -> trough -50
        self.assertEqual(e["drawdown_now_usd"], 250.0); self.assertEqual(e["gains_usd"], 350.0)
        self.assertAlmostEqual(e["drawdown_ratio"], 300 / 350)

    def test_tier2_figures_win_when_present_and_risks_are_named(self):
        e = ev([100, 100, 100], tier2={"metrics": {"gains_total": 300.0, "max_drawdown_usd": 10.0, "drawdown_now_usd": 0.0}},
               complete="truncated", flags=["POSITIONS_DONT_RECONCILE", "UNREALISED_WARNING_LATEST_MONTH: x"], n=400_000, days=100,
               fit={"status": "ok", "small_sample": True, "entries": 7, "band": "few", "copyable_pct": 0.1, "typical_copy_usd": 3.0})
        self.assertEqual(e["max_drawdown_usd"], 10.0)
        joined = " | ".join(e["risks"])
        for must in ("incomplete", "positions do not reconcile", "very high frequency", "open positions warning", "only 7 trades"):
            self.assertIn(must, joined)


class Buckets(unittest.TestCase):
    def test_insufficient_is_separate_from_poor(self):
        self.assertEqual(pv.bucket(ev([100, 100]))[0], pv.INSUFFICIENT)                       # 2 months
        self.assertEqual(pv.bucket(ev([100, 100, 100], days=30))[0], pv.INSUFFICIENT)         # short history
        b, why = pv.bucket(ev([-100, -100, -100]))
        self.assertEqual(b, pv.POOR); self.assertIn("net result", why)
        b, why = pv.bucket(ev([500, -10, -10, -10, -10]))                                    # positive net, 20% positive months
        self.assertEqual(b, pv.POOR); self.assertIn("positive in only 1 of 5", why)
        b, why = pv.bucket(ev([100, -20, 100, 50]))
        self.assertEqual(b, pv.CANDIDATE); self.assertIn("Positive in 3 of 4", why); self.assertIn("largest drop", why)

    def test_order_components_in_sequence(self):
        a = {"positive_share": 0.8, "drawdown_ratio": 0.5, "copyable_share": 0.1}
        b = {"positive_share": 0.8, "drawdown_ratio": 0.2, "copyable_share": 0.0}
        c = {"positive_share": 0.9, "drawdown_ratio": None, "copyable_share": None}
        d = {"positive_share": 0.8, "drawdown_ratio": 0.2, "copyable_share": 0.9}
        self.assertEqual(sorted([a, b, c, d], key=pv.order_key), [c, d, b, a])             # share first; then drawdown; then copyable


class View(unittest.TestCase):
    def test_manager_payload_separates_tracks_and_labels(self):
        store = Store(os.path.join(tempfile.mkdtemp(), "t.sqlite"))

        def put(w, nets, roles="", complete="complete", days=200, decision=""):
            months = [month(f"2026-{i + 1:02d}", "equity_unavailable", net=v, reason="x") for i, v in enumerate(nets)] + [month("2026-12")]
            for m in months:
                m["fills"] = 2
            store.put_report_cache(w, report(w, "insufficient", 0, months=months, completeness=complete), NOW)
            store.add_wallet(w, now_ms=NOW)
            c = Coverage(w, "fills", NOW - days * D, NOW, 500, complete == "truncated", notes=[]); c.completeness = complete
            store.put_coverage(c, NOW)
            if roles or decision:
                store.put_candidate(Candidate(w, 1, 1, status="evaluated", roles=roles, decision=decision))
        put(A[1], [100, 100, -20, 80])                               # candidate
        put(A[2], [-100, -100, -50])                                 # poor
        put(A[3], [100, 100])                                        # insufficient
        put(A[4], [100, 100, 100], roles="vault")                    # vault: never in the provisional list
        put(A[5], [100, 100, 100], decision="rejected", roles="personal_wallet")
        v = mg.manager_view(store, NOW)
        P = v["provisional"]
        self.assertEqual(P["candidates"], [A[1]]); self.assertEqual(P["poor"], [A[2]]); self.assertEqual(P["insufficient"], [A[3]])
        self.assertIn("PROVISIONAL", P["label"]); self.assertIn("not evidence-qualified", P["label"])
        self.assertEqual(P["rows"][A[1]]["provisional"]["rank"], 1); self.assertIn("#1:", P["rows"][A[1]]["provisional"]["rank_reason"])
        self.assertEqual(v["sections"]["recommended"], [])                                   # the qualified list is untouched
        self.assertEqual(v["status"]["recommended"], 0)
        self.assertNotIn(A[4], P["rows"]); self.assertNotIn(A[5], P["rows"])

    def test_current_month_coverage_tile(self):
        store = Store(os.path.join(tempfile.mkdtemp(), "t.sqlite"))
        store.put_report_cache(A[1], report(A[1], months=[month("2026-12")]), NOW)
        store.put_report_cache(A[2], report(A[2], months=[month("2026-12", "equity_unavailable", reason="no perp account-value point within 6h of month start")]), NOW)
        store.put_report_cache(A[3], report(A[3], months=[month("2026-12", "equity_unavailable", reason="4 ledger event(s) of unclassified type: vaultDeposit")]), NOW)
        b = next(x for x in mg.manager_view(store, NOW)["bottlenecks"] if x["key"] == "current_month")
        self.assertEqual(b["affected"], 2); self.assertIn("1 of 3 tracked wallets", b["detail"]); self.assertIn("1 no equity point", b["detail"])
        self.assertEqual(b["improves_by"], "collection"); self.assertIn("usable", b["short"])


if __name__ == "__main__":
    unittest.main()
