import os
import tempfile
import unittest

from wallet_judge.discovery import pipeline as pl
from wallet_judge.discovery.sources import add_manual, import_vault_leaders
from wallet_judge.models import Coverage, Fill
from wallet_judge.store import Store
from wallet_judge.web import api
from tests.test_pipeline import A, NOW, S, FakeProvider, portfolio_payload, seen
from tests.test_sources import VAULTS, L1, V1


class CandidatesApi(unittest.TestCase):
    def setUp(self):
        self.store = Store(os.path.join(tempfile.mkdtemp(), "t.sqlite"))

    def test_overview_carries_provenance_states_and_both_bases_separately(self):
        seen(self.store, A[0], coin="BTC", count=3, seeds=["0xseed"]); seen(self.store, A[0], coin="ETH", minute=NOW + 60_000)
        pl.refresh_tier0(self.store, S, {"0xseed"}, NOW)
        pl.run_pipeline(self.store, S, FakeProvider({A[0]: portfolio_payload(30)}), tier2_cap=0, now_ms=NOW)
        pl.set_decision(self.store, A[0], "watching", "look later", now_ms=NOW)
        rows = api.candidates_overview(self.store)
        r = rows[0]
        self.assertEqual(r["address"], A[0])
        why = {w["source"]: w for w in r["why_entered"]}["ws_trades"]
        self.assertEqual(why["coins"], {"BTC": 3, "ETH": 1}); self.assertEqual(why["seed_counterparties"], ["0xseed"])
        self.assertEqual((r["status"], r["evidence_level"], r["decision"]), ("queued", "adequate", "watching"))
        self.assertEqual(r["tier1"]["basis"], "tier1_weekly_pnl_proxy"); self.assertIsNone(r["tier2"]); self.assertIsNone(r["approved"])
        self.assertIn("seed", r["priority_reasons"])
        c = api.candidate_counts(self.store)
        self.assertEqual(c["by_status"], {"queued": 1}); self.assertEqual(c["by_decision"], {"watching": 1})

    def test_filters_and_profile(self):
        seen(self.store, A[0], count=200); seen(self.store, A[1]); pl.refresh_tier0(self.store, S, set(), NOW)
        self.assertEqual([r["address"] for r in api.candidates_overview(self.store, profile="market-maker-like")], [A[0]])
        self.assertEqual([r["address"] for r in api.candidates_overview(self.store, profile="")], [A[1]])
        pl.set_decision(self.store, A[1], "rejected", "no", now_ms=NOW)
        self.assertEqual([r["address"] for r in api.candidates_overview(self.store, decision="rejected")], [A[1]])

    def test_three_state_axes_are_distinct(self):
        import_vault_leaders(self.store, fetch=lambda: VAULTS, now_ms=NOW)
        from wallet_judge.models import Candidate
        self.store.put_candidate(Candidate(A[8], 1, 1, status="screened_out", screen_rule="empty_account"))
        v = api.candidate_detail(self.store, A[8])
        self.assertEqual((v["status"], v["screen_rule"], v["decision"]), ("screened_out", "empty_account", "undecided"))
        api.decide(self.store, {"address": L1, "decision": "rejected", "note": "not for me"})
        l = api.candidate_detail(self.store, L1)
        self.assertEqual((l["status"], l["decision"], l["evidence_level"]), ("new", "rejected", "none"))   # rejected != screened != thin
        self.assertEqual(api.candidate_detail(self.store, V1)["roles"], ["vault"])                       # a vault is an entity, not a screen
        api.unscreen(self.store, A[8])
        self.assertEqual(api.candidate_detail(self.store, A[8])["status"], "tier1_pending")

    def test_trade_view_frames_what_public_fills_prove(self):
        w = A[0]
        fills = [Fill(w, NOW - 3 * 86_400_000, "BTC", "B", 100, 1, "Open Long", 0, 0, 1.0, 0, 1, 1),
                 Fill(w, NOW - 2 * 86_400_000, "BTC", "A", 110, 1, "Close Long", 1, 10, 1.0, 0, 2, 2),
                 Fill(w, NOW - 1 * 86_400_000, "ETH", "B", 50, 2, "Close Short", -5, 3, 0.5, 0, 3, 3)]   # buys 2 of a -5 short: started mid-position
        self.store.put_fills(fills)
        self.store.put_coverage(Coverage(w, "fills", fills[0].time_ms, fills[-1].time_ms, 3, True,
                                         ["history starts mid-position in 1 coin(s) (ETH): earlier fills not returned",
                                          "positions reconciliation: 0 mismatched of 1"], "truncated"), NOW)
        tv = api.trade_view(self.store, w)
        b = tv["banner"]
        self.assertEqual(b["completeness"], "truncated"); self.assertIn("not account P&L", b["pnl_caption"])
        self.assertEqual(b["reconciliation"], "positions reconciliation: 0 mismatched of 1"); self.assertIn("spot", b["scope"])
        rts = {r["coin"]: r for r in tv["round_trips"]}
        self.assertEqual((rts["BTC"]["status"], rts["BTC"]["net_pnl"], rts["BTC"]["opened_before_data"]), ("closed", 8.0, False))
        self.assertTrue(rts["ETH"]["opened_before_data"])
        pos = tv["open_positions"][0]
        self.assertEqual((pos["coin"], pos["size"], pos["avg_entry"], pos["entry_known"]), ("ETH", -3.0, None, False))   # never estimated
        self.assertEqual(tv["fills_total"], 3); self.assertEqual(tv["fills"][0]["coin"], "ETH")       # newest first
        self.assertEqual(len(api.trade_view(self.store, w, fills_limit=1, fills_offset=2)["fills"]), 1)
        self.assertIsNone(api.trade_view(self.store, A[5]))

    def test_manual_add_queue_now_and_runs_overview(self):
        r = api.add_manual_candidate(self.store, {"address": A[0].upper(), "note": "tip"})
        self.assertEqual(r["why_entered"][0]["source"], "manual"); self.assertEqual(r["why_entered"][0]["notes"], ["tip"])
        self.assertEqual(api.queue_now(self.store, A[0])["status"], "queued")
        pl.run_pipeline(self.store, S, FakeProvider(), tier1_cap=0, tier2_cap=0, now_ms=NOW)
        ro = api.runs_overview(self.store)
        self.assertEqual(len(ro["pipeline_runs"]), 1); self.assertIn("tier1_done", ro["today"])
        self.assertEqual(api.compare(self.store, [A[0], A[7]])[0]["address"], A[0])
        with self.assertRaises(ValueError):
            api.decide(self.store, {"address": A[0], "decision": "nope"})


