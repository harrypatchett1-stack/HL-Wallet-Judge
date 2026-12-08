"""Copyability-first queue order (2026-12-08): tier bands dominate the base score, strict proxy parsing, account-type
separation, operator priority, caps preserved, rollback switch, read-only yield report."""
import itertools
import json
import os
import tempfile
import unittest
from unittest import mock

from wallet_judge.discovery import pipeline as pl
from wallet_judge.discovery.yield_report import yield_report
from wallet_judge.models import ROLE_LEADER, ROLE_VAULT, ROLE_WALLET, Candidate, Coverage
from wallet_judge.store import Store
from tests.test_pipeline import NOW, S, A, FakeProvider

COPY, LONG = {"WJ_QUEUE_ORDER": "copyability"}, {"WJ_QUEUE_ORDER": "longevity"}
BEST = dict(seed_counterparties=1, distinct_coins=3, distinct_days=2)
WORST = dict(seed_counterparties=0, distinct_coins=0, distinct_days=1)


COMPUTED = object()


def t1(eq=50_000, vol=COMPUTED, months=12, turnover=10.0, **over):
    num = lambda x: isinstance(x, (int, float)) and not isinstance(x, bool)
    if vol is COMPUTED:
        vol = (eq * months * turnover) if (num(eq) and num(months)) else 1.0
    return {"account_value_usd": eq, "lifetime_volume_usd": vol, "months_active": months,
            "evidence_level": "adequate" if (num(months) and months >= 6) else "thin", "may_include_vault_pnl": False, **over}


NEW = pl.ORDER_V2_SINCE_MS + 1          # a proxy fetched after the rollout instant -> eligible for a band
LEGACY = pl.ORDER_V2_SINCE_MS - 1


def prio(summary, tier1, profile="", roles=frozenset({ROLE_WALLET}), env=COPY, fetched=NEW):
    with mock.patch.dict(os.environ, env, clear=False):
        return pl.compute_priority(summary, tier1, profile, set(), roles, tier1_fetched_ms=fetched)


class Screen(unittest.TestCase):
    def test_tiers_and_boundaries(self):
        sc = pl.copyability_screen
        self.assertEqual(sc(t1())["tier"], "pass")
        self.assertEqual(sc(t1(months=3))["tier"], "young")
        self.assertEqual(sc(t1(eq=2_000))["tier"], "small")
        self.assertEqual(sc(t1(eq=5_000_000))["tier"], "large")
        self.assertEqual(sc(t1(turnover=51))["tier"], "high_turnover"); self.assertIn("proxy", sc(t1(turnover=51))["reason"])
        self.assertEqual(sc(t1(turnover=50))["tier"], "pass")                                           # inclusive
        self.assertEqual(sc(t1(eq=5_000))["tier"], "pass"); self.assertEqual(sc(t1(eq=2_000_000))["tier"], "pass")
        self.assertEqual(sc(t1(eq=4_999.99))["tier"], "small"); self.assertEqual(sc(t1(eq=2_000_000.01))["tier"], "large")
        self.assertEqual(sc(t1(eq=2_000, months=3))["tier"], "unknown")                                # out of band and young
        self.assertEqual(sc(t1(months=6))["tier"], "pass"); self.assertEqual(sc(t1(months=5))["tier"], "young")

    def test_missing_null_negative_or_invalid_volume_is_unknown_never_pass(self):
        for bad in (None, "", "abc", -1, -1e9, float("nan"), float("inf"), True, [], {}):
            sc = pl.copyability_screen(t1(vol=bad))
            self.assertEqual(sc["tier"], "unknown", repr(bad)); self.assertIn("volume", sc["reason"])
        d = t1(); del d["lifetime_volume_usd"]; self.assertEqual(pl.copyability_screen(d)["tier"], "unknown")
        self.assertEqual(pl.copyability_screen(t1())["tier"], "pass")                                   # the same wallet WITH volume passes
        self.assertEqual(pl.copyability_screen(t1(vol=0))["tier"], "unknown")                           # zero is not low turnover
        self.assertEqual(pl.copyability_screen(t1(vol="600000"))["tier"], "pass")                      # numeric string: 50k x 12 x 1x

    def test_missing_or_invalid_equity_and_months_are_unknown(self):
        for bad in (None, "x", -5, 0, 999.99, float("nan"), True):
            self.assertEqual(pl.copyability_screen(t1(eq=bad))["tier"], "unknown", repr(bad))
        for bad in (None, 0, -1, "n/a", float("inf"), False):
            self.assertEqual(pl.copyability_screen(t1(months=bad))["tier"], "unknown", repr(bad))
        self.assertEqual(pl.copyability_screen(None)["tier"], "unknown"); self.assertEqual(pl.copyability_screen({})["tier"], "unknown")
        self.assertEqual(pl.copyability_screen(t1(may_include_vault_pnl=True))["tier"], "unknown")

    def test_num_parser(self):
        self.assertEqual(pl._num("12.5"), 12.5); self.assertEqual(pl._num(3), 3.0); self.assertEqual(pl._num(0), 0.0); self.assertEqual(pl._num(" 7 "), 7.0)
        for bad in (True, False, None, "", " ", "1e400x", -1, -0.5, float("nan"), float("inf"), [1], {"a": 1}, b"1"):
            self.assertIsNone(pl._num(bad), repr(bad))

    def test_real_tier1_fixture_is_a_frozen_regression(self):
        fx = json.load(open(os.path.join(os.path.dirname(__file__), "fixtures", "tier1_sample.json")))
        tiers = [pl.copyability_screen(d)["tier"] for d in fx]
        self.assertEqual(len(fx), 24)
        self.assertEqual({t: tiers.count(t) for t in set(tiers)}, FIXTURE_EXPECTED)   # a threshold change must show up here


