"""Presentation summary: exact band boundaries, undefined cases, scope wording, the Systemic case, and that
nothing in the detailed payload is altered by adding the summary."""
import copy
import os
import tempfile
import unittest

from wallet_judge.web import api
from wallet_judge.web.api import concentration_band, positive_band

A = "0x" + "a" * 40
T2 = {"basis": "tier2_fills", "scope": "vault", "months_active": 35, "positive_month_share": 0.886, "best_month_share": 0.195,
      "best_month_share_note": None, "net_total": 358619.0, "best_month": 50000.0, "worst_month": -8000.0, "max_drawdown_usd": 30914.89,
      "drawdown_now_usd": 0.0, "round_trips_total": 179, "evidence_level": "adequate", "evidence_note": "", "completeness": "complete",
      "history_from_ms": 1700000000000, "monthly": {f"2026-{m:02d}": 1000.0 * (1 if m % 4 else -1) for m in range(1, 13)}}
T1 = {"basis": "tier1_weekly_pnl_proxy", "scope": "personal", "may_include_vault_pnl": False, "months_active": 23, "positive_month_share": 1.0,
      "best_month_share": 0.292, "best_month_share_note": None, "net_total": 904899.0, "evidence_level": "adequate", "evidence_note": "",
      "completeness": None, "monthly": {f"2025-{m:02d}": 100.0 for m in range(1, 13)}, "account_age_weeks": 98}


def row(**over):
    base = {"address": A, "status": "evaluated", "decision": "undecided", "decision_note": "", "roles": ["vault"], "tier1": None, "tier2": T2,
            "approved": {"completeness": "complete", "flags": []}, "last_error": "", "screen_rule": "", "priority": 11.0, "priority_reasons": "x"}
    base.update(over)
    return base


class Bands(unittest.TestCase):
    def test_positive_month_boundaries_are_exact_and_non_overlapping(self):
        self.assertEqual(positive_band(1.0), "most"); self.assertEqual(positive_band(0.67), "most")
        self.assertEqual(positive_band(0.6699), "about half"); self.assertEqual(positive_band(0.40), "about half")
        self.assertEqual(positive_band(0.3999), "few"); self.assertEqual(positive_band(0.0), "few")
        self.assertIsNone(positive_band(None))

    def test_concentration_boundaries_are_exact_and_non_overlapping(self):
        self.assertEqual(concentration_band(1.0), "depends heavily on one month"); self.assertEqual(concentration_band(0.50), "depends heavily on one month")
        self.assertEqual(concentration_band(0.4999), "one month stands out"); self.assertEqual(concentration_band(0.25), "one month stands out")
        self.assertEqual(concentration_band(0.2499), "spread out"); self.assertEqual(concentration_band(0.0), "spread out")
        self.assertIsNone(concentration_band(None))

    def test_labels_always_carry_the_actual_value_and_denominator(self):
        s = api.summarize(row())
        self.assertEqual((s["consistency"]["label"], s["consistency"]["share"], s["consistency"]["positive"], s["consistency"]["months"]), ("most", 0.886, 31, 35))
        self.assertEqual((s["concentration"]["label"], s["concentration"]["share"]), ("spread out", 0.195))


class Undefined(unittest.TestCase):
    def test_stored_reason_is_shown_instead_of_a_band(self):
        t2 = dict(T2, best_month_share=None, best_month_share_note="n/a (no gains)")
        s = api.summarize(row(tier2=t2))
        self.assertIsNone(s["concentration"]["label"]); self.assertEqual(s["concentration"]["reason"], "n/a (no gains)")
        t2 = dict(T2, positive_month_share=None, months_active=0, evidence_note="no completed active months", monthly={})
        s = api.summarize(row(tier2=t2))
        self.assertIsNone(s["consistency"]["label"]); self.assertEqual(s["consistency"]["reason"], "no completed active months")
        self.assertEqual(s["performance"]["note"], "No completed months of results yet.")

    def test_nothing_checked_yet(self):
        s = api.summarize(row(tier2=None, status="tier1_pending"))
        self.assertIsNone(s["performance"]["basis"]); self.assertEqual(s["performance"]["note"], "Nothing has been checked yet.")
        self.assertEqual(s["next_step"]["headline"], "Waiting for a first quick check.")


