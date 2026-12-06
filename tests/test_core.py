import unittest
from datetime import datetime, timezone

from wallet_judge.copying.sizing import (MyEquitySnapshots, SizingConfig, SourceEquityLookup,
                                         evaluate_copyability, summarize)
from wallet_judge.models import (ALL_DEX, AssetMeta, Coverage, EquityPoint, Fill, FundingEvent,
                                 LedgerEvent, is_all_dex)
from wallet_judge.providers.hyperliquid import HyperliquidProvider, WeightLimiter, classify_perp_flow
from wallet_judge.scoring.impact import EquityConfig, impact_pct, modified_dietz_denominator, monthly_buckets
from wallet_judge.trades import build_orders, build_round_trips

W = "0xabc"
H = 3_600_000


def ms(s):
    return int(datetime.fromisoformat(s).replace(tzinfo=timezone.utc).timestamp() * 1000)


_tid = [0]


def fill(t, side, sz, px, start, pnl=0.0, fee=0.0, oid=None, coin="BTC", dir="", liq=False):
    _tid[0] += 1
    return Fill(W, ms(t), coin, side, px, sz, dir, start, pnl, fee, 0.0, oid or _tid[0], _tid[0], liq)


def cov(truncated=False, earliest=None):
    return Coverage(W, "fills", earliest, None, 0, truncated)


APPROVED = EquityConfig(approved=True)


def eqp(t, v):
    return EquityPoint(W, ms(t), v, "perpAllTime")


def flow(t, amt, kind="deposit"):
    return LedgerEvent(W, ms(t), kind, abs(amt), amt)


class ImpactFormula(unittest.TestCase):
    def test_pct(self):
        self.assertAlmostEqual(impact_pct(500, 10_000), 5.0)
        self.assertAlmostEqual(impact_pct(-500, 10_000), -5.0)   # losses stay negative

    def test_dietz_no_flows(self):
        e = modified_dietz_denominator([eqp("2026-01-01T02:00", 10_000)], [], "2026-01", APPROVED)
        self.assertEqual((e.status, e.denominator), ("reliable", 10_000))

    def test_dietz_time_weighted_flow(self):
        # 31-day month; deposit of 3410 (11%) with 10 days left counts 1100.
        e = modified_dietz_denominator([eqp("2026-01-01", 31_000)], [flow("2026-01-22", 3410)], "2026-01", APPROVED)
        self.assertAlmostEqual(e.denominator, 32_100)
        self.assertEqual(e.status, "approximate")                 # 10% of V_start exceeded
        e = modified_dietz_denominator([eqp("2026-01-01", 31_000)], [flow("2026-01-22", -1000, "withdraw")], "2026-01", APPROVED)
        self.assertEqual(e.status, "reliable")

    def test_dietz_unavailable_cases(self):
        self.assertEqual(modified_dietz_denominator([eqp("2026-01-01T07:00", 1)], [], "2026-01", APPROVED).status, "unavailable")
        e = modified_dietz_denominator([eqp("2026-01-01", 1000)], [flow("2026-01-05", 600)], "2026-01", APPROVED)
        self.assertIn("flows", e.reason)
        unk = LedgerEvent(W, ms("2026-01-05"), "vaultDeposit", 5, None)
        e = modified_dietz_denominator([eqp("2026-01-01", 1000)], [unk], "2026-01", APPROVED)
        self.assertIn("vaultDeposit", e.reason)

    def test_gap_flow_adjustment(self):
        # Point 2h before month start, deposit 1h before: V_start = point + deposit, not an in-month flow.
        e = modified_dietz_denominator([eqp("2025-12-31T22:00", 1000)], [flow("2025-12-31T23:00", 50)], "2026-01", APPROVED)
        self.assertEqual((e.v_start, e.denominator, e.flow_events), (1050, 1050, 0))

    def test_pending_approval_by_default(self):
        e = modified_dietz_denominator([eqp("2026-01-01", 1000)], [], "2026-01", EquityConfig(approved=False))
        self.assertEqual(e.status, "pending_approval")

    def test_classify_flows(self):
        self.assertEqual(classify_perp_flow(W, {"type": "deposit", "usdc": "100"}), 100)
        self.assertEqual(classify_perp_flow(W, {"type": "withdraw", "usdc": "-100", "fee": "1"}), -100)
        self.assertEqual(classify_perp_flow(W, {"type": "accountClassTransfer", "usdc": "5", "toPerp": False}), -5)
        self.assertEqual(classify_perp_flow(W, {"type": "internalTransfer", "usdc": "5", "user": "0xother", "destination": W}), 5)
        self.assertEqual(classify_perp_flow(W, {"type": "spotTransfer", "usdcValue": "5"}), 0.0)
        self.assertIsNone(classify_perp_flow(W, {"type": "vaultDeposit", "vault": "0x1", "usdc": "5"}))
        self.assertEqual(classify_perp_flow(W, {"type": "send", "user": W, "destination": "0xother",
                                                "token": "USDC", "amount": "7", "usdcValue": "7"}), -7)
        # self-send, perp -> spot: leaves the measured account (see SelfSendBoundaryRule)
        self.assertEqual(classify_perp_flow(W, {"type": "send", "user": W, "destination": W,
                                                "sourceDex": "", "destinationDex": "spot",
                                                "token": "USDC", "amount": "7", "usdcValue": "7"}), -7)


