"""Tier 0/1/2 orchestration against a fake provider: caps, buckets, backoff, recovery, metering,
labels-not-gates, priority reasons, and the stream's dedup/reconnect behaviour."""
import json
import os
import tempfile
import unittest

from wallet_judge.config import Settings
from wallet_judge.discovery import pipeline as pl
from wallet_judge.discovery.sources import add_manual
from wallet_judge.discovery.stream import SightingBuffer, StreamRun, select_coins
from wallet_judge.discovery.ws import WsClosed, WsError
from wallet_judge.models import EquityPoint, Sighting
from wallet_judge.providers.hyperliquid import HyperliquidProvider
from wallet_judge.store import Store

S = Settings("x", "127.0.0.1", 8060, False, False, 1.0, tier1_daily_cap=5000, tier2_daily_cap=20)
A = [f"0x{i:040x}" for i in range(1, 40)]
NOW = 1_796_500_000_000
WK = 7 * 86_400_000


def portfolio_payload(weeks, start_ms=NOW - 60 * WK, step=100.0):
    hist = [[start_ms + i * WK, str(i * step)] for i in range(weeks + 1)]
    return [["perpAllTime", {"pnlHistory": hist, "accountValueHistory": [[t, "5000"] for t, _ in hist], "vlm": "1"}]]


class FakeProvider(HyperliquidProvider):
    """Answers portfolio / clearinghouseState from a script; records every call; charges weight."""

    def __init__(self, portfolios=None, fail=(), equity=5000.0):
        super().__init__(limiter=pl.MeteredLimiter(sleep=lambda s: None), transport=self._t)
        self.portfolios, self.fail, self.equity, self.calls = portfolios or {}, set(fail), equity, []

    def _t(self, body):
        self.calls.append(body)
        u = body.get("user", "")
        if u in self.fail:
            raise ConnectionError("boom")
        if body["type"] == "portfolio":
            return self.portfolios.get(u, portfolio_payload(0))
        if body["type"] == "clearinghouseState":
            return {"marginSummary": {"accountValue": str(self.equity if not body.get("dex") else 0)}, "time": NOW}
        if body["type"] == "perpDexs":
            return []
        return {}

    def current_equity(self, wallet):      # keep the all-dex shape without 10 dex calls in tests
        self.post({"type": "clearinghouseState", "user": wallet})
        return EquityPoint(wallet, NOW, self.equity, "snapshot", basis="all_dex")


def seen(store, addr, coin="BTC", minute=NOW, count=1, seeds=(), source="ws_trades"):
    detail = {"sides": {"B": count}, "slots": {"0": count}, "seed_counterparties": list(seeds)}
    store.upsert_sightings([Sighting(addr, source, coin, minute - minute % 60_000, count, json.dumps(detail))])
    from wallet_judge.discovery.sources import ensure_candidate
    ensure_candidate(store, addr, minute)


class Base(unittest.TestCase):
    def setUp(self):
        self.store = Store(os.path.join(tempfile.mkdtemp(), "t.sqlite"))


class Tier0(Base):
    def test_profile_is_a_label_and_never_removes(self):
        seen(self.store, A[0], count=113)                        # 113 trades in one minute
        seen(self.store, A[1], count=2)
        pl.refresh_tier0(self.store, S, set(), NOW)
        mm, normal = self.store.candidate(A[0]), self.store.candidate(A[1])
        self.assertEqual(mm.profile, "market-maker-like"); self.assertEqual(normal.profile, "")
        self.assertEqual(mm.status, "tier1_pending")              # still in the pipeline
        self.assertIn("deprioritised, not excluded", mm.priority_reasons)
        self.assertLess(mm.priority, normal.priority)

    def test_priority_reasons_are_visible_and_seed_proximity_counts(self):
        seen(self.store, A[0], coin="BTC", seeds=["0xseed"]); seen(self.store, A[0], coin="ETH", minute=NOW + 86_400_000)
        pl.refresh_tier0(self.store, S, {"0xseed"}, NOW)
        c = self.store.candidate(A[0])
        for phrase in ("counterparty of 1 seed trade(s)", "seen on 2 coin(s)", "seen on 2 day(s)"):
            self.assertIn(phrase, c.priority_reasons)

    def test_decision_is_never_touched_by_the_pipeline(self):
        seen(self.store, A[0]); pl.set_decision(self.store, A[0], "watching", "hm", now_ms=NOW)
        pl.refresh_tier0(self.store, S, set(), NOW + 1)
        c = self.store.candidate(A[0]); self.assertEqual((c.decision, c.decision_note), ("watching", "hm"))
        with self.assertRaises(ValueError):
            pl.set_decision(self.store, A[0], "maybe", "", now_ms=NOW)


