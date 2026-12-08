"""Decoupled daily job: light equity pass for all, weekly-spread full refresh, locks, failure isolation, measurement."""
import os
import tempfile
import unittest
from unittest import mock

from wallet_judge import daily
from wallet_judge.models import Coverage, EquityPoint
from wallet_judge.store import Store
from tests.test_pipeline import NOW, A, FakeProvider, portfolio_payload

D = 86_400_000


class Planner(unittest.TestCase):
    def setUp(self):
        self.store = Store(os.path.join(tempfile.mkdtemp(), "t.sqlite"))
        for i, w in enumerate(A[:14]):
            self.store.add_wallet(w, now_ms=NOW)
        # fills coverage ages: wallets 0-6 fetched 8..14 days ago (due), 7-9 fetched 1 day ago (fresh), 10-13 never (due)
        for i, w in enumerate(A[:7]):
            self.store.put_coverage(Coverage(w, "fills", 1, 2, 10, False), NOW - (8 + i) * D)
        for w in A[7:10]:
            self.store.put_coverage(Coverage(w, "fills", 1, 2, 10, False), NOW - 1 * D)

    def test_due_oldest_first_never_ingested_first_and_spread_over_the_week(self):
        p = daily.plan_full_refresh(self.store, NOW, every_days=7)
        self.assertEqual((p["tracked"], p["due"], p["cap"]), (14, 11, 2))            # ceil(14/7) = 2 per day
        self.assertEqual(p["full"], [A[10], A[11]])                                     # never-ingested (age 0) come first
        self.assertEqual(len(p["deferred"]), 9)
        p = daily.plan_full_refresh(self.store, NOW, every_days=7, per_day=6)
        self.assertEqual(p["full"], [A[10], A[11], A[12], A[13], A[6], A[5]])          # then oldest fetched first
        self.assertNotIn(A[7], p["full"] + p["deferred"])                              # fresh ones are not due at all

    def test_high_output_wallets_are_refreshed_before_the_fills_window_is_exceeded(self):
        # fetched 3 days ago (not yet weekly-due) but ~3,400 fills/day -> ~10k since then > 8k safe window
        hf = A[20]; self.store.add_wallet(hf, now_ms=NOW)
        self.store.put_coverage(Coverage(hf, "fills", NOW - 7 * D, NOW - 3 * D, 13_600, True), NOW - 3 * D)
        slow = A[21]; self.store.add_wallet(slow, now_ms=NOW)
        self.store.put_coverage(Coverage(slow, "fills", NOW - 400 * D, NOW - 3 * D, 4_000, False), NOW - 3 * D)   # 10/day
        p = daily.plan_full_refresh(self.store, NOW, every_days=7, per_day=1)
        self.assertEqual(p["continuity"], [hf]); self.assertEqual(p["full"][0], hf)                 # never deferred by the cap
        self.assertNotIn(slow, p["full"] + p["deferred"]); self.assertEqual(len(p["full"]), 2)     # cap still applies to the age-based set
        self.assertEqual(daily.plan_full_refresh(self.store, NOW - 2 * D, every_days=7)["continuity"], [])   # one day after fetch: ~3.4k < 8k

    def test_plan_is_deterministic_for_restart(self):
        self.assertEqual(daily.plan_full_refresh(self.store, NOW)["full"], daily.plan_full_refresh(self.store, NOW)["full"])


class LightPass(unittest.TestCase):
    def setUp(self):
        self.store = Store(os.path.join(tempfile.mkdtemp(), "t.sqlite"))

    def test_capture_stores_exchange_timestamps_snapshot_and_coverage_only(self):
        prov = FakeProvider({A[0]: portfolio_payload(3)})
        self.store.add_wallet(A[0], now_ms=NOW)
        r = daily.capture_equity(prov, self.store, A[0], NOW)
        pts = self.store.equity(A[0])
        self.assertEqual(r["history_points"], 4); self.assertEqual(len(pts), 5)        # 4 series points + 1 snapshot
        hist = [p for p in pts if p.series == "perpAllTime"]
        self.assertEqual([p.time_ms for p in hist], [NOW - 60 * 7 * D + i * 7 * D for i in range(4)])   # exchange timestamps kept
        snap = next(p for p in pts if p.series == "snapshot"); self.assertEqual((snap.time_ms, snap.basis), (NOW, "all_dex"))
        self.assertIsNotNone(self.store.coverage(A[0], "equity")); self.assertIsNone(self.store.coverage(A[0], "fills"))
        self.assertEqual(self.store.fills(A[0]), []); self.assertIsNone(self.store.report_cache(A[0]))    # light pass touches nothing else

    def test_rerun_is_idempotent_no_duplicate_points(self):
        prov = FakeProvider({A[0]: portfolio_payload(3)}); self.store.add_wallet(A[0], now_ms=NOW)
        daily.capture_equity(prov, self.store, A[0], NOW); daily.capture_equity(prov, self.store, A[0], NOW)
        self.assertEqual(len(self.store.equity(A[0])), 5)

    def test_snapshot_failure_keeps_history_and_is_noted(self):
        prov = FakeProvider({A[0]: portfolio_payload(2)})
        prov.current_equity = lambda w: (_ for _ in ()).throw(ConnectionError("down"))
        r = daily.capture_equity(prov, self.store, A[0], NOW)
        self.assertFalse(r["snapshot"]); self.assertEqual(len(self.store.equity(A[0])), 3)
        self.assertTrue(any("live snapshot failed" in n for n in self.store.coverage(A[0], "equity").notes))