class RoundTrips(unittest.TestCase):
    def test_partial_closes_count_once(self):
        fs = [fill("2026-01-02", "B", 2, 100, 0, fee=0.2),
              fill("2026-01-03", "A", 1, 110, 2, pnl=10, fee=0.1),
              fill("2026-02-03", "A", 1, 120, 1, pnl=20, fee=0.1)]
        rts = build_round_trips(fs)
        self.assertEqual(len(rts), 1)
        rt = rts[0]
        self.assertEqual(rt.close_status, "closed")
        self.assertAlmostEqual(rt.net_pnl, 30 - 0.4)
        months = {b.month: b for b in monthly_buckets(fs, [], cov())}
        self.assertEqual(months["2026-01"].trades, 0)      # partial close is not a trade
        self.assertEqual(months["2026-02"].trades, 1)      # counted in the close month
        self.assertAlmostEqual(months["2026-01"].net_pnl, 10 - 0.3)  # fill-month basis
        self.assertAlmostEqual(months["2026-02"].net_pnl, 20 - 0.1)

    def test_flip_closes_and_opens(self):
        fs = [fill("2026-01-02", "B", 1, 100, 0),
              fill("2026-01-03", "A", 3, 90, 1, pnl=-10, fee=0.3),   # long 1 -> short 2
              fill("2026-01-04", "B", 2, 80, -2, pnl=20)]
        rts = build_round_trips(fs)
        self.assertEqual([r.close_status for r in rts], ["flipped", "closed"])
        self.assertAlmostEqual(rts[0].fees, 0.1)
        self.assertAlmostEqual(rts[1].fees, 0.2)
        self.assertEqual(rts[1].direction, -1)

    def test_opened_before_data_and_open_position(self):
        fs = [fill("2026-01-02", "A", 1, 100, 1, pnl=5), fill("2026-01-05", "B", 1, 100, 0)]
        rts = build_round_trips(fs)
        self.assertTrue(rts[0].opened_before_data and rts[0].is_closed)
        self.assertFalse(rts[1].is_closed)

    def test_spot_excluded(self):
        fs = [fill("2026-01-02", "B", 1, 1, 0, coin="@107"), fill("2026-01-02", "B", 1, 1, 0, coin="#6740")]
        self.assertEqual(build_round_trips(fs), [])


