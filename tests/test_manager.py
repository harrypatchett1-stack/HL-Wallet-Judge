"""Wallet Manager: sections, ranking, equity fit and bottlenecks are presentation over stored approved results."""
import os
import tempfile
import unittest
from datetime import datetime, timezone

from wallet_judge.copying.sizing import SizingConfig
from wallet_judge.models import AssetMeta, Candidate, EquityPoint, Fill, VaultLink
from wallet_judge.report import compute_reports
from wallet_judge.store import Store
from wallet_judge.web import manager as mg

A = ["0x" + str(i) * 40 for i in range(1, 9)]
H = 3_600_000


def ms(s):
    return int(datetime.fromisoformat(s).replace(tzinfo=timezone.utc).timestamp() * 1000)


NOW = ms("2026-12-15T12:00")


def month(m, status="ok", pct=1.0, net=100.0, reason=""):
    return {"month": m, "impact_status": status, "impact_pct": pct if status in ("ok", "approximate") else None,
            "net_pnl": net, "fills": 3, "equity_reason": reason, "trades": 1}


def report(w, label="insufficient", calc=0, median=None, months=None, flags=(), completeness="complete", approx=0,
           positive=None, reason="r", net=1000.0):
    months = months if months is not None else [month("2026-12")]
    by = {}
    for m in months:
        by[m["impact_status"]] = by.get(m["impact_status"], 0) + 1
    return {"wallet": w, "coverage": {"completeness": completeness}, "flags": list(flags), "months": months,
            "impact_summary": {"active_months": len(months), "months_with_impact_pct": calc, "months_by_impact_status": by,
                               "total_net_pnl_usd": net},
            "repeatability": {"label": label, "calculable_months": calc, "positive_months": positive if positive is not None else calc,
                              "positive_ratio": (positive / calc) if (positive is not None and calc) else (1.0 if calc else None),
                              "median_pct": median, "approximate_months": approx, "reason": reason}}


