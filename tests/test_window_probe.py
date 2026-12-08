"""Window probe: one page from t=0 before a Tier-2 slot is spent; demotes short-window wallets in the queue order
only. Replay evidence (2026-12-09, 14 discovery-checked wallets): 9/9 short-window flagged, 5/5 long kept."""
import os
import tempfile
import unittest
from unittest import mock

from wallet_judge.discovery import pipeline as pl
from wallet_judge.models import ROLE_WALLET, Candidate
from wallet_judge.store import Store
from tests.test_pipeline import NOW, S, A, FakeProvider
from tests.test_queue_order import t1, NEW, COPY

D = 86_400_000


def page(first_age_days, n=2000, spot=0):
    t0 = NOW - int(first_age_days * D)
    rows = [{"time": t0 + i * 60_000, "coin": "BTC", "side": "B", "px": "1", "sz": "1", "oid": i, "tid": i} for i in range(n)]
    rows += [{"time": t0 + 1, "coin": "@7", "side": "B", "px": "1", "sz": "1", "oid": 9_000 + i, "tid": 9_000 + i} for i in range(spot)]
    return rows


class PageProvider(FakeProvider):
    def __init__(self, pages, fail=()):
        super().__init__(); self.pages, self.failp, self.page_calls = pages, set(fail), []

    def _t(self, body):
        if body.get("type") == "userFillsByTime":
            self.page_calls.append(body["user"])
            if body["user"] in self.failp:
                raise ConnectionError("429")
            return self.pages.get(body["user"], [])
        return super()._t(body)


class Probe(unittest.TestCase):
    def test_window_probe_parses_perp_only_and_meters_weight(self):
        prov = PageProvider({A[1]: page(3.0, n=50, spot=5), A[2]: []})
        pr = pl.window_probe(prov, prov.limiter, A[1], NOW)
        self.assertEqual((pr["page_rows"], pr["perp_rows"]), (55, 50)); self.assertEqual(pr["first_available_ms"], NOW - 3 * D)
        self.assertEqual(pr["page_span_ms"], 49 * 60_000); self.assertGreater(pr["api_weight"], 0)
        empty = pl.window_probe(prov, prov.limiter, A[2], NOW)
        self.assertIsNone(empty["first_available_ms"]); self.assertEqual(empty["perp_rows"], 0)
        self.assertIsNone(pl.probe_says_short(empty, NOW)); self.assertIsNone(pl.probe_says_short(None, NOW))
        self.assertTrue(pl.probe_says_short(pr, NOW)); self.assertFalse(pl.probe_says_short({"first_available_ms": NOW - 400 * D}, NOW))
        self.assertTrue(pl.probe_says_short({"first_available_ms": NOW - 59.9 * D}, NOW)); self.assertFalse(pl.probe_says_short({"first_available_ms": NOW - 60 * D}, NOW))

    def test_screen_demotes_only_banded_tiers_and_only_on_a_short_probe(self):
        short, long = {"first_available_ms": NOW - 5 * D, "perp_rows": 2000}, {"first_available_ms": NOW - 400 * D, "perp_rows": 2000}
        sc = pl.copyability_screen(t1(), short, NOW)
        self.assertEqual((sc["tier"], sc["screen_tier"]), ("short_window", "pass")); self.assertIn("5.0 days old", sc["reason"])
        self.assertEqual(pl.TIER_BAND["short_window"], 0.0)
        self.assertEqual(pl.copyability_screen(t1(), long, NOW)["tier"], "pass"); self.assertEqual(pl.copyability_screen(t1(), long, NOW)["probe_days"], 400.0)
        self.assertEqual(pl.copyability_screen(t1(), None, NOW)["tier"], "pass")                       # unprobed: unchanged
        self.assertEqual(pl.copyability_screen(t1(months=3), short, NOW)["tier"], "short_window")      # young demoted too
        self.assertEqual(pl.copyability_screen(t1(turnover=900), short, NOW)["tier"], "high_turnover")  # already band 0: unchanged
        self.assertEqual(pl.copyability_screen(None, short, NOW)["tier"], "unknown")
        with mock.patch.dict(os.environ, COPY):
            demoted, why = pl.compute_priority({}, t1(), "", set(), frozenset({ROLE_WALLET}), tier1_fetched_ms=NEW, probe=short, now_ms=NOW)
            kept, _ = pl.compute_priority({}, t1(), "", set(), frozenset({ROLE_WALLET}), tier1_fetched_ms=NEW, probe=long, now_ms=NOW)
        self.assertLess(demoted, 100); self.assertGreaterEqual(kept, 400); self.assertIn("short_window", "; ".join(why))

    def test_replay_rule_on_the_first_run_figures(self):
        # first-available ages measured on the 14 discovery-checked wallets (days): long 950.6, 424.3, 1001.9, 1076.3, 515.9;
        # short 1.1, 3.3, 40.6, 5.5, 6.7, 4.8, 12.0, 4.3, 1.2 - the rule separates them with no error
        long_ages, short_ages = [950.6, 424.3, 1001.9, 1076.3, 515.9], [1.1, 3.3, 40.6, 5.5, 6.7, 4.8, 12.0, 4.3, 1.2]
        self.assertTrue(all(pl.probe_says_short({"first_available_ms": NOW - a * D}, NOW) for a in short_ages))
        self.assertFalse(any(pl.probe_says_short({"first_available_ms": NOW - a * D}, NOW) for a in long_ages))


