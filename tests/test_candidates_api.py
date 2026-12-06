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
