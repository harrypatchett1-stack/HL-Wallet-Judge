"""Vault entities: roles are a set, relationships carry provenance, the leader's series is never a personal
record, and the Tier-2 guard is authoritative and audited."""
import json
import os
import tempfile
import unittest

from wallet_judge.discovery import pipeline as pl
from wallet_judge.discovery.metrics import SCOPE_PERSONAL, SCOPE_VAULT, TIER1, TIER1_VAULT
from wallet_judge.discovery.sources import import_vault_leaders, migrate_legacy_vault_screens
from wallet_judge.models import ROLE_LEADER, ROLE_VAULT, ROLE_WALLET, Candidate, CandidateEvent, Sighting
from wallet_judge.store import Store
from wallet_judge.web import api
from tests.test_pipeline import A, NOW, S, FakeProvider, portfolio_payload, seen

LEADER, VAULT1, VAULT2, CHILD, HYBRID = A[10], A[11], A[12], A[13], A[14]
VAULTS = [
    {"summary": {"leader": LEADER, "vaultAddress": VAULT1, "name": "Alpha", "tvl": "500", "isClosed": False, "createTimeMillis": 1, "relationship": {"type": "normal"}}},
    {"summary": {"leader": LEADER, "vaultAddress": VAULT2, "name": "Parent", "tvl": "900", "isClosed": False, "createTimeMillis": 2,
                 "relationship": {"type": "normal", "data": {"childAddresses": [CHILD]}}}},
    {"summary": {"leader": LEADER, "vaultAddress": CHILD, "name": "Child", "tvl": "10", "isClosed": False, "createTimeMillis": 3,
                 "relationship": {"type": "child", "data": {"parentAddress": VAULT2}}}},
    # a vault address that itself LEADS another vault: both roles on one address
    {"summary": {"leader": VAULT1, "vaultAddress": HYBRID, "name": "LedByVault", "tvl": "5", "isClosed": False, "createTimeMillis": 4, "relationship": {"type": "normal"}}},
]


class VaultProvider(FakeProvider):
    """Adds vaultDetails and a scripted guard answer per address."""

    def __init__(self, fills=None, positions=None, **kw):
        super().__init__(**kw)
        self.fills, self.positions = fills or {}, positions or {}

    def _t(self, body):
        self.calls.append(body)
        t, u = body["type"], body.get("user") or body.get("vaultAddress", "")
        if t == "vaultDetails":
            return {"leader": LEADER, "name": "Alpha", "followers": [{}] * 7, "leaderFraction": 0.2, "leaderCommission": 0.1,
                    "relationship": {"type": "normal"}, "isClosed": False, "portfolio": portfolio_payload(30)}
        if t == "userFillsByTime":
            rows = self.fills.get(u, [])
            return rows if body.get("startTime", 0) == 0 else rows[-5:]
        if t == "clearinghouseState":
            return {"marginSummary": {"accountValue": str(self.equity)}, "assetPositions": [{}] * self.positions.get(u, 0), "time": NOW}
        return super()._t(body)


def fills(n_perp, n_spot=0):
    return [{"coin": "BTC", "time": NOW} for _ in range(n_perp)] + [{"coin": "@1", "time": NOW} for _ in range(n_spot)]