FIXTURE_EXPECTED = {'unknown': 17, 'young': 1, 'high_turnover': 6}   # frozen 2026-12-08 from 24 real Tier-1 payloads (tests/fixtures/tier1_sample.json)


class Bounds(unittest.TestCase):
    def test_bound_is_tied_to_the_formula_constants(self):
        # direct: the maximum a wallet can earn is the sum of the positive wallet terms, the minimum the market-maker term
        T = pl.BASE_TERMS
        self.assertEqual(pl.WALLET_BASE_MAX, T["seed"] + T["coins_max"] + T["days"] + T["months_max"] + T["adequate"])
        self.assertEqual(pl.WALLET_BASE_MIN, T["market_maker"])
        width = pl.WALLET_BASE_MAX - pl.WALLET_BASE_MIN
        bands = sorted(set(pl.TIER_BAND.values()))
        self.assertTrue(all(b - a > width for a, b in zip(bands, bands[1:])), (bands, width))
        self.assertEqual(pl.WALLET_PRIORITY_MAX, max(bands) + pl.WALLET_BASE_MAX)
        self.assertGreater(pl.OPERATOR_PRIORITY_V2, pl.WALLET_PRIORITY_MAX)                              # operator beats any wallet
        self.assertGreater(pl.OPERATOR_PRIORITY_V1, pl.WALLET_BASE_MAX)                                  # ...and did under the old order too

    def test_finite_grid_regression_stays_inside_the_bound(self):
        # NOT a proof: a finite grid over the base inputs under the longevity order (= base only); the bound itself is
        # asserted from the constants above. This catches a new term being added without updating BASE_TERMS.
        seen = []
        for seeds, coins, days, months, ev, prof in itertools.product((0, 1, 5), (0, 1, 3, 9), (0, 1, 2, 30), (0, 1, 6, 18, 60),
                                                                      ("thin", "adequate", "none"), ("", "market-maker-like")):
            s, _ = prio(dict(seed_counterparties=seeds, distinct_coins=coins, distinct_days=days),
                        {"months_active": months, "evidence_level": ev, "drawdown_now_usd": 1}, prof, env=LONG)
            seen.append(s)
        self.assertGreaterEqual(min(seen), pl.WALLET_BASE_MIN); self.assertLessEqual(max(seen), pl.WALLET_BASE_MAX)
        self.assertEqual(max(seen), pl.WALLET_BASE_MAX); self.assertEqual(min(seen), pl.WALLET_BASE_MIN)    # both extremes reachable

    def test_worst_case_pass_beats_best_case_young(self):
        # a pass wallet has >= 6 proxy months, so its base is at least -3 (market-maker) + 1 (months term) = -2
        worst_pass, _ = prio(WORST, t1(months=6, turnover=50, evidence_level="thin"), profile="market-maker-like")
        best_young, _ = prio(BEST, t1(months=5, turnover=0.1, evidence_level="adequate"))                             # base = 3+3+1+0.83+2 = 9.83
        self.assertEqual(worst_pass, 398.0); self.assertEqual(best_young, 309.83); self.assertGreater(worst_pass, best_young)
        # and against the theoretical maximum of the band below, not just this instance:
        self.assertGreater(pl.TIER_BAND["pass"] + pl.WALLET_BASE_MIN, pl.TIER_BAND["young"] + pl.WALLET_BASE_MAX)

    def test_every_adjacent_tier_pair_in_the_worst_case(self):
        mk = {"pass": t1(), "young": t1(months=2), "small": t1(eq=1_500), "large": t1(eq=3_000_000), "high_turnover": t1(turnover=500), "unknown": None}
        worst = {k: prio(WORST, v, profile="market-maker-like")[0] for k, v in mk.items()}
        # best case per tier: every base term maxed without changing the tier (young must stay < 6 months)
        best = {k: prio(BEST, (dict(v, months_active=(5 if k == "young" else 18), evidence_level="adequate") if v else v))[0] for k, v in mk.items()}
        for hi, lo in (("pass", "young"), ("young", "small"), ("young", "large"), ("small", "high_turnover"), ("large", "unknown")):
            self.assertGreater(worst[hi], best[lo], (hi, lo, worst[hi], best[lo]))
        self.assertEqual(worst["small"], worst["large"])
        self.assertEqual(pl.TIER_BAND["high_turnover"], pl.TIER_BAND["unknown"], 0.0)                   # neither gets a band
        self.assertEqual(worst["unknown"], pl.WALLET_BASE_MIN)                                           # no proxy, market-maker: the floor
        self.assertEqual(best["pass"], 412.0)                                                           # the documented wallet maximum
        with mock.patch.dict(os.environ, COPY):
            self.assertGreater(pl.operator_priority(), best["pass"])