class Tier1(Base):
    def test_tier1_stores_proxy_metrics_and_real_weight(self):
        seen(self.store, A[0]); pl.refresh_tier0(self.store, S, set(), NOW)
        prov = FakeProvider({A[0]: portfolio_payload(40)})
        out = pl.run_pipeline(self.store, S, prov, tier2_cap=0, now_ms=NOW)
        self.assertEqual(out["tier1"], 1)
        t1 = self.store.tier1(A[0])
        self.assertEqual(t1["metrics"]["basis"], "tier1_weekly_pnl_proxy"); self.assertIn("proxy", t1["metrics"]["proxy_note"].lower())
        self.assertEqual(t1["api_weight"], 22.0)                  # portfolio 20 + clearinghouseState 2, actually charged
        self.assertEqual(out["api_weight"], 22.0)
        c = self.store.candidate(A[0]); self.assertEqual(c.status, "queued"); self.assertEqual(c.evidence_level, "adequate")

    def test_empty_account_is_screened_with_named_rule_and_reversible(self):
        seen(self.store, A[0]); pl.refresh_tier0(self.store, S, set(), NOW)
        prov = FakeProvider({A[0]: portfolio_payload(0)}, equity=0.0)
        pl.run_pipeline(self.store, S, prov, tier2_cap=0, now_ms=NOW)
        c = self.store.candidate(A[0]); self.assertEqual((c.status, c.screen_rule), ("screened_out", "empty_account"))
        pl.unscreen(self.store, A[0], now_ms=NOW)
        self.assertEqual(self.store.candidate(A[0]).status, "tier1_pending")

    def test_thin_evidence_is_a_level_not_a_gate(self):
        seen(self.store, A[0]); pl.refresh_tier0(self.store, S, set(), NOW)
        pl.run_pipeline(self.store, S, FakeProvider({A[0]: portfolio_payload(6)}), tier2_cap=0, now_ms=NOW)
        c = self.store.candidate(A[0])
        self.assertEqual(c.evidence_level, "thin"); self.assertEqual(c.status, "queued")   # still proceeds

    def test_failure_backs_off_then_parks_and_never_stops_the_run(self):
        seen(self.store, A[0]); seen(self.store, A[1]); pl.refresh_tier0(self.store, S, set(), NOW)
        prov = FakeProvider(fail={A[0]})
        out = pl.run_pipeline(self.store, S, prov, tier2_cap=0, now_ms=NOW)
        self.assertEqual((out["tier1"], out["failures"]), (2, 1))
        c = self.store.candidate(A[0]); self.assertEqual(c.status, "failed"); self.assertEqual(c.next_due_ms, NOW + 3_600_000)
        self.assertEqual(self.store.candidate(A[1]).status, "queued")
        pl.run_pipeline(self.store, S, prov, tier2_cap=0, now_ms=NOW + 1)        # not due yet
        self.assertEqual(self.store.candidate(A[0]).attempts, 1)
        for i, due in enumerate((3_600_000, 5 * 3_600_000, 29 * 3_600_000)):
            pl.run_pipeline(self.store, S, prov, tier2_cap=0, now_ms=NOW + due + 1)
        c = self.store.candidate(A[0]); self.assertEqual(c.attempts, 4); self.assertIn("parked", c.last_error); self.assertEqual(c.next_due_ms, 0)


