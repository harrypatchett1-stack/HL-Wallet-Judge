"""Durable page-by-page fill collection with coverage intervals: interruption, resume, duplicate pages, same-ms
truncation, gaps, completeness arithmetic, legacy back-fill, and the existing truncated signal left intact."""
import os
import tempfile
import unittest

from wallet_judge import fillcov
from wallet_judge.ingest import ingest_wallet
from wallet_judge.providers.hyperliquid import HyperliquidProvider, WeightLimiter
from wallet_judge.store import Store

W = "0x" + "c" * 40
T0 = 1_796_000_000_000
PM = 5          # page size for tests


def row(t, i, coin="BTC", start=0.0):
    return {"time": t, "coin": coin, "side": "B", "px": "100", "sz": "1", "dir": "Open Long", "startPosition": str(start),
            "closedPnl": "0", "fee": "0", "oid": i, "tid": i, "hash": f"h{i}"}


class ScriptedProvider(HyperliquidProvider):
    """Serves pages from a fixed list of raw rows exactly like the exchange: ascending from startTime, <= page rows,
    bounded by endTime. `fail_on` = page numbers (1-based) that raise; `dup_page` makes page N repeat page N-1."""
    def __init__(self, rows, fail_on=(), dup_page=None, fail_starts=()):
        super().__init__(limiter=WeightLimiter(sleep=lambda s: None), transport=self._t, max_retries=0)
        self.rows, self.fail_on, self.dup_page, self.n, self.requests = sorted(rows, key=lambda r: (r["time"], r["tid"])), set(fail_on), dup_page, 0, []
        self.fail_starts = set(fail_starts)          # fail every request starting at these cursors (deterministic regardless of retries)

    def _t(self, body):
        self.n += 1; self.requests.append((body["startTime"], body["endTime"]))
        if self.n in self.fail_on or body["startTime"] in self.fail_starts:
            raise ConnectionError("429 rate limited")
        pm = getattr(self, "page_size", PM)
        page = [r for r in self.rows if body["startTime"] <= r["time"] <= body["endTime"]][:pm]
        if self.dup_page == self.n and self.requests[-2:]:
            s, e = self.requests[-2]
            page = [r for r in self.rows if s <= r["time"] <= e][:pm]
        return page


def collect(prov, store, now, **kw):
    return fillcov.collect_fills(prov, store, W, now, page_max=PM, **kw)


class Arithmetic(unittest.TestCase):
    def test_merge_gaps_next_window_complete(self):
        self.assertEqual(fillcov.merge([[5, 9], [0, 5], [20, 30], [8, 10]]), [[0, 10], [20, 30]])
        self.assertEqual(fillcov.gaps([[0, 10], [20, 30]], 50), [[10, 20], [30, 50]])
        self.assertEqual(fillcov.gaps([[10, 30]], 30), [[0, 10]])                           # head gap: never read from oldest
        self.assertEqual(fillcov.gaps([], 50), [[0, 50]])
        self.assertEqual(fillcov.next_window([[0, 10], [20, 30]], 50), (10, 20))             # first hole first
        self.assertIsNone(fillcov.next_window([[0, 50]], 50))
        self.assertTrue(fillcov.is_complete([[0, 50]], 50)); self.assertFalse(fillcov.is_complete([[1, 50]], 50))
        self.assertFalse(fillcov.is_complete([[0, 10], [20, 50]], 50)); self.assertTrue(fillcov.is_complete([[0, 48]], 50, tolerance_ms=5))