class ProbePass(unittest.TestCase):
    def setUp(self):
        self.store = Store(os.path.join(tempfile.mkdtemp(), "t.sqlite"))
        self._orig = pl.tier2_one; self.calls = []
        pl.tier2_one = lambda store, prov, c, now, *a: (self.calls.append(c.address), pl._set(store, c, now, status="evaluated"))[1]

    def tearDown(self):
        pl.tier2_one = self._orig

    def put(self, a, prio, tier1=None, roles=ROLE_WALLET):
        self.store.put_candidate(Candidate(a, 1, 1, status="queued", roles=roles, priority=prio))
        self.store.put_tier1(a, {}, tier1 or t1(), 42.0, NEW)

    def test_probe_pass_demotes_short_window_before_selection_and_never_excludes(self):
        self.put(A[1], 408.0); self.put(A[2], 407.0); self.put(A[3], 12.0, t1(turnover=900))   # A1 pass (short), A2 pass (long), A3 unbanded
        prov = PageProvider({A[1]: page(2.0), A[2]: page(600.0), A[3]: page(1.0)})
        with mock.patch.dict(os.environ, COPY):
            out = pl.run_pipeline(self.store, S, prov, tier1_cap=0, tier2_cap_wallets=1, tier2_cap_vaults=0, now_ms=NOW)
        self.assertEqual(sorted(prov.page_calls), sorted([A[1], A[2]]))                # only banded wallets are probed
        self.assertEqual(out["probed"], 2)
        self.assertEqual(self.calls, [A[2]])                                           # the long-history wallet took the slot
        c1 = self.store.candidate(A[1]); self.assertEqual(c1.status, "queued"); self.assertLess(c1.priority, 100)
        self.assertIn("short_window", c1.priority_reasons); self.assertIn("demoted from pass", c1.priority_reasons)
        pr = {r["kind"]: r for r in self.store.runs(limit=20)}["probe"]
        self.assertEqual((pr["items"], pr["failures"]), (2, 0)); self.assertGreater(pr["api_weight"], 0); self.assertEqual(pr["detail"]["demoted"], 1)
        self.assertIsNotNone(self.store.probe(A[1])); self.assertIsNone(self.store.probe(A[3]))
        # next run: nothing to probe, no probe row, and the demotion persists through the Tier-0 refresh
        prov2 = PageProvider({A[1]: page(2.0)})
        with mock.patch.dict(os.environ, COPY):
            out2 = pl.run_pipeline(self.store, S, prov2, tier1_cap=0, tier2_cap_wallets=0, tier2_cap_vaults=0, now_ms=NOW + 3_600_000)
        self.assertEqual((prov2.page_calls, out2["probed"]), ([], 0))
        self.assertLess(self.store.candidate(A[1]).priority, 100)

    def test_probe_failure_is_not_stored_and_run_continues(self):
        self.put(A[1], 408.0); self.put(A[2], 407.0)
        prov = PageProvider({A[2]: page(600.0)}, fail=[A[1]])
        with mock.patch.dict(os.environ, COPY):
            out = pl.run_pipeline(self.store, S, prov, tier1_cap=0, tier2_cap_wallets=1, tier2_cap_vaults=0, now_ms=NOW)
        self.assertEqual(out["probed"], 1); self.assertIsNone(self.store.probe(A[1]))      # retried next run
        self.assertEqual({r["kind"]: r for r in self.store.runs(limit=20)}["probe"]["failures"], 1)
        self.assertEqual(self.calls, [A[1]])                                                # unprobed keeps its band and order

    def test_per_run_probe_budget(self):
        for i, a in enumerate(A[1:8]):
            self.put(a, 408.0 - i * 0.1)
        prov = PageProvider({a: page(600.0) for a in A[1:8]})
        with mock.patch.object(pl, "PROBE_PER_RUN", 3), mock.patch.dict(os.environ, COPY):
            out = pl.run_pipeline(self.store, S, prov, tier1_cap=0, tier2_cap_wallets=0, tier2_cap_vaults=0, now_ms=NOW)
        self.assertEqual(out["probed"], 3); self.assertEqual(prov.page_calls, A[1:4])      # highest priority first


if __name__ == "__main__":
    unittest.main()
