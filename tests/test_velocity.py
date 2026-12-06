import math
import unittest

from wallet_judge.models import Candle
from wallet_judge.scoring.velocity import BAR_MS, VelocityConfig, VelocityIndex, wallet_velocity
from wallet_judge.scoring.impact import month_key
from wallet_judge.trades import build_orders
from tests.test_core import fill

T0 = 1_767_225_600_000  # 2026-01-01T00:00Z, a 4h boundary


def series(coin, moves, start=T0, px=100.0):
    """Candles whose consecutive closes differ by the given log moves."""
    out = [Candle(coin, "4h", start, start + BAR_MS - 1, px, px, px, px, 0)]
    for i, m in enumerate(moves, 1):
        px = px * math.exp(m)
        out.append(Candle(coin, "4h", start + i * BAR_MS, start + (i + 1) * BAR_MS - 1, px, px, px, px, 0))
    return out


class Velocity(unittest.TestCase):
    def setUp(self):
        # 10 coins with steady per-bar moves 0.001..0.010; downward moves count the same as upward.
        self.c = {f"C{k}": series(f"C{k}", [(-1) ** i * 0.001 * k for i in range(50)]) for k in range(1, 11)}
        self.idx = VelocityIndex(self.c, VelocityConfig())

    def test_absolute_moves(self):
        t = T0 + 50 * BAR_MS + 1
        self.assertAlmostEqual(self.idx.asset_velocity("C3", t), 0.003)

    def test_percentile(self):
        t = T0 + 50 * BAR_MS + 1
        self.assertAlmostEqual(self.idx.percentile("C10", t), 95.0)
        self.assertAlmostEqual(self.idx.percentile("C1", t), 5.0)
        self.assertIsNone(self.idx.percentile("C1", T0 + 10 * BAR_MS))   # fewer than 42 bars yet

    def test_gap_breaks_window(self):
        cs = self.c["C5"][:20] + self.c["C5"][21:]
        idx = VelocityIndex({"C5": cs})
        self.assertIsNone(idx.asset_velocity("C5", T0 + 50 * BAR_MS))

    def test_wallet_bands_and_coverage(self):
        from datetime import datetime, timezone
        iso = lambda ms: datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
        t = T0 + 50 * BAR_MS + 60_000
        fs = [fill(iso(t), "B", 1, 100, 0, coin="C10"), fill(iso(t), "B", 1, 100, 0, coin="C9")]
        r = wallet_velocity(build_orders(fs), self.idx, month_key)
        self.assertEqual(r.label, "high")
        self.assertAlmostEqual(r.wallet_percentile, 90.0)
        fs.append(fill(iso(T0 + 5 * BAR_MS), "B", 1, 100, 0, coin="C1"))   # no data -> coverage 2/3
        r = wallet_velocity(build_orders(fs), self.idx, month_key)
        self.assertEqual(r.label, "insufficient")
        self.assertAlmostEqual(r.coverage, 2 / 3)


if __name__ == "__main__":
    unittest.main()