class ScopeWording(unittest.TestCase):
    def test_vault_leader_wallet_and_both(self):
        self.assertEqual(api.summarize(row(roles=["vault"]))["identity"]["title"], "Pooled vault")
        self.assertIn("not its manager's personal trading", api.summarize(row(roles=["vault"]))["identity"]["sentence"])
        self.assertEqual(api.summarize(row(roles=["vault_leader"], tier2=None, tier1=dict(T1, may_include_vault_pnl=True)))["identity"]["title"], "Wallet that runs a vault")
        self.assertEqual(api.summarize(row(roles=["vault", "vault_leader"]))["identity"]["kind"], "vault_and_leader")
        self.assertEqual(api.summarize(row(roles=[]))["identity"]["title"], "Individual wallet")

    def test_estimate_vs_trades_never_merged(self):
        s = api.summarize(row(tier2=None, tier1=T1, roles=[]))
        self.assertEqual(s["performance"]["basis"], "estimate"); self.assertIn("Estimate", s["evidence"]["headline"])
        self.assertTrue(any("not from its trades" in p for p in s["evidence"]["points"]))
        s = api.summarize(row(tier1=T1))                              # both present -> trades win, estimate not mixed in
        self.assertEqual(s["performance"]["basis"], "trades"); self.assertEqual(len(s["performance"]["series"]), 12)
        self.assertTrue(all(k.startswith("2026") for k, _ in s["performance"]["series"]))

    def test_completeness_wording_comes_only_from_the_field(self):
        s = api.summarize(row(tier2=dict(T2, completeness="truncated", history_from_ms=1735689600000)))
        self.assertTrue(any("did not return the oldest trades" in p and "January 2025" in p for p in s["evidence"]["points"]))
        s = api.summarize(row(tier2=dict(T2, completeness=None), approved={"completeness": None, "flags": []}))
        phrases = ("appears complete", "may be incomplete", "is incomplete")
        self.assertFalse(any(any(ph in p for ph in phrases) for p in s["evidence"]["points"]))  # no completeness claim inferred


class SystemicCase(unittest.TestCase):
    def test_legacy_unscoped_tier2_is_flagged_and_not_used_as_the_basis(self):
        legacy_t2 = {k: v for k, v in T2.items() if k != "scope"}
        legacy_t2.update(months_active=0, positive_month_share=None, best_month_share=None, round_trips_total=0, evidence_level="none",
                         evidence_note="no completed active months", completeness="possibly_truncated", monthly={})
        s = api.summarize(row(roles=["vault_leader"], status="queued", tier1=dict(T1, may_include_vault_pnl=True), tier2=legacy_t2,
                              approved={"completeness": "possibly_truncated", "flags": ["POSSIBLY_TRUNCATED_HISTORY"]}), queue_position=7)
        self.assertEqual(s["performance"]["basis"], "estimate")                                   # the legacy row is not the basis
        self.assertTrue(s["evidence"]["legacy_unscoped"])
        self.assertTrue(any("not used here" in p for p in s["evidence"]["points"]))
        self.assertTrue(any("may include the vault's results" in p for p in s["evidence"]["points"]))
        self.assertNotIn("adequate", " ".join(s["evidence"]["points"]).lower())                  # no personal 'adequate' claim
        self.assertEqual(s["next_step"]["headline"], "In the queue for a full check of its public trades.")
        self.assertIn("Queue position 7", s["next_step"]["detail"]); self.assertIn("not about quality", s["next_step"]["detail"])