class Collection(unittest.TestCase):
    def setUp(self):
        self.store = Store(os.path.join(tempfile.mkdtemp(), "t.sqlite"))
        self.rows = [row(T0 + i * 1000, i) for i in range(12)]          # 12 fills, 1 s apart -> 3 pages of 5,5,2
        self.now = T0 + 20_000

    def fills_count(self):
        return self.store.db.execute("SELECT COUNT(*) FROM fills WHERE wallet=?", (W,)).fetchone()[0]

    def test_clean_pass_covers_zero_to_now_in_one_interval(self):
        prov = ScriptedProvider(self.rows)
        r = collect(prov, self.store, self.now)
        self.assertEqual((r["status"], r["pages"], r["new_fills"]), ("complete", 3, 12))
        self.assertEqual(r["intervals"], [[0, self.now]]); self.assertTrue(r["complete"]); self.assertEqual(r["gaps"], [])
        self.assertEqual(r["first_available_ms"], T0)
        self.assertEqual(prov.requests[0], (0, self.now)); self.assertEqual(prov.requests[1][0], T0 + 4000)   # cursor = newest AGAIN

    def test_interruption_keeps_pages_and_coverage_then_resumes_without_duplicates(self):
        # page 1 = fills 0-4 (cursor -> T0+4000), page 2 = fills 4-8 (4 new; cursor -> T0+8000), page 3 fails
        prov = ScriptedProvider(self.rows, fail_starts=[T0 + 8000])
        r = collect(prov, self.store, self.now)
        self.assertEqual(r["status"], "interrupted"); self.assertIn("429", r["error"])
        self.assertEqual(self.fills_count(), 9); self.assertEqual(r["intervals"], [[0, T0 + 8000]])
        self.assertFalse(r["complete"]); self.assertEqual(r["gaps"], [[T0 + 8000, self.now]])
        prov2 = ScriptedProvider(self.rows)                                                    # next pass
        r2 = collect(prov2, self.store, self.now)
        self.assertEqual(prov2.requests[0], (T0 + 8000, self.now))                               # resumed at the hole, not from 0
        self.assertEqual((r2["status"], self.fills_count(), r2["intervals"]), ("complete", 12, [[0, self.now]]))
        self.assertEqual(r2["new_fills"], 3)                                                     # the overlapping fill at T0+8000 was not duplicated

    def test_duplicate_or_out_of_window_page_stops_without_false_coverage_or_false_truncation(self):
        prov = ScriptedProvider(self.rows, dup_page=2)                                            # page 2 repeats page 1 (rows < cursor)
        r = collect(prov, self.store, self.now, max_pages=10)
        self.assertEqual(r["status"], "interrupted"); self.assertIn("outside the requested window", r["error"])
        self.assertEqual(r["intervals"], [[0, T0 + 4000]]); self.assertEqual(self.fills_count(), 5)      # nothing false recorded
        self.assertEqual(self.store.fill_coverage_events(W), []); self.assertFalse(r["complete"])
        r2 = collect(ScriptedProvider(self.rows), self.store, self.now)                            # a correct rerun finishes
        self.assertEqual((r2["status"], self.fills_count()), ("complete", 12)); self.assertTrue(r2["complete"])

    def test_same_millisecond_full_page_records_truncation_advances_and_blocks_completeness(self):
        rows = [row(T0, i) for i in range(5)] + [row(T0 + 5000, 9)]                             # 5 fills in ONE ms = a full page
        prov = ScriptedProvider(rows)
        r = collect(prov, self.store, self.now)
        self.assertEqual(len(r["truncation_events"]), 1); self.assertEqual(r["truncation_events"][0]["time_ms"], T0)
        self.assertEqual(self.store.fill_coverage_events(W)[0]["kind"], "same_ms_truncation")
        self.assertEqual(self.fills_count(), 6); self.assertEqual(r["intervals"], [[0, self.now]])  # collection continued past it
        self.assertFalse(r["complete"]); self.assertEqual(r["truncations_total"], 1)                # ...but completeness is denied
        r2 = collect(ScriptedProvider(rows), self.store, self.now + 60_000)                        # the event is durable across passes
        self.assertFalse(r2["complete"]); self.assertEqual(r2["truncations_total"], 1)

    def test_boundary_millisecond_overflowing_onto_the_next_page_is_recovered_not_lost(self):
        # 3 fills at T0..T0+2000, then SEVEN fills share T0+3000: page 1 = 3 old + 2 of the 7 (full, newest = T0+3000),
        # page 2 starts AT T0+3000 and is 5 of the 7 -> all one ms, full -> truncation; the 2 overflow fills beyond
        # page 2 are unobtainable and the wallet can never read complete
        rows = [row(T0 + i * 1000, i) for i in range(3)] + [row(T0 + 3000, 10 + j) for j in range(7)]
        prov = ScriptedProvider(rows)
        r = collect(prov, self.store, self.now)
        self.assertEqual(prov.requests[1][0], T0 + 3000)                                          # next cursor = newest AGAIN
        self.assertGreaterEqual(self.fills_count(), 8); self.assertFalse(r["complete"]); self.assertEqual(r["truncations_total"], 1)

    def test_interrupted_right_after_a_full_page_resumes_at_the_boundary_millisecond(self):
        # a full page ending at T0+4000 is persisted; the pass dies; resume must start AT T0+4000 (inclusive), so any
        # sibling fills in that millisecond that were beyond the page are fetched, not skipped
        rows = self.rows + [row(T0 + 4000, 100), row(T0 + 4000, 101)]
        prov = ScriptedProvider(rows, fail_starts=[T0 + 4000])
        r = collect(prov, self.store, self.now)
        self.assertEqual((r["status"], r["intervals"]), ("interrupted", [[0, T0 + 4000]]))
        prov2 = ScriptedProvider(rows); r2 = collect(prov2, self.store, self.now)
        self.assertEqual(prov2.requests[0][0], T0 + 4000)
        self.assertEqual(self.store.db.execute("SELECT COUNT(*) FROM fills WHERE wallet=? AND time_ms=?", (W, T0 + 4000)).fetchone()[0], 3)
        self.assertTrue(r2["complete"])

    def test_gap_between_intervals_is_filled_first(self):
        self.store.add_fill_interval(W, 0, T0 + 2000); self.store.add_fill_interval(W, T0 + 8000, self.now)
        prov = ScriptedProvider(self.rows)
        r = collect(prov, self.store, self.now)
        self.assertEqual(prov.requests[0], (T0 + 2000, T0 + 8000))                                 # the hole
        self.assertEqual(r["intervals"], [[0, self.now]]); self.assertTrue(r["complete"])

    def test_max_pages_pauses_and_a_later_pass_continues(self):
        prov = ScriptedProvider(self.rows)
        r = collect(prov, self.store, self.now, max_pages=1)
        self.assertEqual((r["status"], r["pages"], self.fills_count()), ("paused", 1, 5)); self.assertFalse(r["complete"])
        r2 = collect(ScriptedProvider(self.rows), self.store, self.now)
        self.assertEqual((r2["status"], self.fills_count()), ("complete", 12))

    def test_tail_gap_grows_with_time_and_is_closed_incrementally(self):
        collect(ScriptedProvider(self.rows), self.store, self.now)
        later = self.now + 60_000
        new_rows = self.rows + [row(later - 1000, 50)]
        prov = ScriptedProvider(new_rows)
        r = collect(prov, self.store, later)
        self.assertEqual(prov.requests, [(self.now, later)]); self.assertEqual(r["new_fills"], 1); self.assertTrue(r["complete"])

    def test_legacy_wallet_with_fills_but_no_intervals_is_backfilled_from_oldest(self):
        from wallet_judge.models import Fill
        self.store.put_fills([Fill(W, T0 + 11_000, "BTC", "B", 100.0, 1.0, "Open Long", 0.0, 0.0, 0.0, 0.0, 11, 11, False)])
        prov = ScriptedProvider(self.rows)
        r = collect(prov, self.store, self.now)
        self.assertEqual(prov.requests[0][0], 0); self.assertEqual(self.fills_count(), 12); self.assertTrue(r["complete"])