class RunDaily(unittest.TestCase):
    def setUp(self):
        self.store = Store(os.path.join(tempfile.mkdtemp(), "t.sqlite"))
        for w in A[:4]:
            self.store.add_wallet(w, now_ms=NOW)
        self.store.put_coverage(Coverage(A[0], "fills", 1, 2, 10, False), NOW - 1 * D)      # fresh: no full refresh
        self.calls = []
        self._orig = daily.ingest_wallet
        daily.ingest_wallet = lambda prov, store, w, now: (self.calls.append(w), store.put_coverage(Coverage(w, "fills", 1, 2, 5, False), now))[0]

    def tearDown(self):
        daily.ingest_wallet = self._orig

    def test_light_for_all_full_for_due_with_failure_isolation_and_run_log(self):
        prov = FakeProvider({w: portfolio_payload(2) for w in A[:4]}, fail=[A[2]])     # A[2]: every request fails
        out = daily.run_daily(prov, self.store, NOW, every_days=7, per_day=2, report_fn=lambda ws: len(ws), log=lambda m: None)
        self.assertEqual((out["light"]["ok"], out["light"]["failed"]), (3, 1)); self.assertIn(A[2], out["light"]["failures"])
        self.assertEqual(out["full"]["wallets"], [A[1], A[2]]); self.assertEqual(out["full"]["deferred"], [A[3]])      # never-ingested first, capped at 2
        self.assertEqual(self.calls, [A[1], A[2]]); self.assertEqual(out["full"]["reports"], 2)
        self.assertGreater(out["light"]["api_weight"], 0)                                                             # metered
        kinds = {r["kind"]: r for r in self.store.runs(limit=10)}
        self.assertEqual(kinds[daily.LIGHT_KIND]["items"], 3); self.assertEqual(kinds[daily.LIGHT_KIND]["failures"], 1)
        self.assertEqual(kinds[daily.FULL_KIND]["detail"]["deferred"], [A[3]]); self.assertEqual(kinds[daily.FULL_KIND]["backlog"], 1)
        self.assertIn("peak_rss_mb", kinds[daily.FULL_KIND]["detail"])
        # next day: the deferred wallet is now first; the two refreshed yesterday are fresh
        out2 = daily.run_daily(prov, self.store, NOW + D, every_days=7, per_day=2, log=lambda m: None)
        self.assertEqual(out2["full"]["wallets"], [A[3]])

    def test_full_refresh_failure_is_counted_not_fatal_and_reports_skip_it(self):
        def boom(prov, store, w, now):
            if w == A[1]:
                raise RuntimeError("api down")
            self.calls.append(w)
        daily.ingest_wallet = boom
        prov = FakeProvider({w: portfolio_payload(1) for w in A[:4]})
        out = daily.run_daily(prov, self.store, NOW, every_days=7, per_day=3, report_fn=lambda ws: len(ws), log=lambda m: None)
        self.assertEqual((out["full"]["ok"], out["full"]["failed"]), (2, 1)); self.assertIn(A[1], out["full"]["failures"])
        self.assertEqual(out["full"]["reports"], 2)
        self.assertEqual(out["light"]["ok"], 4)                                                                        # light pass unaffected

    def test_force_full_adds_wallets_without_double_counting(self):
        prov = FakeProvider({w: portfolio_payload(1) for w in A[:4]})
        out = daily.run_daily(prov, self.store, NOW, every_days=7, per_day=1, force_full=[A[0], A[1]], log=lambda m: None)
        self.assertEqual(out["full"]["wallets"], [A[0], A[1]])                                                         # A[1] planned AND forced -> once


class Locks(unittest.TestCase):
    def test_acquire_release_and_stale_lock(self):
        d = tempfile.mkdtemp()
        with mock.patch.dict(os.environ, {"WJ_LOCK_DIR": d}):
            p = daily.lock_path("ingest"); self.assertTrue(p.startswith(d))
            self.assertIsNone(daily.lock_held(p))
            self.assertTrue(daily.acquire_lock(p)); self.assertEqual(daily.lock_held(p)["pid"], os.getpid())
            self.assertFalse(daily.acquire_lock(p))                                   # held by a live process
            daily.release_lock(p); self.assertIsNone(daily.lock_held(p))
            with open(p, "w") as f:
                f.write("999999 1\n")                                                # a dead pid: stale, ignored
            self.assertIsNone(daily.lock_held(p)); self.assertTrue(daily.acquire_lock(p)); daily.release_lock(p)
            with open(p, "w") as f:
                f.write("garbage\n")
            self.assertIsNone(daily.lock_held(p))


if __name__ == "__main__":
    unittest.main()