class MonthlyBuckets(unittest.TestCase):
    def test_no_trade_month_is_na(self):
        fs = [fill("2026-01-02", "B", 1, 100, 0), fill("2026-03-02", "A", 1, 110, 1, pnl=10)]
        fund = [FundingEvent(W, ms("2026-02-10"), "BTC", -1.5)]
        pts = [eqp("2026-01-01", 1000), eqp("2026-02-01", 1000), eqp("2026-03-01", 1000)]
        months = {b.month: b for b in monthly_buckets(fs, fund, cov(), equity=pts, cfg=APPROVED)}
        feb = months["2026-02"]
        self.assertEqual((feb.fills, feb.trades, feb.win_rate, feb.impact_pct, feb.impact_status),
                         (0, 0, None, None, "no_trades"))
        self.assertAlmostEqual(feb.net_pnl, -1.5)                 # dollar P&L still shown
        self.assertEqual(feb.sign, "negative")
        mar = months["2026-03"]
        self.assertAlmostEqual(mar.impact_pct, 1.0)               # 10 / 1000, no win-rate or trade multiplier
        self.assertEqual((mar.trades, mar.win_rate), (1, 1.0))
        jan = months["2026-01"]
        self.assertEqual(jan.impact_pct, 0.0)                     # traded, no realised P&L
        self.assertIsNone(jan.win_rate)

    def test_negative_month_kept_negative(self):
        fs = [fill("2026-01-02", "B", 1, 100, 0), fill("2026-01-03", "A", 1, 90, 1, pnl=-10)]
        b = monthly_buckets(fs, [], cov(), equity=[eqp("2026-01-01", 200)], cfg=APPROVED)[0]
        self.assertAlmostEqual(b.impact_pct, -5.0)
        self.assertEqual((b.win_rate, b.sign), (0.0, "negative"))

    def test_equity_missing_shows_dollars_only(self):
        fs = [fill("2026-01-02", "B", 1, 100, 0), fill("2026-01-03", "A", 1, 90, 1, pnl=-10)]
        b = monthly_buckets(fs, [], cov(), cfg=APPROVED)[0]
        self.assertEqual((b.impact_pct, b.impact_status), (None, "equity_unavailable"))
        self.assertAlmostEqual(b.net_pnl, -10)

    def test_default_is_pending_approval(self):
        fs = [fill("2026-01-02", "B", 1, 100, 0)]
        b = monthly_buckets(fs, [], cov(), equity=[eqp("2026-01-01", 200)], cfg=EquityConfig(approved=False))[0]
        self.assertEqual(b.impact_status, "pending_approval")

    def test_truncated_history(self):
        fs = [fill("2026-03-05", "B", 1, 100, 0)]
        c = cov(True, ms("2026-03-05"))
        months = {b.month: b for b in monthly_buckets(fs, [], c, first_month="2026-01", last_month="2026-04")}
        self.assertEqual(months["2026-01"].data_status, "no_data")
        self.assertIsNone(months["2026-01"].impact_pct)
        self.assertEqual(months["2026-03"].data_status, "partial")
        self.assertEqual(months["2026-04"].data_status, "complete")