class Sections(unittest.TestCase):
    def setUp(self):
        self.store = Store(os.path.join(tempfile.mkdtemp(), "t.sqlite"))

    def put(self, w, rep, roles="", decision="", tier2=None):
        self.store.put_report_cache(w, rep, NOW)
        self.store.add_wallet(w, now_ms=NOW)
        if roles or decision or tier2 is not None:
            self.store.put_candidate(Candidate(w, NOW - 10, NOW, status="evaluated", roles=roles, decision=decision))
        if tier2 is not None:
            self.store.put_tier2(w, tier2, NOW)

    def test_only_sustained_is_recommended_and_others_land_where_the_label_says(self):
        self.put(A[0], report(A[0], "sustained", 7, 2.5, positive=6))
        self.put(A[1], report(A[1], "mixed", 8, 0.4, positive=4))
        self.put(A[2], report(A[2], "insufficient", 2))
        self.put(A[3], report(A[3], "negative", 7, -1.0))
        self.put(A[4], report(A[4], "volatile", 7, 1.0))
        self.put(A[5], report(A[5], "one_month_driven", 7, 1.0))
        self.put(A[6], report(A[6], "sustained", 7, 2.0), decision="rejected")
        v = mg.manager_view(self.store, NOW)
        S = v["sections"]
        self.assertEqual([r["address"] for r in S["recommended"]], [A[0]])
        self.assertEqual({r["address"] for r in S["promising"]}, {A[1], A[2]})
        self.assertEqual({r["address"] for r in S["excluded"]}, {A[3], A[4], A[5]})
        self.assertEqual([r["address"] for r in S["rejected"]], [A[6]])      # kept, not deleted
        self.assertEqual(v["status"]["recommended"], 1)
        self.assertIn("Meets the approved bar", S["recommended"][0]["reason"])
        st = v["status"]                                                      # dashboard figures
        self.assertEqual((st["best_measured_months"], st["individual_usable"], st["hand_added"]), (8, 6, 6))   # A0-A5 have no candidate row
        self.assertEqual(st["earliest_month"], "2027-04")                     # A[2]: calc 2 includes Dec; Jan..Apr make 6
        self.assertIsNone(st["fit_suitable"]); self.assertEqual(st["fit_pending_reason"], "no equity entered")
        self.assertIn("pattern is mixed", next(r for r in S["promising"] if r["address"] == A[1])["reason"])
        self.assertIn("Excluded: results are negative", next(r for r in S["excluded"] if r["address"] == A[3])["reason"])

    def test_legacy_unscoped_record_is_unusable_not_a_discovery(self):
        self.put(A[0], report(A[0], "sustained", 7, 2.5), roles="vault_leader", tier2={"basis": "tier2_fills", "months_active": 0})
        v = mg.manager_view(self.store, NOW)
        self.assertEqual(v["sections"]["recommended"], [])
        r = v["sections"]["excluded"][0]
        self.assertTrue(r["legacy_unscoped"]); self.assertTrue(r["reason"].startswith("Unusable"))
        self.assertEqual(v["bottlenecks"][-1]["key"], "legacy"); self.assertEqual(v["bottlenecks"][-1]["affected"], 1)

    def test_vaults_are_a_separate_section_with_the_pooled_disclaimer(self):
        self.put(A[0], report(A[0], "sustained", 7, 3.0), roles="vault")
        self.store.put_vault_link(VaultLink(A[1], A[2], "leader", None, "", "V", 0, 1.0, False, 1, 1.0, 0.0, "list", NOW))
        self.put(A[1], report(A[1], "insufficient", 1))                       # vault known only from vault_links
        self.put(A[2], report(A[2], "sustained", 7, 1.0), roles="vault_leader")
        v = mg.manager_view(self.store, NOW)
        self.assertEqual([r["address"] for r in v["sections"]["recommended"]], [A[2]])   # the leader's own wallet, not the vault
        self.assertEqual([r["address"] for r in v["vaults"]["would_qualify"]], [A[0]])
        self.assertEqual([r["address"] for r in v["vaults"]["promising"]], [A[1]])
        for r in v["vaults"]["would_qualify"] + v["vaults"]["promising"]:
            self.assertIn("pooled account's results, not the manager's personal record", r["vault_note"])
            self.assertIn("blocked", r["vault_note"])
        self.assertIsNone(v["sections"]["recommended"][0]["vault_note"])

    def test_origin_distinguishes_hand_added_from_discovered(self):
        self.put(A[0], report(A[0]))                                          # wallets table only
        self.put(A[1], report(A[1]), roles="personal_wallet")                 # candidate, no sightings -> discovery pool
        v = mg.manager_view(self.store, NOW)
        o = {r["address"]: r["origin"] for r in v["sections"]["promising"]}
        self.assertIn("not a discovery", o[A[0]])
        self.assertEqual(o[A[1]], "found by discovery")
        c = {r["address"]: r["candidate"] for r in v["sections"]["promising"]}
        self.assertFalse(c[A[0]]); self.assertTrue(c[A[1]])                  # decisions only exist for pool members


