"""Strict per-group Tier-2 reservation (Harry, 2026-12-08): 15 individual-wallet / 5 vault slots a day, no roll-over."""
import os
import tempfile
import unittest
from dataclasses import replace

from wallet_judge.discovery import pipeline as pl
from wallet_judge.models import ROLE_VAULT, ROLE_WALLET, Candidate
from wallet_judge.store import Store
from tests.test_pipeline import NOW, S, A, FakeProvider

W = A[1:6]       # individual wallets
V = A[11:16]     # vault entities
DAY = 86_400_000


class Reservation(unittest.TestCase):
    def setUp(self):
        self.store = Store(os.path.join(tempfile.mkdtemp(), "t.sqlite"))
        self.calls = []
        self._orig = pl.tier2_one
        # stand-in for the full check: records the order, marks evaluated; `nofills` addresses hit the guard instead
        self.nofills = set()
        pl.tier2_one = lambda store, prov, c, now, *a: (self.calls.append(c.address),
                                                        pl._set(store, c, now, status="no_perp_fills" if c.address in self.nofills else "evaluated"))[1]

    def tearDown(self):
        pl.tier2_one = self._orig

    def queue(self, addrs, roles, priority):
        for a in addrs:
            self.store.put_candidate(Candidate(a, 1, 1, status="queued", roles=roles, priority=priority))

    def _run(self, **kw):
        return pl.run_pipeline(self.store, S, FakeProvider(), tier1_cap=0, now_ms=kw.pop("now_ms", NOW), **kw)

    def status(self, addrs):
        return [self.store.candidate(a).status for a in addrs]

    def test_low_priority_wallets_still_get_their_reserved_slots(self):
        self.queue(V[:3], ROLE_VAULT, 9); self.queue(W[:3], ROLE_WALLET, 1)
        out = self._run(tier2_cap_wallets=2, tier2_cap_vaults=1)
        self.assertEqual(out["tier2_by_group"], {"wallets": 2, "vaults": 1}); self.assertEqual(out["tier2"], 3)
        self.assertEqual(sorted(out["cap_hit"]), ["tier2_vaults", "tier2_wallets"])
        self.assertEqual(self.status(W[:3]).count("evaluated"), 2); self.assertEqual(self.status(V[:3]).count("evaluated"), 1)
        self.assertEqual(out["backlog_by_group"], {"wallets": 1, "vaults": 2}); self.assertEqual(out["backlog"]["queued"], 3)
        self.assertEqual(self.calls[0], V[0])                                   # priority order across the run is unchanged

    def test_unused_wallet_slots_never_roll_over_to_vaults_and_vice_versa(self):
        self.queue(V[:3], ROLE_VAULT, 9)                                        # wallet queue empty
        out = self._run(tier2_cap_wallets=15, tier2_cap_vaults=1)
        self.assertEqual(out["tier2_by_group"], {"wallets": 0, "vaults": 1}); self.assertEqual(out["cap_hit"], ["tier2_vaults"])
        self.assertEqual(self.status(V[:3]).count("queued"), 2)
        self.store = Store(os.path.join(tempfile.mkdtemp(), "t2.sqlite"))
        self.queue(W[:4], ROLE_WALLET, 1)                                       # vault queue empty
        out = self._run(tier2_cap_wallets=2, tier2_cap_vaults=5)
        self.assertEqual(out["tier2_by_group"], {"wallets": 2, "vaults": 0}); self.assertEqual(out["cap_hit"], ["tier2_wallets"])

    def test_budgets_are_enforced_across_runs_in_the_same_day_from_the_run_log(self):
        self.queue(V[:2], ROLE_VAULT, 9); self.queue(W[:2], ROLE_WALLET, 1)
        out1 = self._run(tier2_cap_wallets=1, tier2_cap_vaults=1)
        self.assertEqual(out1["tier2_by_group"], {"wallets": 1, "vaults": 1})
        out2 = self._run(tier2_cap_wallets=1, tier2_cap_vaults=1, now_ms=NOW + 3_600_000)      # same UTC day: nothing left
        self.assertEqual(out2["tier2_by_group"], {"wallets": 0, "vaults": 0}); self.assertEqual(sorted(out2["cap_hit"]), ["tier2_vaults", "tier2_wallets"])
        out3 = self._run(tier2_cap_wallets=1, tier2_cap_vaults=1, now_ms=NOW + DAY)             # next day: budgets reset
        self.assertEqual(out3["tier2_by_group"], {"wallets": 1, "vaults": 1})
        day1 = [r for r in self.store.runs(limit=50) if r["started_ms"] < NOW + DAY]            # the first day's ledger rows
        per_kind = {}
        for r in day1:
            per_kind[r["kind"]] = per_kind.get(r["kind"], 0) + r["items"]
        self.assertEqual((per_kind["tier2_wallets"], per_kind["tier2_vaults"], per_kind["tier2"]), (1, 1, 2))   # total row still written
        self.assertEqual(self.store.day_counts("tier2_wallets", NOW + DAY)[0], 1)                 # day 2 so far
        rows = {r["kind"]: r for r in self.store.runs(limit=50) if r["started_ms"] >= NOW + DAY}
        self.assertEqual(rows["tier2_wallets"]["detail"], {"cap": 1, "status": "complete"}); self.assertEqual(rows["tier2_vaults"]["items"], 1)

    def test_no_perp_fills_guard_does_not_consume_a_reserved_slot(self):
        self.queue(W[:3], ROLE_WALLET, 1); self.nofills = {W[0]}
        self.store.put_candidate(Candidate(W[0], 1, 1, status="queued", roles=ROLE_WALLET, priority=9))   # first in line
        out = self._run(tier2_cap_wallets=1, tier2_cap_vaults=0)
        self.assertEqual(out["tier2_skipped_no_perp"], 1); self.assertEqual(out["tier2_by_group"]["wallets"], 1)
        self.assertEqual(self.store.candidate(W[0]).status, "no_perp_fills"); self.assertEqual(self.status(W[1:3]).count("evaluated"), 1)

    def test_empty_queue_and_not_yet_due_candidates_are_handled(self):
        out = self._run(tier2_cap_wallets=15, tier2_cap_vaults=5)                              # nothing queued at all
        self.assertEqual(out["tier2_by_group"], {"wallets": 0, "vaults": 0}); self.assertEqual(out["cap_hit"], [])
        self.store.put_candidate(Candidate(W[0], 1, 1, status="queued", roles=ROLE_WALLET, priority=5, next_due_ms=NOW + DAY))
        out = self._run(tier2_cap_wallets=15, tier2_cap_vaults=5)
        self.assertEqual(out["tier2"], 0); self.assertEqual(self.store.candidate(W[0]).status, "queued")   # parked, slot kept

    def test_leaders_and_roleless_addresses_draw_from_the_wallet_budget(self):
        self.store.put_candidate(Candidate(A[20], 1, 1, status="queued", roles="vault_leader", priority=5))
        self.store.put_candidate(Candidate(A[21], 1, 1, status="queued", roles="", priority=4))
        self.store.put_candidate(Candidate(A[22], 1, 1, status="queued", roles="vault,vault_leader", priority=9))
        out = self._run(tier2_cap_wallets=2, tier2_cap_vaults=0)
        self.assertEqual(out["tier2_by_group"], {"wallets": 2, "vaults": 0}); self.assertEqual(self.store.candidate(A[22]).status, "queued")

    def test_cap_sources_settings_env_and_legacy_split(self):
        self.assertEqual(pl.tier2_caps(S), {"wallets": 15, "vaults": 1})          # settings defaults: 15 wallets, 1 vault (2026-12-08)
        self.assertEqual(pl.tier2_caps(replace(S, tier2_daily_cap_wallets=7, tier2_daily_cap_vaults=3)), {"wallets": 7, "vaults": 3})
        self.assertEqual(pl.tier2_caps(S, tier2_cap=20), {"wallets": 15, "vaults": 5})
        self.assertEqual(pl.tier2_caps(S, tier2_cap=4), {"wallets": 3, "vaults": 1})
        self.assertEqual(pl.tier2_caps(S, tier2_cap=1), {"wallets": 1, "vaults": 0})
        self.assertEqual(pl.tier2_caps(S, tier2_cap=20, wallets=2), {"wallets": 2, "vaults": 1})   # explicit per-group wins; the other group keeps its setting (1)
        from wallet_judge.config import settings
        os.environ["WJ_TIER2_DAILY_CAP_WALLETS"] = "11"; os.environ["WJ_TIER2_DAILY_CAP_VAULTS"] = "2"
        try:
            st = settings(); self.assertEqual((st.tier2_daily_cap_wallets, st.tier2_daily_cap_vaults), (11, 2))
        finally:
            del os.environ["WJ_TIER2_DAILY_CAP_WALLETS"], os.environ["WJ_TIER2_DAILY_CAP_VAULTS"]
        self.assertEqual((settings().tier2_daily_cap_wallets, settings().tier2_daily_cap_vaults), (15, 1))   # default vault cap 1 while vaults are blocked (2026-12-08)