class CopySizing(unittest.TestCase):
    assets = {"BTC": AssetMeta("BTC", 5, 40, False), "OLD": AssetMeta("OLD", 0, 3, True)}
    cfg = SizingConfig()

    def run_eval(self, fs, src_pts, ledger=(), mine=(EquityPoint("me", 0, 1000, "manual"),), mode="historical"):
        lookup = SourceEquityLookup(src_pts, list(ledger), self.cfg)
        return evaluate_copyability(build_orders(fs), lookup, MyEquitySnapshots(list(mine), mode), self.assets, self.cfg)

    def test_same_pct(self):
        fs = [fill("2026-01-02T12:00", "B", 1, 500, 0)]
        ev = self.run_eval(fs, [EquityPoint(W, ms("2026-01-02T11:30"), 10_000, "perpDay")])[0]
        self.assertAlmostEqual(ev.pct_of_equity, 0.05)
        self.assertAlmostEqual(ev.copy_notional, 50)
        self.assertTrue(ev.copyable)
        self.assertEqual(ev.source_equity_reliability, "ok")
        self.assertEqual(ev.my_equity, 1000)

    def test_below_minimum_not_rounded(self):
        fs = [fill("2026-01-02T12:00", "B", 1, 50, 0)]
        ev = self.run_eval(fs, [EquityPoint(W, ms("2026-01-02T11:30"), 10_000, "perpDay")])[0]
        self.assertAlmostEqual(ev.copy_notional, 5)
        self.assertFalse(ev.copyable)
        self.assertIn("below $10", ev.reason)

    def test_stale_and_unavailable(self):
        fs = [fill("2026-01-02T12:00", "B", 1, 500, 0)]
        pts = [EquityPoint(W, ms("2026-01-02T02:00"), 10_000, "perpWeek")]
        ev = self.run_eval(fs, pts)[0]
        self.assertEqual(ev.source_equity_reliability, "stale")
        self.assertTrue(ev.copyable)
        ev = self.run_eval(fs, [EquityPoint(W, ms("2025-12-30"), 10_000, "perpMonth")])[0]
        self.assertEqual(ev.source_equity_reliability, "unavailable")
        self.assertIsNone(ev.copy_notional)
        self.assertFalse(ev.copyable)

    def test_ledger_between_point_and_trade_is_stale(self):
        fs = [fill("2026-01-02T12:00", "B", 1, 500, 0)]
        pts = [EquityPoint(W, ms("2026-01-02T11:30"), 10_000, "perpDay")]
        ev = self.run_eval(fs, pts, [LedgerEvent(W, ms("2026-01-02T11:45"), "deposit", 5000)])[0]
        self.assertEqual(ev.source_equity_reliability, "stale")

    def test_my_equity_snapshot_modes(self):
        fs = [fill("2026-01-02T12:00", "B", 1, 500, 0)]
        pts = [EquityPoint(W, ms("2026-01-02T11:30"), 10_000, "perpDay")]
        mine = [EquityPoint("me", ms("2026-02-01"), 1000, "manual")]
        ev = self.run_eval(fs, pts, mine=mine)[0]
        self.assertFalse(ev.copyable)
        self.assertIn("no equity snapshot", ev.reason)
        ev = self.run_eval(fs, pts, mine=mine, mode="today")[0]
        self.assertTrue(ev.copyable)
        self.assertEqual(ev.my_equity_ms, ms("2026-02-01"))

    def test_delisted_and_closes_skipped(self):
        fs = [fill("2026-01-02T12:00", "B", 1, 500, 0, coin="OLD"),
              fill("2026-01-03T12:00", "A", 1, 500, 1, coin="OLD", pnl=1)]
        evs = self.run_eval(fs, [EquityPoint(W, ms("2026-01-02T11:30"), 10_000, "perpDay")])
        self.assertEqual(len(evs), 1)
        self.assertEqual(evs[0].reason, "asset delisted")
        self.assertEqual(summarize(evs)["not_copyable_by_reason"], {"asset delisted": 1})


class Provider(unittest.TestCase):
    def test_pagination_dedupe_truncation(self):
        rows = [{"time": 1000 + i, "coin": "BTC", "side": "B", "px": "1", "sz": "1", "dir": "Open Long",
                 "startPosition": str(i), "closedPnl": "0", "fee": "0", "oid": i, "tid": i, "hash": "h"}
                for i in range(10_000)]
        calls = []

        def transport(body):
            calls.append(body["startTime"])
            return [r for r in rows if r["time"] >= body["startTime"]][:2000]

        p = HyperliquidProvider(transport=transport, limiter=WeightLimiter(sleep=lambda s: None))
        fills, c = p.fills(W)
        self.assertEqual(len(fills), 10_000)
        self.assertFalse(c.truncated)         # >10k fills is not itself truncation; first fill starts flat
        self.assertEqual(len({f.tid for f in fills}), 10_000)

    def test_portfolio_parsing(self):
        data = [["perpDay", {"accountValueHistory": [[2000, "105.5"]]}],
                ["perpAllTime", {"accountValueHistory": [[1000, "100"], [2000, "105"]]}],
                ["day", {"accountValueHistory": [[2000, "999"]]}]]
        p = HyperliquidProvider(transport=lambda b: data, limiter=WeightLimiter(sleep=lambda s: None))
        pts, _ = p.equity_history(W)
        self.assertEqual([(x.time_ms, x.account_value, x.series) for x in pts],
                         [(1000, 100.0, "perpAllTime"), (2000, 105.5, "perpDay")])


if __name__ == "__main__":
    unittest.main()