class Separation(unittest.TestCase):
    def test_vault_entities_keep_their_exact_old_score(self):
        for roles in (frozenset({ROLE_VAULT}), frozenset({ROLE_VAULT, ROLE_LEADER})):
            new, why = prio(BEST, t1(months=18), roles=roles); old, _ = prio(BEST, t1(months=18), roles=roles, env=LONG)
            self.assertEqual(new, old); self.assertEqual(new, 14.0); self.assertNotIn(pl.QUEUE_ORDER_VERSION, why)

    def test_leaders(self):
        new, why = prio(BEST, t1(may_include_vault_pnl=True), roles=frozenset({ROLE_LEADER}))
        self.assertIn("copyability screen: unknown", "; ".join(why)); self.assertLess(new, 100)      # contaminated proxy: no band
        clean, _ = prio(BEST, t1(), roles=frozenset({ROLE_LEADER}))
        self.assertGreaterEqual(clean, 400)                                                          # personal track may pass

    def test_no_wallet_sorts_lower_than_today(self):
        for summ, tier1, prof in ((BEST, t1(), ""), (WORST, t1(turnover=500), "market-maker-like"), (BEST, None, ""), (WORST, t1(vol=None), "")):
            self.assertGreaterEqual(prio(summ, tier1, prof)[0], prio(summ, tier1, prof, env=LONG)[0])