class Roles(unittest.TestCase):
    def setUp(self):
        self.store = Store(os.path.join(tempfile.mkdtemp(), "t.sqlite"))

    def test_roles_are_a_set_and_relationships_keep_provenance(self):
        r = import_vault_leaders(self.store, fetch=lambda: VAULTS, now_ms=NOW)
        self.assertEqual(r["links"], 4)
        self.assertEqual(self.store.candidate(LEADER).role_set, {ROLE_LEADER})
        self.assertEqual(self.store.candidate(VAULT2).role_set, {ROLE_VAULT})
        self.assertEqual(self.store.candidate(VAULT1).role_set, {ROLE_VAULT, ROLE_LEADER})      # both, not either
        self.assertEqual(self.store.candidate(VAULT1).status, "new")                              # evaluable, not screened
        links = {(v.vault_address, v.relationship) for v in self.store.vault_links(LEADER)}
        self.assertEqual(links, {(VAULT1, "normal"), (VAULT2, "parent"), (CHILD, "child")})
        parent = next(v for v in self.store.vault_links(VAULT2) if v.vault_address == VAULT2)
        self.assertEqual(json.loads(parent.child_addresses), [CHILD]); self.assertEqual(parent.source, "vault_list")
        child = next(v for v in self.store.vault_links(CHILD) if v.vault_address == CHILD)
        self.assertEqual(child.parent_address, VAULT2)
        # VAULT1 is a vault AND leads HYBRID: provenance from both sides, nothing collapsed
        self.assertEqual({s.source for s in self.store.sightings(VAULT1)}, {"vault_address", "vault"})
        self.assertEqual({s.source for s in self.store.sightings(VAULT2)}, {"vault_address"})
        self.assertEqual({s.source for s in self.store.sightings(LEADER)}, {"vault"})

    def test_migration_lifts_only_is_vault_and_preserves_decisions_and_sightings(self):
        self.store.put_candidate(Candidate(VAULT1, 1, 1, status="screened_out", screen_rule="is_vault", decision="watching", decision_note="hm"))
        self.store.put_candidate(Candidate(A[1], 1, 1, status="screened_out", screen_rule="empty_account"))
        self.store.upsert_sightings([Sighting(VAULT1, "ws_trades", "BTC", 60_000, 3, "{}")])
        self.assertEqual(migrate_legacy_vault_screens(self.store, now_ms=NOW), 1)
        v = self.store.candidate(VAULT1)
        self.assertEqual((v.status, v.screen_rule, v.decision, v.decision_note, v.role_set), ("new", "", "watching", "hm", {ROLE_VAULT}))
        self.assertEqual(self.store.candidate(A[1]).status, "screened_out")                     # other screens untouched
        self.assertEqual(self.store.sightings(VAULT1)[0].count, 3)                                 # sightings untouched

    def test_reimport_is_idempotent(self):
        import_vault_leaders(self.store, fetch=lambda: VAULTS, now_ms=NOW)
        import_vault_leaders(self.store, fetch=lambda: VAULTS, now_ms=NOW + 120_000)
        self.assertEqual(len(self.store.vault_links(LEADER)), 3)
        self.assertEqual(self.store.candidate(VAULT1).role_set, {ROLE_VAULT, ROLE_LEADER})


class Tier1ByRole(unittest.TestCase):
    def setUp(self):
        self.store = Store(os.path.join(tempfile.mkdtemp(), "t.sqlite"))
        import_vault_leaders(self.store, fetch=lambda: VAULTS, now_ms=NOW)
        pl.refresh_tier0(self.store, S, set(), NOW)

    def test_vault_uses_its_own_series_and_is_labelled_vault(self):
        prov = VaultProvider()
        pl.run_pipeline(self.store, S, prov, tier1_cap=10, tier2_cap=0, now_ms=NOW)
        m = self.store.tier1(VAULT2)["metrics"]
        self.assertEqual((m["basis"], m["scope"]), (TIER1_VAULT, SCOPE_VAULT)); self.assertIn("VAULT", m["proxy_note"])
        self.assertTrue(any(b["type"] == "vaultDetails" for b in prov.calls))
        det = next(v for v in self.store.vault_links(VAULT2) if v.source == "vault_details")
        self.assertEqual((det.followers, det.leader_fraction), (7, 0.2))                          # richer observation kept separately
        c = self.store.candidate(VAULT2)
        self.assertIn("vault entity", c.priority_reasons)

    def test_leader_series_is_flagged_and_gets_no_track_record_bonus(self):
        prov = VaultProvider(portfolios={LEADER: portfolio_payload(40)})
        pl.run_pipeline(self.store, S, prov, tier1_cap=10, tier2_cap=0, now_ms=NOW)
        m = self.store.tier1(LEADER)["metrics"]
        self.assertEqual((m["basis"], m["scope"], m["may_include_vault_pnl"]), (TIER1, SCOPE_PERSONAL, True))
        self.assertIn("NOT its personal trading record", m["proxy_note"])
        c = self.store.candidate(LEADER)
        self.assertNotIn("track record", c.priority_reasons.replace("no track-record bonus", ""))
        self.assertIn("may include vault P&L", c.priority_reasons)
        self.assertNotIn("adequate longevity evidence", c.priority_reasons)                        # 40 weeks, but not credited
        vault_prio = self.store.candidate(VAULT2).priority
        self.assertGreater(vault_prio, c.priority)                                                  # the bonus sits on the vault

    def test_leader_with_a_current_drawdown_does_not_crash_priority(self):
        """Regression (2026-12-07): the drawdown check referenced `m` inside the leader branch where it
        is never assigned -> UnboundLocalError aborted the whole pipeline run for 10 of 23 leaders."""
        from wallet_judge.discovery.metrics import TIER1
        t1 = {"basis": TIER1, "scope": "personal", "may_include_vault_pnl": True, "months_active": 12,
              "evidence_level": "adequate", "drawdown_now_usd": 5_000.0}
        score, why = pl.compute_priority({"sources": ["vault"], "distinct_coins": 2, "distinct_days": 1}, t1, "", set(),
                                         frozenset({ROLE_LEADER}))
        self.assertNotIn("adequate longevity evidence", " ".join(why))        # still not credited
        self.assertIn("may include vault P&L", " ".join(why))
        self.assertNotIn("drawdown", " ".join(why))                             # no personal-record remark for a leader
        # and the same metrics on a plain wallet still produce the drawdown remark
        t1w = dict(t1, may_include_vault_pnl=False)
        _, why_w = pl.compute_priority({"sources": [], "distinct_coins": 2, "distinct_days": 1}, t1w, "", set(), frozenset({ROLE_WALLET}))
        self.assertIn("currently in a drawdown with a long record", " ".join(why_w))

    def test_refresh_tier0_survives_drawdown_leaders_end_to_end(self):
        import json as _json
        self.store.put_tier1(LEADER, {}, {"basis": "tier1_weekly_pnl_proxy", "scope": "personal", "may_include_vault_pnl": True,
                                          "months_active": 12, "evidence_level": "adequate", "drawdown_now_usd": 1.0}, 42.0, NOW)
        n = pl.refresh_tier0(self.store, S, set(), NOW)          # used to raise UnboundLocalError here
        self.assertGreaterEqual(n, 1)
        self.assertIn("may include vault P&L", self.store.candidate(LEADER).priority_reasons)

    def test_plain_wallet_is_unaffected(self):
        seen(self.store, A[0]); pl.refresh_tier0(self.store, S, set(), NOW)
        pl.run_pipeline(self.store, S, VaultProvider(portfolios={A[0]: portfolio_payload(40)}), tier1_cap=20, tier2_cap=0, now_ms=NOW)
        m = self.store.tier1(A[0])["metrics"]
        self.assertEqual((m["scope"], m["may_include_vault_pnl"]), (SCOPE_PERSONAL, False))
        self.assertEqual(self.store.candidate(A[0]).role_set, {ROLE_WALLET})                       # observed on the trades feed