class Unrealised(unittest.TestCase):
    def test_positions_at_avg_entry(self):
        from wallet_judge.trades import positions_at
        fs = [fill("2026-01-02", "B", 1, 100, 0), fill("2026-01-03", "B", 1, 200, 1),
              fill("2026-01-04", "A", 1, 180, 2, pnl=30)]
        p = positions_at(fs, ms("2026-02-01"))["BTC"]
        self.assertEqual((p.size, p.avg_entry), (1, 150))
        p = positions_at([fill("2026-01-02", "A", 1, 100, 3)], ms("2026-02-01"))["BTC"]
        self.assertEqual((p.size, p.avg_entry), (2, None))   # opened before data

    def test_month_end_warning(self):
        fs = [fill("2026-01-02", "B", 1, 100, 0), fill("2026-01-03", "A", 0.5, 110, 1, pnl=5)]
        marks = {("BTC", ms("2026-02-01")): 60.0}
        b = monthly_buckets(fs, [], cov(), equity=[eqp("2026-01-01", 200)], cfg=APPROVED, marks=marks)[0]
        self.assertAlmostEqual(b.unrealised_pnl, 0.5 * (60 - 100))   # -20
        self.assertAlmostEqual(b.open_exposure, 30)
        self.assertAlmostEqual(b.impact_pct, 2.5)                    # Impact stays realised only
        self.assertIn("10.0% of equity", b.unrealised_warning)
        self.assertIn("wipes out", b.unrealised_warning)

    def test_missing_mark_is_flagged(self):
        fs = [fill("2026-01-02", "B", 1, 100, 0)]
        b = monthly_buckets(fs, [], cov(), equity=[eqp("2026-01-01", 200)], cfg=APPROVED)[0]
        self.assertEqual(b.unrealised_status, "unavailable")
        self.assertIn("no mark price", b.unrealised_warning)


class SignNormalisation(unittest.TestCase):
    def test_unsigned_short_start_is_fixed(self):
        from wallet_judge.trades import positions_at
        fs = [fill("2026-01-02", "A", 2, 100, 0, dir="Open Short"),
              fill("2026-01-03", "A", 1, 100, 2, dir="Open Short"),      # unsigned: should be -2
              fill("2026-01-04", "B", 3, 90, 3, dir="Close Short", pnl=30)]
        self.assertEqual(positions_at(fs, ms("2026-02-01")), {})
        rts = build_round_trips(fs)
        self.assertEqual([r.close_status for r in rts], ["closed"])


def raw(t_ms, side, sz, start, tid, coin="BTC", dir="", pnl=0.0):
    """A fill with an explicit tid: Hyperliquid's tid is a random id, not a sequence."""
    return Fill(W, t_ms, coin, side, 100.0, sz, dir, start, pnl, 0.0, 0.0, 1, tid)


class ExecutionOrder(unittest.TestCase):
    """Every fill of one order carries the same millisecond, so same-ms fills must be ordered by
    chaining startPosition -> end position, not by tid."""

    def test_same_ms_fills_are_chained_not_tid_sorted(self):
        from wallet_judge.trades import order_fills, positions_at
        t = ms("2026-01-02")
        close = [raw(t + 1, "A", 4, 10, tid=50, dir="Close Long"),
                 raw(t + 1, "A", 3, 6, tid=10, dir="Close Long"),
                 raw(t + 1, "A", 2, 3, tid=99, dir="Close Long"),
                 raw(t + 1, "A", 1, 1, tid=30, dir="Close Long", pnl=7)]
        fs = [raw(t, "B", 10, 0, tid=70, dir="Open Long")] + close
        self.assertEqual([f.start_position for f in order_fills(fs)], [0, 10, 6, 3, 1])
        self.assertEqual(positions_at(fs, t + 2), {})          # flat, as the exchange reports
        rts = build_round_trips(fs)
        self.assertEqual([(r.close_status, r.fill_count) for r in rts], [("closed", 5)])

    def test_open_and_close_inside_one_ms_is_not_read_as_truncated(self):
        from wallet_judge.trades import coins_starting_mid_position, order_fills
        t = ms("2026-01-02")
        fs = [raw(t, "A", 5, 5, tid=9, dir="Close Long", pnl=3),       # lower tid, but happens second
              raw(t, "B", 5, 0, tid=80, dir="Open Long")]
        self.assertEqual([f.start_position for f in order_fills(fs)], [0, 5])
        self.assertEqual(coins_starting_mid_position(fs), [])

    def test_unchainable_fills_keep_a_deterministic_order(self):
        from wallet_judge.trades import order_fills
        t = ms("2026-01-02")
        fs = [raw(t, "A", 1, 4, tid=40), raw(t, "A", 1, 9, tid=20)]    # a gap: neither follows the other
        self.assertEqual([f.tid for f in order_fills(fs)], [20, 40])