class Ranking(unittest.TestCase):
    def rows(self, *specs):
        out = []
        for i, (med, calc, approx) in enumerate(specs):
            out.append({"address": A[i], "discovered_ms": i, "evidence": {"median_pct": med, "calculable_months": calc, "approximate_months": approx}})
        return out

    def test_median_orders_and_equal_to_one_decimal_is_a_joint_rank(self):
        r = mg.rank_recommended(self.rows((5.04, 6, 0), (5.01, 9, 1), (3.0, 12, 0)))
        self.assertEqual([x["address"] for x in r], [A[1], A[0], A[2]])      # tied pair: more measured months first
        self.assertEqual([x["rank"] for x in r], [1, 1, 3])
        self.assertTrue(r[0]["tied"] and r[1]["tied"] and not r[2]["tied"])
        self.assertIn("tied on median", r[0]["rank_note"]); self.assertIn("(1 approximate)", r[0]["rank_note"])
        self.assertNotIn("tied", r[2]["rank_note"])

    def test_promising_is_ordered_by_distance_to_the_bar_then_positive_share(self):
        rows = [{"address": A[0], "discovered_ms": 1, "evidence": {"calculable_months": 2, "positive_ratio": 0.5}},
                {"address": A[1], "discovered_ms": 2, "evidence": {"calculable_months": 4, "positive_ratio": 0.25}},
                {"address": A[2], "discovered_ms": 0, "evidence": {"calculable_months": 2, "positive_ratio": None}},
                {"address": A[3], "discovered_ms": 3, "evidence": {"calculable_months": 2, "positive_ratio": 1.0}}]
        self.assertEqual([r["address"] for r in mg.order_promising(rows)], [A[1], A[3], A[0], A[2]])


class Evidence(unittest.TestCase):
    def test_missing_months_are_counted_by_stored_reason_never_imputed(self):
        months = [month("2026-07", "equity_unavailable", reason="no perp account-value point within 6h of month start"),
                  month("2026-08", "equity_unavailable", reason="8 ledger event(s) of unclassified type: vaultDeposit"),
                  month("2026-09", "equity_unavailable", reason="unclassifiable ledger event between equity point and month start"),
                  month("2026-10", "equity_unavailable", reason="external flows 278% of starting equity (limit 50%)"),
                  month("2026-11", "no_trades"), month("2026-12", "ok", 2.0)]
        ev = mg.evidence_state(report(A[0], "insufficient", 1, 2.0, months=months, flags=["TRUNCATED_HISTORY", "POSITIONS_DONT_RECONCILE"],
                                      completeness="truncated", approx=0))
        self.assertEqual(ev["months_blocked"], {"no_equity_point": 1, "unclassified_ledger": 1, "unclassifiable_ledger": 1, "flows_over_limit": 1})
        self.assertEqual(ev["months_needed"], 5)
        self.assertEqual(ev["earliest_month"], "2027-05")           # calc=1 already includes Dec; 5 more completed months: Jan..May
        self.assertTrue(any("incomplete" in x for x in ev["limitations"]))
        self.assertTrue(any("do not match the live account" in x for x in ev["limitations"]))

    def test_earliest_month_when_the_current_month_cannot_count(self):
        ev = mg.evidence_state(report(A[0], "insufficient", 3, 1.0, months=[month("2026-12", "equity_unavailable", reason="no perp account-value point within 6h of month start")]))
        self.assertEqual(ev["earliest_month"], "2027-03")           # three future completed months: Jan, Feb, Mar
        # the real case that exposed the off-by-one: 3 measured months INCLUDING the current one -> 3 more: end of March
        ev = mg.evidence_state(report(A[0], "insufficient", 3, 1.0, months=[month("2026-10"), month("2026-11", "equity_unavailable", reason="x"), month("2026-12")]))
        self.assertEqual(ev["earliest_month"], "2027-03")


def fill(w, t, px, sz, oid, start=0.0, side="B"):
    return Fill(w, t, "BTC", side, px, sz, "Open Long", start, 0.0, 0.0, 0.0, oid, oid, False)