class NextStep(unittest.TestCase):
    def test_each_status_and_no_inference(self):
        self.assertEqual(api.summarize(row(status="evaluated"))["next_step"]["headline"], "Full check complete.")
        self.assertIsNone(api.summarize(row(status="evaluated"))["next_step"]["decision"])          # not "ready for your decision"
        self.assertEqual(api.summarize(row(status="evaluated", decision="watching", decision_note="hm"))["next_step"]["decision"], "Your decision: watching — hm")
        g = 'slot NOT consumed: no own perp activity {"decided_by": "none"}. trading observed only on vault(s) 0x07fd993f: evaluate the vault entity instead'
        s = api.summarize(row(status="no_perp_fills", roles=["vault_leader"]), guard_detail=g)
        self.assertEqual(s["next_step"]["headline"], "Cannot be evaluated as a trader: no trades of its own were found.")
        self.assertIn("evaluate the vault entity instead", s["next_step"]["detail"])
        self.assertIn("will be retried", api.summarize(row(status="failed", last_error="tier2: boom"))["next_step"]["headline"])
        self.assertIn("rule: empty_account", api.summarize(row(status="screened_out", screen_rule="empty_account"))["next_step"]["headline"])
        self.assertEqual(api.summarize(row(status="evaluating"))["next_step"]["headline"], "A full check is running now.")


class Preservation(unittest.TestCase):
    def test_adding_the_summary_changes_nothing_else_in_the_row(self):
        store = __import__("wallet_judge.store", fromlist=["Store"]).Store(os.path.join(tempfile.mkdtemp(), "t.sqlite"))
        r = row(); before = copy.deepcopy(r)
        out = api.with_summary(store, r, positions={})
        self.assertIn("summary", out)
        out.pop("summary")
        self.assertEqual(out, before)                                                            # stored figures untouched
        self.assertEqual(out["tier2"]["positive_month_share"], 0.886)


class EmptyTradesRecord(unittest.TestCase):
    def test_full_check_with_no_completed_month_shows_the_estimate_and_says_so(self):
        empty = dict(T2, months_active=0, months_spanned=0, monthly={}, net_total=0.0, positive_month_share=None,
                     best_month_share=None, evidence_level="none", evidence_note="no completed active months",
                     history_from_ms=1764547200000)
        s = api.summarize(row(tier2=empty, tier1=T1))
        self.assertEqual(s["performance"]["basis"], "estimate")
        self.assertEqual(len(s["performance"]["series"]), len(T1["monthly"]))
        self.assertTrue(any("covers no completed month yet" in p and "December 2025" in p for p in s["evidence"]["points"]))
        # the completeness sentence must describe the TRADE history (t2), not borrow the estimate's start month
        empty_tr = dict(empty, completeness="truncated")
        s = api.summarize(row(tier2=empty_tr, tier1=dict(T1, history_from_ms=1700000000000)))
        self.assertTrue(any(p.startswith("Trade history is incomplete") and "December 2025" in p for p in s["evidence"]["points"]))
        self.assertTrue(any("in the estimate" in p for p in s["evidence"]["points"]))
        # without an estimate the empty trades record is still the (empty) basis - nothing is invented
        s = api.summarize(row(tier2=empty, tier1=None))
        self.assertEqual(s["performance"]["basis"], "trades"); self.assertEqual(s["performance"]["series"], [])
        self.assertEqual(s["performance"]["note"], "No completed months of results yet.")

    def test_unrealised_warning_is_repeated_not_interpreted_as_a_loss(self):
        r = row(approved={"flags": ["UNREALISED_WARNING_LATEST_MONTH: unrealised P&L incomplete: 170 of 174 open positions (entry before data start: NEO, ANIME)"]})
        pts = api.summarize(r)["evidence"]["points"]
        self.assertTrue(any(p.startswith("Warning on open positions at the latest month end: unrealised P&L incomplete") for p in pts))
        self.assertFalse(any("loss large enough" in p for p in pts))