class Caps(Base):
    def test_tier1_cap_is_enforced_across_runs_and_logged(self):
        for a in A[:5]: seen(self.store, a)
        pl.refresh_tier0(self.store, S, set(), NOW)
        prov = FakeProvider()
        out = pl.run_pipeline(self.store, S, prov, tier1_cap=3, tier2_cap=0, now_ms=NOW)
        self.assertEqual(out["tier1"], 3); self.assertIn("tier1", out["cap_hit"]); self.assertEqual(out["backlog"]["tier1_pending"], 2)
        out = pl.run_pipeline(self.store, S, prov, tier1_cap=3, tier2_cap=0, now_ms=NOW + 60_000)   # same day: no room
        self.assertEqual(out["tier1"], 0); self.assertIn("tier1", out["cap_hit"])
        out = pl.run_pipeline(self.store, S, prov, tier1_cap=3, tier2_cap=0, now_ms=NOW + 86_400_000)  # next day
        self.assertEqual(out["tier1"], 2)
        runs = self.store.runs("pipeline"); self.assertTrue(runs[1]["cap_hit"])

    def test_market_maker_bucket_cannot_starve_others(self):
        for a in A[:4]: seen(self.store, a, count=200)           # 4 market-maker-like
        for a in A[4:6]: seen(self.store, a, count=1)
        pl.refresh_tier0(self.store, S, set(), NOW)
        out = pl.run_pipeline(self.store, S, FakeProvider(), tier1_cap=10, tier2_cap=0, now_ms=NOW)
        done = {c.address for c in self.store.candidates(status="queued")}
        self.assertTrue(set(A[4:6]) <= done)                      # both normal wallets processed
        self.assertEqual(len(done & set(A[:4])), 2)              # 20% of 10 = 2 market makers this run
        self.assertEqual(out["backlog"]["tier1_pending"], 2)       # the rest wait, visibly

    def test_tier2_cap_and_priority_order(self):
        for i, a in enumerate(A[:3]):
            seen(self.store, a, seeds=["s"] if i == 1 else ())
        pl.refresh_tier0(self.store, S, {"s"}, NOW)
        calls = []
        orig = pl.tier2_one
        pl.tier2_one = lambda store, prov, c, now, *a: (calls.append(c.address), pl._set(store, c, now, status="evaluated"))[1]
        try:
            out = pl.run_pipeline(self.store, S, FakeProvider(), tier2_cap=1, now_ms=NOW)
        finally:
            pl.tier2_one = orig
        self.assertEqual(calls, [A[1]])                            # the seed counterparty went first
        self.assertIn("tier2_wallets", out["cap_hit"]); self.assertEqual(out["backlog"]["queued"], 2)   # legacy cap 1 -> 1 wallet / 0 vault slots

    def test_crash_recovery_requeues_stale_evaluating(self):
        seen(self.store, A[0]); c = self.store.candidate(A[0])
        pl._set(self.store, c, NOW - 3 * 3_600_000, status="evaluating")
        out = pl.run_pipeline(self.store, S, FakeProvider(), tier1_cap=0, tier2_cap=0, now_ms=NOW)
        self.assertEqual(out["recovered"], 1); self.assertEqual(self.store.candidate(A[0]).status, "queued")