class SendDexScope(unittest.TestCase):
    """`send` legs carry sourceDex/destinationDex: "" = main perp dex, "spot" = spot account,
    anything else = a HIP-3 perp dex. Only a leg on a perp dex moves perp equity."""

    OTHER = "0xdef"

    def send(self, src, dst, src_dex, dst_dex, token="USDC", value="1000.0"):
        return {"type": "send", "user": src, "destination": dst, "sourceDex": src_dex,
                "destinationDex": dst_dex, "token": token, "amount": value, "usdcValue": value}

    def test_spot_to_spot_is_not_a_perp_flow(self):
        out = self.send(W, self.OTHER, "spot", "spot")
        self.assertEqual(classify_perp_flow(W, out), 0.0)
        inn = self.send(self.OTHER, W, "spot", "spot")
        self.assertEqual(classify_perp_flow(W, inn), 0.0)

    def test_spot_to_spot_non_usdc_is_not_a_perp_flow(self):
        # Perp margin is USDC-only, so a token transfer between spot ledgers cannot touch it.
        self.assertEqual(classify_perp_flow(W, self.send(W, self.OTHER, "spot", "spot", token="UETH")), 0.0)

    def test_leg_on_a_perp_dex_still_counts(self):
        self.assertEqual(classify_perp_flow(W, self.send(self.OTHER, W, "spot", "")), 1000.0)
        self.assertEqual(classify_perp_flow(W, self.send(W, self.OTHER, "", "spot")), -1000.0)
        self.assertEqual(classify_perp_flow(W, self.send(W, self.OTHER, "", "")), -1000.0)


    def test_non_usdc_touching_a_perp_dex_stays_unclassified(self):
        self.assertIsNone(classify_perp_flow(W, self.send(self.OTHER, W, "spot", "", token="UETH")))


class CurrentEquityDexScope(unittest.TestCase):
    """A snapshot must be the same quantity as the `portfolio` series: all perp dexes, not just main."""

    def test_snapshot_sums_every_perp_dex(self):
        calls = []

        def transport(body):
            calls.append(body)
            if body["type"] == "perpDexs":
                return [{"name": "xyz"}, {"name": "flx"}]
            dex = body.get("dex")
            value = {None: "1000.0", "xyz": "4000.0", "flx": "0.0"}[dex]
            return {"marginSummary": {"accountValue": value}, "time": 1_700_000_000_000}

        p = HyperliquidProvider(transport=transport, limiter=WeightLimiter(sleep=lambda s: None))
        pt = p.current_equity(W)
        self.assertEqual(pt.account_value, 5000.0)
        self.assertEqual(pt.series, "snapshot")
        self.assertIn({"type": "clearinghouseState", "user": W, "dex": "xyz"}, calls)