class Rollback(unittest.TestCase):
    def test_env_switch(self):
        s_old, why_old = prio(BEST, t1(), env=LONG)
        self.assertLessEqual(s_old, pl.WALLET_BASE_MAX); self.assertNotIn(pl.QUEUE_ORDER_VERSION, why_old)
        with mock.patch.dict(os.environ, LONG):
            self.assertEqual(pl.operator_priority(), 99.0); self.assertEqual(pl.queue_order(), "longevity")
        with mock.patch.dict(os.environ, {"WJ_QUEUE_ORDER": "garbage"}):
            self.assertEqual(pl.queue_order(), "copyability")
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("WJ_QUEUE_ORDER", None); self.assertEqual(pl.queue_order(), "copyability")


class Pipeline(unittest.TestCase):
    def setUp(self):
        self.store = Store(os.path.join(tempfile.mkdtemp(), "t.sqlite")); self.calls = []
        self._orig = pl.tier2_one
        pl.tier2_one = lambda store, prov, c, now, *a: (self.calls.append(c.address), pl._set(store, c, now, status="evaluated"))[1]

    def tearDown(self):
        pl.tier2_one = self._orig

    def put(self, a, roles, prio_, first=1):
        self.store.put_candidate(Candidate(a, first, 1, status="queued", roles=roles, priority=prio_))

    def test_ties_fall_back_to_first_seen_and_operator_beats_all(self):
        for i, a in enumerate(A[1:4]):
            self.put(a, ROLE_WALLET, 410.0, first=10 - i)
        q = [c.address for c in self.store.candidates(status="queued", order="priority DESC, first_seen_ms ASC")]
        self.assertEqual(q, [A[3], A[2], A[1]])
        with mock.patch.dict(os.environ, COPY):
            c = pl.queue_now(self.store, A[1], now_ms=NOW)
        self.assertEqual(c.priority, 1000.0); self.assertGreater(c.priority, pl.WALLET_PRIORITY_MAX)
        self.assertEqual([c.address for c in self.store.candidates(status="queued", order="priority DESC, first_seen_ms ASC")][0], A[1])

    def test_pass_first_but_nothing_excluded_and_caps_hold(self):
        # every run starts with a Tier-0 refresh that recomputes priorities, so seed proxies rather than numbers
        for a in (A[1], A[2]):
            self.put(a, ROLE_WALLET, 0.0); self.store.put_tier1(a, {}, t1(), 42.0, NEW)              # newly scored -> pass band
        self.put(A[3], ROLE_WALLET, 0.0); self.store.put_tier1(A[3], {}, t1(months=18), 42.0, LEGACY)  # legacy: old formula (3+2 = 5)
        self.put(A[4], ROLE_WALLET, 0.0); self.store.put_tier1(A[4], {}, t1(turnover=900), 42.0, NEW)  # high_turnover: no band
        for v in A[11:18]:
            self.put(v, ROLE_VAULT, 0.0); self.store.put_tier1(v, {}, t1(months=18), 42.0, NEW)        # vaults: own budget, old formula
        with mock.patch.dict(os.environ, COPY):
            out = pl.run_pipeline(self.store, S, FakeProvider(), tier1_cap=0, tier2_cap_wallets=3, tier2_cap_vaults=5, now_ms=NOW)
        wallet_calls = [a for a in self.calls if a in A[1:5]]
        self.assertEqual(sorted(wallet_calls[:2]), sorted([A[1], A[2]]))                               # banded pass first
        self.assertEqual(wallet_calls[2], A[3])                                                        # then the best unbanded (5 > 2.83... legacy months)
        self.assertEqual(self.calls[:2], wallet_calls[:2])                                              # they lead the whole run (400+ > vault 7)
        self.assertEqual(out["tier2_by_group"], {"wallets": 3, "vaults": 5}); self.assertEqual(sorted(out["cap_hit"]), ["tier2_vaults", "tier2_wallets"])
        self.assertEqual(self.store.candidate(A[4]).status, "queued")                                 # later, not excluded
        p = {a: self.store.candidate(a).priority for a in A[1:5]}
        self.assertTrue(p[A[1]] >= 400 and p[A[2]] >= 400 and p[A[3]] < 100 and p[A[4]] < 100, p)
        self.assertNotIn(pl.QUEUE_ORDER_VERSION, self.store.candidate(A[3]).priority_reasons)           # legacy row: no band, no marker
        self.assertIn("high_turnover (band +0)", self.store.candidate(A[4]).priority_reasons)

    def test_staged_rollout_legacy_rows_are_not_banded_and_empty_batches_touch_nobody(self):
        self.put(A[1], ROLE_WALLET, 10.0); self.store.put_tier1(A[1], {}, t1(), 42.0, LEGACY)         # would pass, but legacy
        self.put(A[2], ROLE_WALLET, 0.0); self.store.put_tier1(A[2], {}, t1(), 42.0, NEW)
        with mock.patch.dict(os.environ, COPY):
            pl.run_pipeline(self.store, S, FakeProvider(), tier1_cap=0, tier2_cap_wallets=1, tier2_cap_vaults=0, now_ms=NOW)
        self.assertEqual(self.calls, [A[2]])
        self.assertLess(self.store.candidate(A[1]).priority, 100); self.assertGreaterEqual(self.store.candidate(A[2]).priority, 400)
        before = [tuple(r) for r in self.store.db.execute("SELECT address, priority, priority_reasons FROM candidates ORDER BY address")]
        self.assertEqual(pl.refresh_tier0(self.store, S, set(), NOW, addresses=[]), 0)                 # empty batch: no-op
        after = [tuple(r) for r in self.store.db.execute("SELECT address, priority, priority_reasons FROM candidates ORDER BY address")]
        self.assertEqual(before, after)

    def test_newly_scored_wallets_get_bands_through_the_normal_tier1_path(self):
        from tests.test_pipeline import seen, portfolio_payload
        # the Tier-1 proxy is stamped with the run clock; a run after the rollout instant bands it, a run before does not
        seen(self.store, A[5], minute=NEW); pl.refresh_tier0(self.store, S, set(), NEW, addresses=[A[5]])
        with mock.patch.dict(os.environ, COPY):
            pl.run_pipeline(self.store, S, FakeProvider({A[5]: portfolio_payload(12, start_ms=NEW - 60 * 7 * 86_400_000)}),
                            tier2_cap_wallets=0, tier2_cap_vaults=0, now_ms=NEW)
        c = self.store.candidate(A[5])
        self.assertIn(pl.QUEUE_ORDER_VERSION, c.priority_reasons); self.assertIn("copyability screen:", c.priority_reasons)
        seen(self.store, A[6], minute=LEGACY); pl.refresh_tier0(self.store, S, set(), LEGACY, addresses=[A[6]])
        with mock.patch.dict(os.environ, COPY):
            pl.run_pipeline(self.store, S, FakeProvider({A[6]: portfolio_payload(12, start_ms=LEGACY - 60 * 7 * 86_400_000)}),
                            tier2_cap_wallets=0, tier2_cap_vaults=0, now_ms=LEGACY)
        self.assertNotIn(pl.QUEUE_ORDER_VERSION, self.store.candidate(A[6]).priority_reasons)


