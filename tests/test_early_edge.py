import unittest

from wallet_judge.models import Candle
from wallet_judge.scoring.early_edge import BAR5, EdgeConfig, early_edge, merge_entries
from wallet_judge.trades import build_orders
from tests.test_core import fill, ms


def candles(coin, closes_at):
    """closes_at: {close_time_ms: price} -> 5m candles."""
    return [Candle(coin, "5m", t - BAR5, t - 1, p, p, p, p, 0) for t, p in closes_at.items()]


class WorkedExample(unittest.TestCase):
    """The approved worked example: long ETH, fill 14:02:10 at 3,000."""

    def test_single_entry(self):
        fs = [fill("2026-11-20T14:02:10", "B", 1, 3000, 0, coin="ETH")]
        cs = {"ETH": candles("ETH", {ms("2026-11-20T14:05"): 3004, ms("2026-11-20T15:05"): 3019,
                                     ms("2026-11-20T13:00"): 2985})}
        r = early_edge(build_orders(fs), cs, EdgeConfig(min_entries=1))
        e = r.entries[0]
        self.assertEqual((e["copy_px"], e["exit_px"]), (3004, 3019))
        self.assertAlmostEqual(e["gross_bps"], 49.93, places=2)
        self.assertAlmostEqual(e["net_bps"], 40.93, places=2)
        self.assertAlmostEqual(e["runup_bps"], 50.25, places=2)
        self.assertAlmostEqual(e["delay_cost_bps"], 63.33 - 49.93, places=2)
        self.assertEqual(r.label, "positive_delayed_entry_edge")

    def test_short_direction(self):
        fs = [fill("2026-11-20T14:00:00", "A", 1, 3000, 0, coin="ETH")]   # exactly on a boundary
        cs = {"ETH": candles("ETH", {ms("2026-11-20T14:00"): 3000, ms("2026-11-20T15:00"): 2970})}
        e = early_edge(build_orders(fs), cs, EdgeConfig(min_entries=1)).entries[0]
        self.assertAlmostEqual(e["gross_bps"], 100.0)


class Labels(unittest.TestCase):
    def run_moves(self, moves):
        """One entry per hour+, each moving `m` bps from copy entry to +60m."""
        fs, closes = [], {}
        base = ms("2026-11-01")
        for i, m in enumerate(moves):
            t = base + i * 2 * 3_600_000 + 60_000
            fs.append(fill_at(t, i))
            c0 = base + i * 2 * 3_600_000 + BAR5
            closes[c0] = 100.0
            closes[c0 + 3_600_000] = 100.0 * (1 + m / 1e4)
        return early_edge(build_orders(fs), {"BTC": candles("BTC", closes)})

    def test_insufficient_is_neutral(self):
        r = self.run_moves([-50] * 29)
        self.assertEqual(r.label, "insufficient_data")

    def test_positive(self):
        r = self.run_moves([20] * 20 + [-5] * 10)
        self.assertEqual(r.label, "positive_delayed_entry_edge")

    def test_not_positive_after_fees(self):
        r = self.run_moves([6] * 24 + [-5] * 16)     # 60% hit, median gross 6, net -3
        self.assertEqual(r.label, "not_positive_after_fees")
        self.assertAlmostEqual(r.median_gross_bps, 6, places=6)
        self.assertAlmostEqual(r.median_net_bps, -3, places=6)

    def test_no_edge(self):
        r = self.run_moves([20] * 15 + [-5] * 15)    # 50% hit
        self.assertEqual(r.label, "no_delayed_entry_edge")

    def test_merge_window(self):
        fs = [fill("2026-11-01T10:00", "B", 1, 100, 0), fill("2026-11-01T10:30", "B", 1, 100, 1),
              fill("2026-11-01T11:30", "B", 1, 100, 2)]
        self.assertEqual(len(merge_entries(build_orders(fs))), 2)


def fill_at(t, i):
    from wallet_judge.models import Fill
    return Fill("0xabc", t, "BTC", "B", 100.0, 1.0, "Open Long", 0.0, 0.0, 0.0, 0.0, 10_000 + i, 10_000 + i)


if __name__ == "__main__":
    unittest.main()
