"""End to end on a fake provider: ingest -> store -> report -> CLI printing."""
import contextlib
import io
import os
import tempfile
import unittest

from wallet_judge import cli
from wallet_judge.copying.sizing import MyEquitySnapshots, SizingConfig
from wallet_judge.ingest import ingest_wallet
from wallet_judge.models import AssetMeta, Candle, Coverage, EquityPoint, LedgerEvent
from wallet_judge.providers.base import DataProvider
from wallet_judge.report import wallet_report
from wallet_judge.store import Store
from tests.test_core import W, eqp, fill, ms

DAY = 86_400_000


class Fake(DataProvider):
    def __init__(self):
        self.f = [fill("2026-01-02T12:00", "B", 1, 100, 0, fee=0.05),
                  fill("2026-01-20T12:00", "A", 1, 110, 1, pnl=10, fee=0.05),
                  fill("2026-02-03T12:00", "B", 2, 100, 0),
                  fill("2026-02-10T12:00", "A", 1, 90, 2, pnl=-10)]

    def fills(self, wallet, start_ms=0, end_ms=None):
        fs = [f for f in self.f if f.time_ms >= start_ms]
        return fs, Coverage(wallet, "fills", fs[0].time_ms if fs else None, None, len(fs), False)

    def funding(self, wallet, start_ms=0, end_ms=None):
        return [], Coverage(wallet, "funding", None, None, 0, False)

    def ledger(self, wallet, start_ms=0, end_ms=None):
        return [LedgerEvent(W, ms("2026-01-25"), "deposit", 150, 150)], Coverage(wallet, "ledger", None, None, 1, False)

    def equity_history(self, wallet):
        pts = [eqp("2026-01-01T01:00", 1000), eqp("2026-01-02T11:59", 1000), eqp("2026-02-01T00:00", 1110),
               eqp("2026-02-03T11:00", 1100)]
        return pts, Coverage(wallet, "equity", None, None, len(pts), False)

    def current_equity(self, wallet):
        return EquityPoint(wallet, ms("2026-03-05"), 1080, "snapshot")

    def assets(self):
        return {"BTC": AssetMeta("BTC", 5, 40, False)}

    def candles(self, coin, interval, start_ms, end_ms):
        return [Candle(coin, "1d", t, t + DAY - 1, 0, 0, 0, 80.0, 0) for t in range(start_ms, end_ms + 1, DAY)]

    def mids(self):
        return {"BTC": 85.0}


class EndToEnd(unittest.TestCase):
    def test_pipeline(self):
        now = ms("2026-03-05")
        with tempfile.TemporaryDirectory() as d:
            st = Store(os.path.join(d, "t.sqlite"))
            res = ingest_wallet(Fake(), st, W, now)
            self.assertEqual(res["total_fills"], 4)
            st.add_my_equity(ms("2026-01-01"), 500)
            r = wallet_report(st, W, MyEquitySnapshots(st.my_equity()), Fake().assets(), SizingConfig(), now)
            months = {m["month"]: m for m in r["months"]}
            jan, feb, mar = months["2026-01"], months["2026-02"], months["2026-03"]
            self.assertEqual(jan["impact_status"], "approximate")         # 15% deposit
            self.assertAlmostEqual(jan["net_pnl"], 9.9)
            self.assertAlmostEqual(feb["impact_pct"], -10 / 1110 * 100)
            self.assertAlmostEqual(feb["unrealised_pnl"], 1 * (80 - 100))  # 1 BTC left, month-end close 80
            self.assertEqual(feb["unrealised_warning"], "")                # 1.8% of equity: below 5% rule
            self.assertEqual(mar["impact_status"], "no_trades")
            self.assertAlmostEqual(mar["unrealised_pnl"], 85 - 100)        # current mid
            self.assertEqual(r["repeatability"]["label"], "insufficient")
            self.assertEqual(r["copyability"]["summary"]["entries"], 2)
            self.assertFalse(any(f.startswith("UNREALISED_WARNING") for f in r["flags"]))
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                cli.print_wallet(r)
            self.assertIn("INSUFFICIENT", buf.getvalue())
            print(buf.getvalue())


if __name__ == "__main__":
    unittest.main()