if __name__ == "__main__":
    unittest.main()


class LedgerAsYouGo(unittest.TestCase):
    """A run that dies mid-way must still leave today's Tier-2 count correct, so the next hourly run cannot exceed
    the caps (the 2026-12-06/07 crashes needed hand-written reconciliation rows)."""
    def setUp(self):
        self.store = Store(os.path.join(tempfile.mkdtemp(), "t.sqlite"))
        self._orig = pl.tier2_one

    def tearDown(self):
        pl.tier2_one = self._orig

    def test_crash_after_first_slot_is_already_in_the_ledger(self):
        for i, a in enumerate(W[:4]):
            self.store.put_candidate(Candidate(a, 1, 1, status="queued", roles=ROLE_WALLET, priority=10 - i))
        calls = []

        def crashy(store, prov, c, now, *a):
            calls.append(c.address)
            if len(calls) == 2:
                raise RuntimeError("process died")                                  # not a per-candidate failure: the run itself dies
            return pl._set(store, c, now, status="evaluated")
        pl.tier2_one = crashy
        with self.assertRaises(RuntimeError):
            pl.run_pipeline(self.store, S, FakeProvider(), tier1_cap=0, tier2_cap_wallets=3, tier2_cap_vaults=0, now_ms=NOW)
        day0 = NOW - NOW % DAY
        # reserve-before-evaluate: the completed first slot AND the attempt that died are both on the books (2)
        self.assertEqual(self.store.day_counts("tier2_wallets", day0)[0], 2)
        rows = {r["kind"]: r for r in self.store.runs(limit=10)}
        self.assertEqual(rows["pipeline"]["detail"]["status"], "running")             # the crash is visible, never silent
        self.assertEqual(rows["tier2_wallets"]["detail"], {"cap": 3, "status": "running"})
        # the next run the same day gets cap - 2, not a fresh cap
        pl.tier2_one = lambda store, prov, c, now, *a: pl._set(store, c, now, status="evaluated")
        out = pl.run_pipeline(self.store, S, FakeProvider(), tier1_cap=0, tier2_cap_wallets=3, tier2_cap_vaults=0, now_ms=NOW + 3_600_000)
        self.assertEqual(out["tier2_by_group"]["wallets"], 1); self.assertIn("tier2_wallets", out["cap_hit"])
        self.assertEqual(self.store.day_counts("tier2_wallets", day0)[0], 3)           # never more than the cap in the day
        done = {r["kind"]: r for r in self.store.runs(limit=10) if r["started_ms"] == NOW + 3_600_000}
        self.assertEqual(done["tier2_wallets"]["detail"]["status"], "complete")

    def test_crash_DURING_an_evaluation_is_already_counted(self):
        # the slot is reserved and written before tier2_one runs: a hard death inside the evaluation cannot give the
        # next run a fresh slot (the strict reading of "never more than the cap in a UTC day")
        for i, a in enumerate(W[:3]):
            self.store.put_candidate(Candidate(a, 1, 1, status="queued", roles=ROLE_WALLET, priority=10 - i))

        def dies_inside(store, prov, c, now, *a):
            raise KeyboardInterrupt("killed mid-evaluation")
        pl.tier2_one = dies_inside
        with self.assertRaises(KeyboardInterrupt):
            pl.run_pipeline(self.store, S, FakeProvider(), tier1_cap=0, tier2_cap_wallets=2, tier2_cap_vaults=0, now_ms=NOW)
        day0 = NOW - NOW % DAY
        self.assertEqual(self.store.day_counts("tier2_wallets", day0)[0], 1)         # reserved before the attempt
        pl.tier2_one = lambda store, prov, c, now, *a: pl._set(store, c, now, status="evaluated")
        out = pl.run_pipeline(self.store, S, FakeProvider(), tier1_cap=0, tier2_cap_wallets=2, tier2_cap_vaults=0, now_ms=NOW + 3_600_000)
        self.assertEqual(out["tier2_by_group"]["wallets"], 1)                       # cap 2 - 1 already spent
        self.assertEqual(self.store.day_counts("tier2_wallets", day0)[0], 2)

    def test_no_perp_fills_releases_the_reserved_slot_and_failed_keeps_it(self):
        self.store.put_candidate(Candidate(W[0], 1, 1, status="queued", roles=ROLE_WALLET, priority=9))
        self.store.put_candidate(Candidate(W[1], 1, 1, status="queued", roles=ROLE_WALLET, priority=8))
        self.store.put_candidate(Candidate(W[2], 1, 1, status="queued", roles=ROLE_WALLET, priority=7))
        outcomes = {W[0]: "no_perp_fills", W[1]: "failed", W[2]: "evaluated"}
        pl.tier2_one = lambda store, prov, c, now, *a: pl._set(store, c, now, status=outcomes[c.address])
        out = pl.run_pipeline(self.store, S, FakeProvider(), tier1_cap=0, tier2_cap_wallets=2, tier2_cap_vaults=0, now_ms=NOW)
        self.assertEqual((out["tier2"], out["tier2_skipped_no_perp"], out["failures"]), (2, 1, 1))   # guard skip free, failure counted
        day0 = NOW - NOW % DAY
        self.assertEqual(self.store.day_counts("tier2_wallets", day0)[0], 2)
        rows = {r["kind"]: r for r in self.store.runs(limit=10)}
        self.assertEqual(rows["pipeline"]["detail"]["status"], "complete"); self.assertEqual(rows["pipeline"]["failures"], 1)

    def test_clean_run_ledger_is_unchanged_in_shape(self):
        self.store.put_candidate(Candidate(W[0], 1, 1, status="queued", roles=ROLE_WALLET, priority=5))
        pl.tier2_one = lambda store, prov, c, now, *a: pl._set(store, c, now, status="evaluated")
        pl.run_pipeline(self.store, S, FakeProvider(), tier1_cap=0, tier2_cap_wallets=2, tier2_cap_vaults=0, now_ms=NOW)
        kinds = sorted(r["kind"] for r in self.store.runs(limit=10))
        self.assertEqual(kinds, ["pipeline", "tier1", "tier2", "tier2_vaults", "tier2_wallets"])   # one row per kind, no leftovers
        self.assertEqual({r["kind"]: r["items"] for r in self.store.runs(limit=10)}["tier2_wallets"], 1)