class SelfSendBoundaryRule(unittest.TestCase):
    """Harry's approved rule (2026-12-06): the measured account is EVERY perp dex, so a self-send is a
    flow only when it crosses the spot boundary. perp->spot = out, spot->perp = in, perp->perp = 0."""

    def send(self, src_dex, dst_dex, value="1000.0", who=W, to=W):
        return {"type": "send", "user": who, "destination": to, "sourceDex": src_dex,
                "destinationDex": dst_dex, "token": "USDC", "amount": value, "usdcValue": value}

    def test_all_six_transfer_directions(self):
        cases = [("", "spot", -1000.0),       # main perp -> spot: leaves
                 ("spot", "", +1000.0),       # spot -> main perp: enters
                 ("", "xyz", 0.0),            # main perp -> HIP-3 dex: internal
                 ("xyz", "", 0.0),            # HIP-3 dex -> main perp: internal
                 ("spot", "xyz", +1000.0),    # spot -> HIP-3 dex: enters (xyz is perp-side)
                 ("xyz", "spot", -1000.0)]    # HIP-3 dex -> spot: leaves
        for src_dex, dst_dex, expected in cases:
            with self.subTest(source=src_dex or "(perp)", dest=dst_dex or "(perp)"):
                self.assertEqual(classify_perp_flow(W, self.send(src_dex, dst_dex)), expected)

    def test_spot_to_spot_self_send_is_still_zero(self):
        self.assertEqual(classify_perp_flow(W, self.send("spot", "spot")), 0.0)

    def test_non_usdc_self_send_stays_unclassified(self):
        d = self.send("", "xyz")
        d["token"] = "UETH"
        self.assertIsNone(classify_perp_flow(W, d))

    # --- the two accountClassTransfer coincidences, from live data -----------------------------
    # Resolved as DISTINCT movements, not one movement double-reported: only 2 of 329 ACTs have any
    # nearby self-send (0.6%, stable from +/-60s to +/-1h), and in both pairs the directions are
    # opposite - which a single movement cannot be. So both events count toward gross.

    def test_coincident_pair_1_october_2025_does_not_double_count(self):
        """ACT +2,000 spot->perp, then a self-send moving the same 2,000 main perp -> xyz."""
        led = [LedgerEvent(W, ms("2025-10-16T10:13:33"), "accountClassTransfer", 2000.0,
                           classify_perp_flow(W, {"type": "accountClassTransfer", "usdc": "2000.0",
                                                  "toPerp": True})),
               LedgerEvent(W, ms("2025-10-16T10:14:05"), "send", 2000.0,
                           classify_perp_flow(W, self.send("", "xyz", "2000.0")))]
        self.assertEqual([e.perp_flow for e in led], [2000.0, 0.0])
        me = modified_dietz_denominator([eqp("2025-10-01", 100_000)], led, "2025-10", APPROVED)
        self.assertEqual(me.flows_net, 2000.0)
        self.assertEqual(me.flows_gross, 2000.0)   # counted once: the xyz leg is internal
        self.assertEqual(me.flow_events, 1)

    def test_coincident_pair_2_january_2026_counts_both_events(self):
        """Self-send spot->perp 14,172.82 then ACT perp->spot 14,171.82: amounts differ by $1.00 and
        directions are opposite, so they are two movements. Net is ~$1 but gross is both."""
        led = [LedgerEvent(W, ms("2026-01-27T16:32:06"), "send", 14172.82,
                           classify_perp_flow(W, self.send("spot", "", "14172.82"))),
               LedgerEvent(W, ms("2026-01-27T16:32:37"), "accountClassTransfer", 14171.82,
                           classify_perp_flow(W, {"type": "accountClassTransfer", "usdc": "14171.82",
                                                  "toPerp": False}))]
        self.assertEqual([e.perp_flow for e in led], [14172.82, -14171.82])
        me = modified_dietz_denominator([eqp("2026-01-01", 100_000)], led, "2026-01", APPROVED)
        self.assertAlmostEqual(me.flows_net, 1.00, places=2)
        self.assertAlmostEqual(me.flows_gross, 28344.64, places=2)   # NOT deduplicated
        self.assertEqual(me.flow_events, 2)

    # --- the gates still key off gross, now fed by self-send flows ------------------------------

    def _month_with_self_send_gross(self, amounts):
        led = [LedgerEvent(W, ms(f"2026-03-{10 + i:02d}"), "send", a,
                           classify_perp_flow(W, self.send("", "spot", str(a))))
               for i, a in enumerate(amounts)]
        return modified_dietz_denominator([eqp("2026-03-01", 100_000)], led, "2026-03", APPROVED)

    def test_gate_reliable_below_10_pct(self):
        me = self._month_with_self_send_gross([5_000])
        self.assertEqual(me.flows_gross, 5_000)
        self.assertEqual(me.status, "reliable")

    def test_gate_approximate_above_10_pct(self):
        me = self._month_with_self_send_gross([20_000])
        self.assertEqual(me.flows_gross, 20_000)
        self.assertEqual(me.status, "approximate")
        self.assertIn("20%", me.reason)

    def test_gate_unavailable_above_50_pct(self):
        me = self._month_with_self_send_gross([30_000, 30_000])
        self.assertEqual(me.flows_gross, 60_000)
        self.assertEqual(me.status, "unavailable")
        self.assertIsNone(me.denominator)
        self.assertIn("limit 50%", me.reason)