class Stream(Base):
    def test_buffer_aggregates_per_address_coin_minute_with_sides_slots_and_seeds(self):
        b = SightingBuffer(seeds=[A[9]])
        t = NOW - NOW % 60_000 + 5_000
        for _ in range(3): b.add_trade({"coin": "BTC", "side": "B", "time": t, "users": [A[0], A[9]]})
        b.add_trade({"coin": "BTC", "side": "A", "time": t + 1000, "users": [A[9], A[0]]})
        b.add_trade({"coin": "BTC", "side": "A", "time": t + 61_000, "users": [A[0], A[1]]})   # next minute
        b.add_trade({"coin": "ETH", "side": "B", "time": t, "users": [A[0]]})                   # malformed: 1 user -> ignored
        rows = {(r.coin, r.minute_ms, r.address): r for r in b.drain()}
        r = rows[("BTC", t - t % 60_000, A[0])]
        self.assertEqual(r.count, 4)
        d = json.loads(r.detail)
        self.assertEqual(d["sides"], {"B": 3, "A": 1}); self.assertEqual(d["slots"], {"0": 3, "1": 1})
        self.assertEqual(d["seed_counterparties"], [A[9]]); self.assertIn("unverified", d["slot_note"])
        self.assertEqual(rows[("BTC", t - t % 60_000 + 60_000, A[0])].count, 1)
        self.assertEqual(b.trades, 5)

    def test_restart_over_the_same_minute_does_not_double_count(self):
        t = NOW - NOW % 60_000
        for _ in range(2):
            b = SightingBuffer(seeds=[]); b.add_trade({"coin": "BTC", "side": "B", "time": t, "users": [A[0], A[1]]})
            self.store.upsert_sightings(b.drain())
        self.assertEqual(self.store.sighting_summary(A[0])["total_count"], 1)

    def test_run_reconnects_with_backoff_resubscribes_and_records_everything(self):
        class FakeWs:
            n = 0
            def __init__(self, script): self.script, self.sent, self.frames_in = list(script), [], 0
            def connect(self):
                FakeWs.n += 1
                if FakeWs.n == 1: raise WsError("refused")       # first connect fails -> backoff
            def send_json(self, o): self.sent.append(o)
            def close(self): pass
            def recv_text(self):
                self.frames_in += 1
                if not self.script: return None
                x = self.script.pop(0)
                if isinstance(x, Exception): raise x
                return x
        scripts = [[], ['{"channel":"trades","data":[{"coin":"BTC","side":"B","time":%d,"users":["%s","%s"]}]}' % (NOW, A[0], A[1]),
                        "not json", WsClosed("bye")],
                   ['{"channel":"error","data":"bad sub"}', '{"channel":"trades","data":[{"coin":"ETH","side":"A","time":%d,"users":["%s","%s"]}]}' % (NOW, A[2], A[3])]]
        made = []
        def factory():
            ws = FakeWs(scripts[len(made)] if len(made) < len(scripts) else []); made.append(ws); return ws
        clock = {"t": 1000.0}; sleeps = []
        run = StreamRun(self.store, ["BTC", "ETH"], {"BTC": ["top30"], "ETH": ["seed"]}, seeds=[], skipped=["DEAD"],
                        ws_factory=factory, now=lambda: clock["t"], sleep=lambda s: (sleeps.append(s), clock.__setitem__("t", clock["t"] + s)))
        def tick(): clock["t"] += 0.5
        orig = FakeWs.recv_text
        def recv(self): tick(); return orig(self)
        FakeWs.recv_text = recv
        try:
            out = run.run(seconds=20)
        finally:
            FakeWs.recv_text = orig
        self.assertEqual(sleeps[0], 1)                                       # first backoff step
        self.assertGreaterEqual(out["reconnects"], 1)                        # the WsClosed
        self.assertEqual(made[1].sent[0]["subscription"]["coin"], "BTC"); self.assertEqual(len(made[1].sent), 2)   # resubscribed both
        self.assertEqual(len(made[2].sent), 2)
        self.assertEqual(out["malformed"], 1)                                # "not json" counted, stream continued
        self.assertEqual({c.address for c in self.store.candidates()}, set(A[:4]))
        sr = self.store.stream_runs()[0]
        self.assertEqual(sr["coins"], ["BTC", "ETH"]); self.assertEqual(sr["coin_sources"]["ETH"], ["seed"])
        self.assertTrue(any("DEAD" in e for e in sr["errors"])); self.assertTrue(any("bad sub" in e for e in sr["errors"]))
        self.assertIsNotNone(sr["ended_ms"])

    def test_select_coins_records_sources_and_skips_dead_coins(self):
        def post(b):
            if b["type"] == "metaAndAssetCtxs" and not b.get("dex"):
                return ({"universe": [{"name": n} for n in "ABCDE"]}, [{"dayNtlVlm": str(v)} for v in (5, 4, 3, 2, 1)])
            if b["type"] == "perpDexs": return [{"name": "xyz"}]
            return ({"universe": [{"name": "xyz:Q"}]}, [])
        coins, src, skipped = select_coins(post, seed_fill_coins=["B", "xyz:Q", "ZOMBIE"], top_n=2)
        self.assertEqual(coins, ["A", "B", "xyz:Q"]); self.assertEqual(src["B"], ["top30", "seed"]); self.assertEqual(skipped, ["ZOMBIE"])


class DexCache(Base):
    def test_dex_list_is_fetched_once_per_run(self):
        calls = []
        def transport(body):
            calls.append(body["type"])
            if body["type"] == "perpDexs": return [{"name": "xyz"}]
            if body["type"] == "portfolio": return portfolio_payload(10)
            return {"marginSummary": {"accountValue": "1"}, "time": NOW}
        prov = pl.CachedDexProvider(limiter=pl.MeteredLimiter(sleep=lambda s: None), transport=transport)
        for a in A[:3]: seen(self.store, a)
        pl.refresh_tier0(self.store, S, set(), NOW)
        pl.run_pipeline(self.store, S, prov, tier2_cap=0, now_ms=NOW)
        self.assertEqual(calls.count("perpDexs"), 1)                        # not 3
        # portfolio 20 + main clearinghouse 2 + one HIP-3 dex 2 = 24 per wallet; the dex list's 20 paid once
        self.assertEqual([x[0] for x in self.store.db.execute("SELECT api_weight FROM tier1_evidence ORDER BY fetched_ms")][1:], [24.0, 24.0])


class Operator(Base):
    def test_queue_now_and_manual_entry(self):
        add_manual(self.store, A[0], "tip", now_ms=NOW)
        c = pl.queue_now(self.store, A[0], now_ms=NOW)
        self.assertEqual(c.status, "queued"); self.assertIn("operator requested", c.priority_reasons)