class TradesCoverageBanner(unittest.TestCase):
    """The Trades banner tells collection coverage apart from lifetime completeness, in all four states."""
    def setUp(self):
        from wallet_judge.models import Fill
        self.store = Store(os.path.join(tempfile.mkdtemp(), "t.sqlite")); self.w = A[0]
        self.store.put_fills([Fill(self.w, 1_796_000_000_000 + i, "BTC", "B", 1.0, 1.0, "Open Long", 0.0, 0.0, 0.0, 0.0, i, i, False) for i in range(3)])

    def cov(self, **kw):
        c = Coverage(self.w, "fills", 1, 2, 3, kw.pop("truncated", False), notes=kw.pop("notes", []), completeness=kw.pop("completeness", "complete"), **kw)
        self.store.put_coverage(c, 1); return api.trade_view(self.store, self.w)["banner"]

    def test_complete_is_from_oldest_available_not_lifetime(self):
        b = self.cov(covered=[[0, 50]], gaps=[], coverage_complete=True, last_pass={"status": "complete", "truncation_events": 0}, completeness="truncated", truncated=True)
        self.assertEqual(b["fill_coverage"]["state"], "complete"); self.assertIn("oldest currently available", b["fill_coverage"]["text"])
        self.assertIn("lifetime completeness is judged separately", b["fill_coverage"]["text"])
        self.assertEqual(b["completeness"], "truncated")                                 # the lifetime signal is untouched and can disagree

    def test_incomplete_with_gaps_and_interrupted_pass(self):
        b = self.cov(covered=[[0, 10], [20, 30]], gaps=[[10, 20], [30, 50]], coverage_complete=False,
                     last_pass={"status": "interrupted", "truncation_events": 0, "error": "429"},
                     notes=["fill coverage incomplete: 2 gap(s) between queried ranges", "collection interrupted (429); coverage kept, resumes next pass", "positions reconciliation: 0 mismatched of 1"])
        fc = b["fill_coverage"]
        self.assertEqual((fc["state"], fc["gaps"], fc["truncations"]), ("incomplete", 2, 0))
        self.assertIn("2 unqueried gap(s)", fc["text"]); self.assertIn("interrupted", fc["text"])
        self.assertEqual(b["coverage_notes"], ["positions reconciliation: 0 mismatched of 1"])   # no duplicate messaging

    def test_known_truncation_denies_completeness_and_is_counted(self):
        self.store.add_fill_coverage_event(self.w, 5, "same_ms_truncation", "2000 fills share 5")
        b = self.cov(covered=[[0, 50]], gaps=[], coverage_complete=False, last_pass={"status": "complete", "truncation_events": 1},
                     notes=["1 same-millisecond page truncation(s): fills beyond a full page inside one millisecond are unobtainable, so coverage cannot be complete"])
        fc = b["fill_coverage"]
        self.assertEqual((fc["state"], fc["gaps"], fc["truncations"]), ("incomplete", 0, 1)); self.assertIn("1 known truncation", fc["text"])
        self.assertEqual(b["coverage_notes"], [])

    def test_legacy_row_is_not_yet_tracked(self):
        self.store.db.execute("INSERT OR REPLACE INTO coverage VALUES (?,?,?,?)", (self.w, "fills",
            '{"wallet": "%s", "kind": "fills", "earliest_ms": 1, "latest_ms": 2, "count": 3, "truncated": false, "notes": ["old note"], "completeness": "possibly_truncated"}' % self.w, 1)); self.store.db.commit()
        b = api.trade_view(self.store, self.w)["banner"]
        self.assertEqual(b["fill_coverage"]["state"], "not_tracked"); self.assertIn("next full refresh", b["fill_coverage"]["text"])
        self.assertEqual(b["completeness"], "possibly_truncated"); self.assertEqual(b["coverage_notes"], ["old note"])
        self.assertEqual(api.fill_coverage_summary(None)["state"], "not_tracked")
