import unittest

from wallet_judge.discovery.metrics import (TIER1, TIER2, summarise_months, tier1_from_portfolio, tier2_from_fills)
from wallet_judge.models import Fill, FundingEvent

W = "0xabc"
NOW = 1_796_000_000_000   # 2026-11-28 UTC


def fill(ms, pnl, fee=0.0, coin="BTC"):
    return Fill(W, ms, coin, "B", 100.0, 1.0, "Close Long", 1.0, pnl, fee, 0.0, 1, ms)


def month_ms(y, m, d=15):
    from datetime import datetime, timezone
    return int(datetime(y, m, d, tzinfo=timezone.utc).timestamp() * 1000)


class Summaries(unittest.TestCase):
    def test_consistent_record(self):
        monthly = {f"2026-{m:02d}": 1000.0 for m in range(1, 11)}
        monthly["2026-04"] = -200.0
        out = summarise_months(monthly, "2026-11", TIER2, round_trips=50)
        self.assertEqual(out["months_active"], 10)
        self.assertEqual(out["positive_month_share"], 0.9)
        self.assertAlmostEqual(out["best_month_share"], 1000 / 9000, places=3)
        self.assertEqual(out["worst_month"], -200.0)
        self.assertEqual(out["evidence_level"], "adequate")
        self.assertEqual(out["round_trips_per_active_month"], 5.0)
        self.assertEqual(out["basis"], TIER2)

    def test_one_off_win_is_visible_in_best_month_share(self):
        monthly = {"2026-01": -50, "2026-02": -40, "2026-03": 5000, "2026-04": -30, "2026-05": 10, "2026-06": -20}
        out = summarise_months(monthly, "2026-11", TIER2, round_trips=30)
        self.assertAlmostEqual(out["best_month_share"], 5000 / 5010, places=3)
        self.assertEqual(out["positive_month_share"], round(2 / 6, 3))

    def test_current_month_is_excluded(self):
        out = summarise_months({"2026-10": 100, "2026-11": 999}, "2026-11", TIER1)
        self.assertEqual(out["months_active"], 1); self.assertEqual(out["net_total"], 100)

    def test_negative_total_gains_gives_na_share(self):
        out = summarise_months({"2026-01": -10, "2026-02": -20, "2026-03": -5}, "2026-11", TIER2, round_trips=25)
        self.assertIsNone(out["best_month_share"]); self.assertEqual(out["best_month_share_note"], "n/a (no gains)")
        self.assertEqual(out["positive_month_share"], 0.0); self.assertEqual(out["net_total"], -35)

    def test_negligible_gains_gives_na_share(self):
        out = summarise_months({"2026-01": 30, "2026-02": 20, "2026-03": -5, "2026-04": 1}, "2026-11", TIER2, round_trips=25)
        self.assertIsNone(out["best_month_share"]); self.assertIn("negligible", out["best_month_share_note"])

    def test_too_few_months_gives_na_share_but_other_metrics(self):
        out = summarise_months({"2026-01": 500, "2026-02": 700}, "2026-11", TIER2, round_trips=25)
        self.assertIsNone(out["best_month_share"]); self.assertIn("fewer than 3", out["best_month_share_note"])
        self.assertEqual(out["positive_month_share"], 1.0); self.assertEqual(out["evidence_level"], "thin")

    def test_share_still_computed_when_net_is_negative(self):
        out = summarise_months({"2026-01": 300, "2026-02": 100, "2026-03": -1000, "2026-04": 100}, "2026-11", TIER2, round_trips=25)
        self.assertEqual(out["net_total"], -500); self.assertAlmostEqual(out["best_month_share"], 0.6, places=3)

    def test_low_frequency_long_record_is_adequate(self):
        monthly = {f"2025-{m:02d}": 50.0 * (1 if m % 3 else -1) for m in range(1, 13)}
        out = summarise_months(monthly, "2026-11", TIER2, round_trips=24)     # 2 trades a month, 12 months
        self.assertEqual(out["evidence_level"], "adequate")

    def test_thin_evidence_explains_itself(self):
        out = summarise_months({f"2026-{m:02d}": 10 for m in range(1, 9)}, "2026-11", TIER2, round_trips=4)
        self.assertEqual(out["evidence_level"], "thin"); self.assertIn("4 closed round trip(s) < 20", out["evidence_note"])

    def test_gaps_show_in_activity_ratio_and_drawdown(self):
        out = summarise_months({"2026-01": 100, "2026-02": -300, "2026-06": 50}, "2026-11", TIER1)
        self.assertEqual(out["months_spanned"], 6); self.assertEqual(out["activity_ratio"], 0.5)
        self.assertEqual(out["max_drawdown_usd"], 300.0); self.assertEqual(out["drawdown_now_usd"], 250.0)   # peak 100, now -150

    def test_truncated_history_is_stamped(self):
        out = summarise_months({f"2026-{m:02d}": 10 for m in range(1, 8)}, "2026-11", TIER2, round_trips=30,
                               history_from_ms=month_ms(2026, 1), completeness="truncated")
        self.assertIn("history truncated", out["evidence_note"]); self.assertIn("2026-01", out["evidence_note"])

    def test_no_months(self):
        out = summarise_months({}, "2026-11", TIER2, round_trips=0)
        self.assertEqual(out["evidence_level"], "none"); self.assertIsNone(out["positive_month_share"])