class EquityFit(unittest.TestCase):
    def setUp(self):
        self.store = Store(os.path.join(tempfile.mkdtemp(), "t.sqlite"))
        self.w = A[0]
        self.assets = {"BTC": AssetMeta("BTC", 4, 50, False)}
        inside, outside = NOW - 10 * 86_400_000, NOW - 100 * 86_400_000
        self.store.put_fills([fill(self.w, inside, 100.0, 50.0, 1), fill(self.w, outside, 100.0, 50.0, 2)])   # $5,000 each
        self.store.put_equity([EquityPoint(self.w, inside - H // 2, 100_000.0, "perpAllTime"),
                               EquityPoint(self.w, outside - H // 2, 100_000.0, "perpAllTime")])

    def test_states_without_equity_or_asset_list_compute_nothing(self):
        f = mg.copy_fit(self.store, self.w, None, NOW, None, {})
        self.assertEqual(f["status"], "no_equity")
        f = mg.copy_fit(self.store, self.w, EquityPoint("me", NOW, 3000.0, "manual"), NOW, None, {})
        self.assertEqual(f["status"], "pending_assets"); self.assertIn("scheduled daily ingest", f["text"])
        self.assertIsNone(self.store.copy_fit(self.w, 3000.0, 90))

    def test_window_is_anchored_to_now_and_uses_the_existing_sizing_rules(self):
        me = EquityPoint("me", NOW, 3000.0, "manual")
        f = mg.copy_fit(self.store, self.w, me, NOW, NOW - H, self.assets)
        self.assertEqual((f["status"], f["entries"], f["copyable"]), ("ok", 1, 1))   # the 100-day-old trade is outside the window
        self.assertAlmostEqual(f["typical_copy_usd"], 150.0)                           # 5% of $100k source equity x $3,000
        self.assertTrue(f["small_sample"]); self.assertIn("too few to rely on", f["text"]); self.assertIn("1 trades", f["text"])
        self.assertEqual(f["band"], "most"); self.assertIn(mg.FIT_CAVEAT, f["caveat"])
        small = mg.copy_fit(self.store, self.w, EquityPoint("me", NOW, 100.0, "manual"), NOW, NOW - H, self.assets)
        self.assertEqual(small["copyable"], 0); self.assertEqual(small["not_copyable_by_reason"], {"below $10 minimum": 1})
        self.assertEqual(small["band"], "few")

    def test_cache_is_per_wallet_and_equity_and_invalidated_by_new_fills_or_asset_list(self):
        me = EquityPoint("me", NOW, 3000.0, "manual")
        f1 = mg.copy_fit(self.store, self.w, me, NOW, NOW - H, self.assets)
        self.assertIsNotNone(self.store.copy_fit(self.w, 3000.0, 90))
        f2 = mg.copy_fit(self.store, self.w, me, NOW + 1000, NOW - H, self.assets)
        self.assertEqual(f2["computed_ms"], f1["computed_ms"])                        # served from cache
        f3 = mg.copy_fit(self.store, self.w, me, NOW + 1000, NOW, self.assets)         # newer asset list -> recompute
        self.assertEqual(f3["computed_ms"], NOW + 1000)
        self.store.put_fills([fill(self.w, NOW - 86_400_000, 100.0, 50.0, 3)])
        f4 = mg.copy_fit(self.store, self.w, me, NOW + 2000, NOW, self.assets)         # new fills -> recompute
        self.assertEqual(f4["entries"], 2)

    def test_set_equity_appends_and_validates(self):
        mg.set_equity(self.store, "3000", NOW); mg.set_equity(self.store, 4500, NOW + 1)
        st = mg.equity_state(self.store)
        self.assertEqual(st["value"], 4500.0); self.assertEqual(len(st["history"]), 2)
        r = mg.set_equity(self.store, "4500", NOW + 2)                       # same amount again: no duplicate row
        self.assertTrue(r["unchanged"]); self.assertEqual(len(mg.equity_state(self.store)["history"]), 2)
        self.assertFalse(mg.set_equity(self.store, 4600, NOW + 3)["unchanged"])
        for bad in ("abc", -5, 0, None):
            with self.assertRaises(ValueError):
                mg.set_equity(self.store, bad, NOW + 2)


class AssetUniverse(unittest.TestCase):
    def test_daily_report_run_persists_the_universe_for_offline_use(self):
        store = Store(os.path.join(tempfile.mkdtemp(), "t.sqlite"))

        class P:
            def assets(self):
                return {"BTC": AssetMeta("BTC", 4, 50, False), "OLD": AssetMeta("OLD", 2, 10, True)}
        self.assertEqual(store.asset_universe(), (None, {}))
        compute_reports(store, P(), SizingConfig(), "historical", wallets=[], now_ms=NOW)   # no equity -> no fetch
        self.assertEqual(store.asset_universe(), (None, {}))
        store.add_my_equity(NOW, 3000.0)
        compute_reports(store, P(), SizingConfig(), "historical", wallets=[], now_ms=NOW)
        t, u = store.asset_universe()
        self.assertEqual(t, NOW); self.assertEqual(set(u), {"BTC", "OLD"}); self.assertTrue(u["OLD"].delisted)


class Bottlenecks(unittest.TestCase):
    def test_counts_come_from_stored_conditions(self):
        store = Store(os.path.join(tempfile.mkdtemp(), "t.sqlite"))
        for i in range(3):
            store.put_candidate(Candidate(A[i + 3], 1, 1, status="queued", roles="personal_wallet"))
        store.put_candidate(Candidate(A[6], 1, 1, status="queued", roles="vault"))
        store.put_report_cache(A[0], report(A[0], "insufficient", 1, months=[
            month("2026-11", "equity_unavailable", reason="no perp account-value point within 6h of month start"), month("2026-12")]), NOW)
        store.put_report_cache(A[1], report(A[1], "insufficient", 0, months=[
            month("2026-12", "equity_unavailable", reason="4 ledger event(s) of unclassified type: vaultWithdraw")], completeness="truncated"), NOW)
        v = mg.manager_view(store, NOW, tier2_cap=20)
        b = {x["key"]: x for x in v["bottlenecks"]}
        self.assertEqual(b["not_checked"]["affected"], 4); self.assertIn("3 individual wallets and 1 vault-related", b["not_checked"]["detail"])
        self.assertEqual(b["no_equity_point"]["affected"], 1); self.assertEqual(b["unclassified_ledger"]["affected"], 1)
        self.assertEqual(b["short_history"]["affected"], 2); self.assertIn("May 2027", b["short_history"]["detail"])   # calc 1 (includes Dec) + 5 more completed months
        self.assertEqual(b["truncated"]["affected"], 1); self.assertEqual(b["fit_pending"]["affected"], 0)   # no equity entered -> no fit at all
        self.assertEqual({x["improves_by"] for x in v["bottlenecks"]}, {"collection", "decision", "fix", "none"})

    def test_every_tile_carries_a_specific_copyable_instruction(self):
        store = Store(os.path.join(tempfile.mkdtemp(), "t.sqlite"))
        for i in range(3):
            store.put_candidate(Candidate(A[i], 1, 1, status="queued", roles="personal_wallet"))
        v = mg.manager_view(store, NOW, tier2_cap=20)
        for b in v["bottlenecks"]:
            t = b["instruction"]
            self.assertIn(b["blocker"], t); self.assertIn(f"key: {b['key']}", t)          # the actual blocker, not a generic prompt
            self.assertIn(f"{b['affected']} wallets affected", t); self.assertIn(b["missing"], t)
            self.assertIn("2026-12-15", t)                                               # snapshot date from now_ms
            for must in ("root cause", "confirmed facts", "smallest safe fix", "without my explicit approval", "wait for my approval",
                         "do not run ingestion or make Hyperliquid API calls"):
                self.assertIn(must, t, must)
            self.assertTrue(any(p in t for p in mg._POINTERS[b["key"]]))                  # points at the relevant code/evidence
        nc = next(b for b in v["bottlenecks"] if b["key"] == "not_checked")
        self.assertIn("3 wallets affected", nc["instruction"]); self.assertIn("run_pipeline", nc["instruction"])
        self.assertIn("waiting for data", nc["instruction"])
        self.assertIn("needs Harry's decision", next(b for b in v["bottlenecks"] if b["key"] == "unclassified_ledger")["instruction"])


if __name__ == "__main__":
    unittest.main()