class YieldReport(unittest.TestCase):
    def test_report_is_read_only_and_groups_by_tier(self):
        store = Store(os.path.join(tempfile.mkdtemp(), "t.sqlite"))
        store.put_candidate(Candidate(A[1], 1, 1, status="evaluated", roles=ROLE_WALLET, priority=405))
        store.put_tier1(A[1], {}, t1(), 42.0, NOW); store.put_tier2(A[1], {"scope": "personal", "months_active": 9, "completeness": "complete"}, NOW)
        store.put_coverage(Coverage(A[1], "fills", NOW - 100 * 86_400_000, NOW, 1000, False), NOW)
        store.put_copy_fit(A[1], 3000.0, 90, {"copyable_pct": 0.7, "typical_copy_usd": 55.0, "entries": 40}, NOW)
        store.put_candidate(Candidate(A[2], 1, 1, status="evaluated", roles=ROLE_WALLET, priority=5))
        store.put_tier1(A[2], {}, t1(turnover=900), 42.0, NOW); store.put_tier2(A[2], {"scope": "personal", "months_active": 0, "completeness": "truncated"}, NOW)
        store.put_coverage(Coverage(A[2], "fills", NOW - 2 * 86_400_000, NOW, 13000, True), NOW)
        store.put_copy_fit(A[2], 3000.0, 90, {"copyable_pct": 0.02, "typical_copy_usd": 0.6, "entries": 5000}, NOW)
        store.put_candidate(Candidate(A[3], 1, 1, status="queued", roles=ROLE_WALLET, priority=7)); store.put_tier1(A[3], {}, t1(), 42.0, NOW)
        store.put_candidate(Candidate(A[11], 1, 1, status="evaluated", roles=ROLE_VAULT, priority=14)); store.put_tier2(A[11], {"scope": "vault"}, NOW)
        before = store.db.execute("SELECT COUNT(*) FROM candidate_events").fetchone()[0], [tuple(r) for r in store.db.execute("SELECT address, priority FROM candidates")]
        r = yield_report(store, top_n=5)
        self.assertEqual((r["individual_wallets"], r["checked"], r["queued"]), (3, 2, 1))                 # the vault is not in this report
        self.assertEqual(r["per_tier"]["pass"]["checked"], 1); self.assertEqual(r["per_tier"]["pass"]["median_span_days"], 100.0)
        self.assertEqual(r["per_tier"]["high_turnover"]["median_typical_clip_usd"], 0.6); self.assertEqual(r["per_tier"]["high_turnover"]["completeness"]["truncated"], 1)
        self.assertEqual(r["next_up"]["copyability_order"]["pass"], 1); self.assertEqual(r["next_up"]["longevity_order"]["pass"], 1)
        self.assertEqual(r["queued_legacy"], 1)
        after = store.db.execute("SELECT COUNT(*) FROM candidate_events").fetchone()[0], [tuple(r) for r in store.db.execute("SELECT address, priority FROM candidates")]
        self.assertEqual(before, after)                                                                 # nothing written