class Tier1(unittest.TestCase):
    def test_weekly_series_to_monthly_proxy_with_label(self):
        wk = 7 * 86_400_000; t0 = month_ms(2026, 1, 1)
        cum = [0, 100, 250, 250, 250, 300, 280, 500, 500, 500, 700]        # weekly cumulative pnl
        hist = [[t0 + i * wk, str(v)] for i, v in enumerate(cum)]
        out = tier1_from_portfolio([["perpAllTime", {"pnlHistory": hist, "accountValueHistory": [], "vlm": "1234"}]],
                                   NOW, account_value=5000.0)
        self.assertEqual(out["basis"], TIER1); self.assertIn("proxy", out["proxy_note"].lower())
        self.assertEqual(out["account_age_weeks"], 10); self.assertEqual(out["lifetime_volume_usd"], 1234.0)
        self.assertEqual(out["net_total"], 700.0)
        self.assertGreaterEqual(out["months_active"], 2)
        self.assertIsNone(out["round_trips_total"])                           # fills-only metric never faked at tier 1

    def test_flat_weeks_are_not_active_months(self):
        wk = 7 * 86_400_000; t0 = month_ms(2026, 1, 1)
        hist = [[t0 + i * wk, "100"] for i in range(20)]                      # no change for 20 weeks
        out = tier1_from_portfolio([["perpAllTime", {"pnlHistory": hist}]], NOW)
        self.assertEqual(out["months_active"], 0); self.assertEqual(out["evidence_level"], "none")


class Tier2(unittest.TestCase):
    def test_funding_only_months_are_not_active(self):
        fills = [fill(month_ms(2026, 1), 100), fill(month_ms(2026, 2), -20)]
        funding = [FundingEvent(W, month_ms(2026, 2), "BTC", 5.0), FundingEvent(W, month_ms(2026, 3), "BTC", 999.0)]
        out = tier2_from_fills(fills, funding, NOW)
        self.assertEqual(out["months_active"], 2)
        self.assertEqual(out["monthly"]["2026-02"], -15.0)                   # funding counted inside an active month
        self.assertNotIn("2026-03", out["monthly"])                           # funding-only month excluded

    def test_round_trips_and_fees_follow_approved_definitions(self):
        fills = [Fill(W, month_ms(2026, 1), "BTC", "B", 100, 1, "Open Long", 0, 0, 1.0, 0, 1, 1),
                 Fill(W, month_ms(2026, 1, 16), "BTC", "A", 110, 1, "Close Long", 1, 10, 1.0, 0, 2, 2)]
        out = tier2_from_fills(fills, [], NOW)
        self.assertEqual(out["round_trips_total"], 1); self.assertEqual(out["monthly"]["2026-01"], 8.0)
        self.assertEqual(out["basis"], TIER2)