class IngestIntegration(unittest.TestCase):
    def test_ingest_wallet_records_coverage_and_keeps_the_truncated_signal(self):
        store = Store(os.path.join(tempfile.mkdtemp(), "t.sqlite"))
        # ingest_wallet pages at the real size (2000): 2003 fills -> page 1 full (cursor -> T0+1,999,000), page 2 fails
        rows = [row(T0 + i * 1000, i, start=(2.0 if i == 0 else 0.0)) for i in range(2003)]       # first fill starts mid-position

        class P(ScriptedProvider):
            def funding(self, w, start_ms=0, end_ms=None):
                from wallet_judge.models import Coverage
                return [], Coverage(w, "funding", None, None, 0, False)
            def ledger(self, w, start_ms=0, end_ms=None):
                from wallet_judge.models import Coverage
                return [], Coverage(w, "ledger", None, None, 0, False)
            def equity_history(self, w):
                from wallet_judge.models import Coverage
                return [], Coverage(w, "equity", None, None, 0, False)
            def current_equity(self, w):
                raise ConnectionError("no")
            def open_positions(self, w):
                raise NotImplementedError
            def mids(self):
                return {}
            def candles(self, *a, **k):
                return []
        p = P(rows, fail_starts=[T0 + 1_999_000]); p.page_size = 2000                            # page 2 fails, regardless of retries
        ingest_wallet(p, store, W, T0 + 10_000_000)
        cov = store.coverage(W, "fills")
        self.assertTrue(cov.truncated); self.assertEqual(cov.completeness, "truncated")              # existing signal intact
        self.assertFalse(cov.coverage_complete); self.assertEqual(cov.covered, [[0, T0 + 1_999_000]]); self.assertEqual(len(cov.gaps), 1)
        self.assertEqual(cov.count, 2000)
        self.assertEqual(cov.last_pass["status"], "interrupted"); self.assertTrue(any("interrupted" in n for n in cov.notes))
        # a store row written before the fields existed still loads
        store.db.execute("UPDATE coverage SET data=? WHERE wallet=? AND kind='fills'", ('{"wallet": "%s", "kind": "fills", "earliest_ms": 1, "latest_ms": 2, "count": 1, "truncated": false, "notes": [], "completeness": "complete"}' % W, W)); store.db.commit()
        old = store.coverage(W, "fills"); self.assertIsNone(old.coverage_complete); self.assertEqual(old.covered, [])


if __name__ == "__main__":
    unittest.main()