class Tier2Guard(unittest.TestCase):
    def setUp(self):
        self.store = Store(os.path.join(tempfile.mkdtemp(), "t.sqlite"))
        import_vault_leaders(self.store, fetch=lambda: VAULTS, now_ms=NOW)

    def queue(self, *addrs):
        for a in addrs:
            pl._set(self.store, self.store.candidate(a), NOW, status="queued", priority=50)

    def _run_tier2(self, prov, cap=5):
        orig = pl.ingest_wallet, pl.compute_reports
        pl.ingest_wallet = lambda *a, **k: None
        pl.compute_reports = lambda *a, **k: [{"wallet": a[3][0], "months": [], "repeatability": {}, "early_edge": {}, "velocity": {}, "impact_summary": {}, "coverage": {}, "flags": []}]
        try:
            # per-group caps (2026-12-08 reservation): give each group `cap` so the guard tests stay about the guard
            return pl.run_pipeline(self.store, S, prov, tier1_cap=0, tier2_cap_wallets=cap, tier2_cap_vaults=cap, now_ms=NOW)
        finally:
            pl.ingest_wallet, pl.compute_reports = orig

    def test_leader_with_no_own_perp_fills_consumes_no_slot_and_points_at_the_vault(self):
        self.queue(LEADER)
        prov = VaultProvider(fills={LEADER: fills(0, n_spot=110)}, positions={LEADER: 0})
        out = self._run_tier2(prov, cap=1)
        self.assertEqual((out["tier2"], out.get("tier2_skipped_no_perp")), (0, 1))
        self.assertNotIn("tier2", out["cap_hit"])                                                   # the slot is still free
        c = self.store.candidate(LEADER)
        self.assertEqual((c.status, c.evidence_level, c.role_set), ("no_perp_fills", "none", {ROLE_LEADER}))   # never became personal_wallet
        ev = next(e for e in self.store.candidate_events(LEADER) if e.kind == "guard")
        self.assertIn("slot NOT consumed", ev.detail); self.assertIn('"decided_by": "none"', ev.detail)
        self.assertIn("evaluate the vault entity instead", ev.detail)
        for v in (VAULT1[:10], VAULT2[:10], CHILD[:10]):
            self.assertIn(v, ev.detail)

    def test_vault_with_own_fills_is_evaluated_as_a_vault(self):
        self.queue(VAULT2)
        out = self._run_tier2(VaultProvider(fills={VAULT2: fills(2000)}), cap=1)
        self.assertEqual(out["tier2"], 1)
        c = self.store.candidate(VAULT2); self.assertEqual(c.status, "evaluated"); self.assertEqual(c.role_set, {ROLE_VAULT})   # not personal_wallet
        self.assertEqual(self.store.tier2(VAULT2)["metrics"]["scope"], SCOPE_VAULT)
        self.assertEqual(self.store.report_cache(VAULT2)[1]["performance_scope"], SCOPE_VAULT)
        ev = next(e for e in self.store.candidate_events(VAULT2) if e.kind == "guard")
        self.assertIn("slot consumed", ev.detail); self.assertIn('"decided_by": "page1_perp"', ev.detail)

    def test_guard_signals_full_spot_page_then_recent_then_positions(self):
        lim = pl.MeteredLimiter(sleep=lambda s: None)
        # 2000 spot fills on page 1, 0 recent perp, but a live position -> eligible by live_positions
        prov = VaultProvider(fills={A[0]: fills(0, n_spot=2000)}, positions={A[0]: 2}); prov.limiter = lim
        chk = pl.perp_activity_check(prov, lim, A[0], NOW)
        self.assertEqual((chk["page1_fills"], chk["page1_perp"], chk["recent_perp"], chk["live_positions"], chk["decided_by"], chk["eligible"]),
                         (2000, 0, 0, 2, "live_positions", True))
        self.assertEqual(chk["weight"], 20 + 2000 // 20 + 20 + 5 // 20 + 2)                        # actually charged
        # short spot-only page: no recent-page call is made
        prov2 = VaultProvider(fills={A[1]: fills(0, n_spot=5)}); prov2.limiter = lim
        chk2 = pl.perp_activity_check(prov2, lim, A[1], NOW)
        self.assertIsNone(chk2["recent_perp"]); self.assertFalse(chk2["eligible"])
        self.assertFalse(any(b.get("startTime", 0) > 0 for b in prov2.calls if b["type"] == "userFillsByTime"))

    def test_guard_counts_hip3_perp_fills_and_excludes_spot_and_prediction(self):
        lim = pl.MeteredLimiter(sleep=lambda s: None)
        prov = VaultProvider(fills={A[2]: [{"coin": "xyz:NVDA", "time": NOW}, {"coin": "@7", "time": NOW}, {"coin": "#3", "time": NOW}, {"coin": "PURR/USDC", "time": NOW}]})
        prov.limiter = lim
        chk = pl.perp_activity_check(prov, lim, A[2], NOW)
        self.assertEqual((chk["page1_perp"], chk["decided_by"]), (1, "page1_perp"))

    def test_wallet_that_passes_the_guard_gains_personal_wallet_role(self):
        self.store.put_candidate(Candidate(A[3], 1, 1)); self.queue(A[3])
        self._run_tier2(VaultProvider(fills={A[3]: fills(3)}), cap=1)
        self.assertEqual(self.store.candidate(A[3]).role_set, {ROLE_WALLET})


class ApiSeparation(unittest.TestCase):
    def test_rows_carry_roles_links_scope_and_entity_split_counts(self):
        store = Store(os.path.join(tempfile.mkdtemp(), "t.sqlite"))
        import_vault_leaders(store, fetch=lambda: VAULTS, now_ms=NOW)
        rows = {r["address"]: r for r in api.candidates_overview(store)}
        self.assertEqual(rows[VAULT1]["roles"], [ROLE_VAULT, ROLE_LEADER])
        self.assertEqual(rows[VAULT1]["links"]["as_vault"][0]["leader"], LEADER)
        self.assertEqual(rows[VAULT1]["links"]["as_leader"][0]["vault"], HYBRID)
        self.assertEqual(rows[LEADER]["links"]["as_vault"], [])
        self.assertEqual(len(rows[LEADER]["links"]["as_leader"]), 3)
        # a tier2 row from before scopes existed must not hide the tier1 scope
        store.put_tier1(LEADER, {}, {"scope": "personal", "basis": "tier1_weekly_pnl_proxy"}, 42.0, NOW)
        store.put_tier2(LEADER, {"basis": "tier2_fills"}, NOW)
        self.assertEqual(api.candidate_detail(store, LEADER)["performance_scope"], "personal")
        c = api.candidate_counts(store)
        self.assertEqual(c["by_role"], {ROLE_LEADER: 2, ROLE_VAULT: 4})
        self.assertEqual(set(c["by_entity_status"]), {"vault", "vault_leader"})