class EquityBasisProvenance(unittest.TestCase):
    """A snapshot written before 2026-12-06 was main-dex-only and understates a HIP-3 wallet ~5x.
    Nothing in a stored row distinguishes those from the all-dex ones written after, so an
    unknown-provenance snapshot must be refused for BOTH V_start and copy sizing."""

    def test_portfolio_series_without_a_basis_is_still_all_dex(self):
        # These come from `portfolio`, which reports the sum over every perp dex by construction.
        for series in ("perpAllTime", "perpMonth", "perpWeek", "perpDay"):
            self.assertTrue(is_all_dex(EquityPoint(W, 0, 1.0, series)), series)

    def test_snapshot_without_a_basis_is_refused(self):
        self.assertFalse(is_all_dex(EquityPoint(W, 0, 1.0, "snapshot")))

    def test_snapshot_is_trusted_only_when_it_declares_the_basis(self):
        self.assertTrue(is_all_dex(EquityPoint(W, 0, 1.0, "snapshot", basis=ALL_DEX)))

    def test_unknown_series_without_a_basis_is_refused(self):
        self.assertFalse(is_all_dex(EquityPoint(W, 0, 1.0, "something_new")))

    def test_pre_fix_snapshot_cannot_be_chosen_for_v_start(self):
        stale = EquityPoint(W, ms("2026-03-01T00:30"), 9_000, "snapshot")           # no basis
        me = modified_dietz_denominator([stale], [], "2026-03", APPROVED)
        self.assertEqual(me.status, "unavailable")
        self.assertIn("no perp account-value point", me.reason)
        self.assertIsNone(me.v_start)
        fixed = EquityPoint(W, ms("2026-03-01T00:30"), 48_000, "snapshot", basis=ALL_DEX)
        ok = modified_dietz_denominator([fixed], [], "2026-03", APPROVED)
        self.assertEqual(ok.status, "reliable")
        self.assertEqual(ok.v_start, 48_000)

    def test_pre_fix_snapshot_cannot_be_chosen_for_copy_sizing(self):
        fs = [fill("2026-01-02T12:00", "B", 1, 500, 0)]
        stale = [EquityPoint(W, ms("2026-01-02T11:30"), 10_000, "snapshot")]         # no basis
        ev = CopySizing().run_eval(fs, stale)[0]
        self.assertEqual(ev.source_equity_reliability, "unavailable")
        self.assertFalse(ev.copyable)
        fixed = [EquityPoint(W, ms("2026-01-02T11:30"), 10_000, "snapshot", basis=ALL_DEX)]
        ev = CopySizing().run_eval(fs, fixed)[0]
        self.assertEqual(ev.source_equity_reliability, "ok")
        self.assertAlmostEqual(ev.pct_of_equity, 0.05)

    def test_migration_is_additive_and_rewrites_no_stored_value(self):
        import os
        import sqlite3
        import tempfile
        from wallet_judge.store import Store
        path = os.path.join(tempfile.mkdtemp(), "legacy.sqlite")
        legacy = sqlite3.connect(path)      # the pre-migration schema, without `basis`
        legacy.execute("CREATE TABLE equity (wallet TEXT, time_ms INTEGER, account_value REAL, "
                       "series TEXT, PRIMARY KEY (wallet, time_ms))")
        legacy.executemany("INSERT INTO equity VALUES (?,?,?,?)",
                           [(W, 1000, 9_024.67, "snapshot"), (W, 2000, 48_352.56, "perpWeek")])
        legacy.commit()
        legacy.close()

        store = Store(path)                 # constructing it runs the migration
        cols = {r[1] for r in store.db.execute("PRAGMA table_info(equity)")}
        self.assertIn("basis", cols)
        pts = store.equity(W)
        self.assertEqual([p.account_value for p in pts], [9_024.67, 48_352.56])   # values untouched
        self.assertEqual([p.basis for p in pts], [None, None])                    # not defaulted
        snap, hist = pts
        self.assertFalse(is_all_dex(snap))  # the legacy snapshot is refused
        self.assertTrue(is_all_dex(hist))   # the legacy portfolio point still works
        store.close()