if __name__ == "__main__":
    unittest.main()


class Reprioritise(unittest.TestCase):
    """One-time opt-in of legacy queued wallets: dry run writes nothing; apply writes only priority/priority_reasons,
    keeps the old pair, is durable across the Tier-0 refresh, and reverts exactly."""
    def setUp(self):
        self.store = Store(os.path.join(tempfile.mkdtemp(), "t.sqlite"))
        st = self.store
        st.put_candidate(Candidate(A[1], 1, 1, status="queued", roles=ROLE_WALLET, priority=9.0, priority_reasons="old a", decision="watching", decision_note="n"))
        st.put_tier1(A[1], {}, t1(), 42.0, LEGACY)                                                   # legacy pass
        st.put_candidate(Candidate(A[2], 1, 1, status="queued", roles=ROLE_WALLET, priority=4.0, priority_reasons="old b"))
        st.put_tier1(A[2], {}, t1(turnover=900), 42.0, LEGACY)                                       # legacy high_turnover
        st.put_candidate(Candidate(A[3], 1, 1, status="evaluated", roles=ROLE_WALLET, priority=7.0, priority_reasons="old c"))
        st.put_tier1(A[3], {}, t1(), 42.0, LEGACY)                                                   # not queued: not eligible
        st.put_candidate(Candidate(A[11], 1, 1, status="queued", roles=ROLE_VAULT, priority=14.0, priority_reasons="old v"))
        st.put_tier1(A[11], {}, t1(), 42.0, LEGACY)                                                  # vault: never eligible
        st.put_candidate(Candidate(A[4], 1, 1, status="queued", roles=ROLE_WALLET, priority=0.0, priority_reasons="old d"))   # no tier1: unknown

    def snapshot(self):
        cols = [r[1] for r in self.store.db.execute("PRAGMA table_info(candidates)")]
        rows = {r[0]: dict(zip(cols, r)) for r in self.store.db.execute("SELECT * FROM candidates")}
        return rows, self.store.db.execute("SELECT COUNT(*) FROM candidate_events").fetchone()[0], \
            [tuple(r) for r in self.store.db.execute("SELECT * FROM tier1_evidence ORDER BY address")]

    def test_dry_run_reports_without_writing(self):
        before = self.snapshot()
        with mock.patch.dict(os.environ, COPY):
            out = pl.reprioritise_legacy(self.store, S, NOW, apply=False)
        self.assertEqual((out["eligible"], out["apply"], out["fields_written"]), (3, False, []))
        self.assertEqual(out["by_tier"], {"pass": 1, "high_turnover": 1, "unknown": 1}); self.assertEqual(out["moved_up"], 1)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.store.db.execute("SELECT COUNT(*) FROM priority_audit").fetchone()[0], 0)

    def test_apply_changes_only_the_two_fields_and_is_durable_and_revertible(self):
        rows0, ev0, t1_0 = self.snapshot()
        with mock.patch.dict(os.environ, COPY):
            out = pl.reprioritise_legacy(self.store, S, NOW, apply=True)
        self.assertEqual(out["fields_written"], ["candidates.priority", "candidates.priority_reasons"])
        rows1, ev1, t1_1 = self.snapshot()
        self.assertEqual(ev0, ev1); self.assertEqual(t1_0, t1_1)
        for a in rows0:
            for col in rows0[a]:
                if col in ("priority", "priority_reasons"):
                    continue
                self.assertEqual(rows0[a][col], rows1[a][col], (a, col))                           # status, decision, roles, ... untouched
        self.assertGreaterEqual(rows1[A[1]]["priority"], 400); self.assertIn(pl.QUEUE_ORDER_VERSION, rows1[A[1]]["priority_reasons"])
        self.assertLess(rows1[A[2]]["priority"], 100); self.assertIn("high_turnover", rows1[A[2]]["priority_reasons"])
        self.assertEqual((rows1[A[3]]["priority"], rows1[A[11]]["priority"]), (7.0, 14.0))          # evaluated and vault rows untouched
        self.assertEqual(rows1[A[3]]["priority_reasons"], "old c"); self.assertEqual(rows1[A[11]]["priority_reasons"], "old v")
        audit = self.store.priority_audit(out["run_id"])
        self.assertEqual([(a, o, r) for a, o, r, _, _ in audit], [(A[1], 9.0, "old a"), (A[2], 4.0, "old b"), (A[4], 0.0, "old d")])
        self.assertEqual(self.store.runs("reprioritise")[0]["items"], 3)
        # durable: the Tier-0 refresh at the start of every run keeps the band for opted-in legacy rows
        with mock.patch.dict(os.environ, COPY):
            pl.refresh_tier0(self.store, S, set(), NOW)
        self.assertGreaterEqual(self.store.candidate(A[1]).priority, 400); self.assertEqual(self.store.candidate(A[11]).priority, 2.0 + 2 + 2)   # vault: entity 2 + months(12/6) 2 + adequate 2, no band
        # second dry run: nothing eligible any more
        with mock.patch.dict(os.environ, COPY):
            self.assertEqual(pl.reprioritise_legacy(self.store, S, NOW)["eligible"], 0)
        # revert restores the exact old pair and removes the opt-in; a refresh then leaves them unbanded again
        r = pl.revert_reprioritise(self.store, out["run_id"], NOW)
        self.assertEqual(r["reverted"], 3)
        rows2, _, _ = self.snapshot()
        self.assertEqual((rows2[A[1]]["priority"], rows2[A[1]]["priority_reasons"]), (9.0, "old a"))
        self.assertEqual(self.store.optin_addresses(), set())
        with mock.patch.dict(os.environ, COPY):
            pl.refresh_tier0(self.store, S, set(), NOW)
        self.assertLess(self.store.candidate(A[1]).priority, 100)
