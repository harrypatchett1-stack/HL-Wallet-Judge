import os
import sqlite3
import tempfile
import unittest

from wallet_judge.config import Settings
from wallet_judge.instances.apex_client import ApexClient
from wallet_judge.models import ApexInstance
from wallet_judge.store import Store
from wallet_judge.web import api
from tests.apex_fake import FakeApex

W1, W2 = "0x" + "1" * 40, "0x" + "2" * 40
S = Settings("x", "127.0.0.1", 8060, allow_live_writes=False, allow_multi_instance=False, apex_timeout_s=1)


class WebApi(unittest.TestCase):
    def setUp(self):
        self.store = Store(os.path.join(tempfile.mkdtemp(), "t.sqlite"))

    def test_add_instance_validates_and_never_stores_a_token(self):
        v = api.add_instance(self.store, {"id": "apex1", "label": "Apex 1", "base_url": "http://127.0.0.1:8053/",
                                          "token_env": "WF_TOKEN_APEX1", "expected_identity": {"port": "8053"}}, now_ms=5)
        self.assertEqual(v["base_url"], "http://127.0.0.1:8053")
        self.assertEqual(v["token_env"], "WF_TOKEN_APEX1"); self.assertFalse(v["token_configured"])
        row = self.store.db.execute("SELECT * FROM apex_instances").fetchone()
        self.assertNotIn("s3cret", str(row))
        for bad in ({"id": "Bad Id", "base_url": "http://x"}, {"id": "ok", "base_url": "ftp://x"},
                    {"id": "ok", "base_url": "http://x", "expected_identity": "8053"}):
            with self.assertRaises(ValueError):
                api.add_instance(self.store, bad)

    def test_refresh_snapshots_reconciles_and_isolates_failures(self):
        api.add_instance(self.store, {"id": "a", "base_url": "http://a"}, now_ms=1)
        inst = self.store.instance("a")
        api.create_assignment(self.store, {"wallet": W1, "instance_id": "a"}, S, now_ms=2)
        fake = FakeApex(roster=[W2])
        v = api.refresh_instance(self.store, ApexClient("http://a", transport=fake.transport), inst, S, now_ms=3)
        self.assertEqual(v["status"]["equity_usd"], 12_345.0)
        self.assertEqual(v["roster"], [W2])
        self.assertTrue(v["managed_mode"]["write_allowed"])
        kinds = sorted(d["kind"] for d in v["reconciliation"]["discrepancies"])
        self.assertEqual(kinds, ["not_yet_pushed", "unmanaged_on_apex"])
        self.assertIsNone(v["error"])
        self.assertEqual(fake.posts, [])                                   # a refresh is read-only
        down = FakeApex(healthy=False)
        v = api.refresh_instance(self.store, ApexClient("http://a", transport=down.transport), inst, S, now_ms=4)
        self.assertIsNotNone(v["error"]); self.assertFalse(v["managed_mode"]["write_allowed"])
        self.assertEqual(v["roster"], [W2])                                # last good snapshot kept

    def test_wallets_overview_comes_from_the_report_cache(self):
        self.store.put_report_cache(W1, {"wallet": W1, "flags": ["TRUNCATED_HISTORY"],
                                         "impact_summary": {"active_months": 3, "months_with_impact_pct": 1, "total_net_pnl_usd": 42.5},
                                         "repeatability": {"label": "insufficient"}, "velocity": {"label": "high"},
                                         "early_edge": {"label": "insufficient_data"}, "copyability": {"summary": {"copyable_pct": 0.5}},
                                         "coverage": {"completeness": "truncated"}}, 99)
        api.add_instance(self.store, {"id": "a", "base_url": "http://a"}, now_ms=1)
        api.create_assignment(self.store, {"wallet": W1, "instance_id": "a"}, S, now_ms=2)
        rows = api.wallets_overview(self.store)
        self.assertEqual(rows[0]["wallet"], W1); self.assertEqual(rows[0]["computed_ms"], 99)
        self.assertEqual(rows[0]["repeatability"], "insufficient"); self.assertEqual(rows[0]["assigned_to"], ["a"])
        self.assertEqual(api.wallet_detail(self.store, W1.upper())["report"]["wallet"], W1)
        self.assertIsNone(api.wallet_detail(self.store, W2))

    def test_push_through_the_api_is_dry_run_unless_confirm_is_literally_true(self):
        api.add_instance(self.store, {"id": "a", "base_url": "http://a"}, now_ms=1)
        api.create_assignment(self.store, {"wallet": W1, "instance_id": "a"}, S, now_ms=2)
        fake = FakeApex(); factory = lambda inst: ApexClient(inst.base_url, transport=fake.transport)  # noqa: E731
        for confirm in (None, False, "true", 1, "yes"):
            r = api.push_assignment(self.store, factory, S, {"wallet": W1, "instance_id": "a", "confirm": confirm})
            self.assertTrue(r["dry_run"], confirm)
        self.assertEqual(fake.posts, [])
        r = api.push_assignment(self.store, factory, S, {"wallet": W1, "instance_id": "a", "confirm": True})
        self.assertEqual(r["state"], "pushed"); self.assertEqual(len(fake.posts), 1)
        self.assertEqual(api.assignments_overview(self.store)[0]["state"], "pushed")
        self.assertEqual([e["outcome"] for e in api.events(self.store)][:2], ["ok", "dry_run"])

    def test_guards_are_reported(self):
        g = api.guards(S)
        self.assertFalse(g["allow_live_writes"]); self.assertFalse(g["allow_multi_instance"])


class Migration(unittest.TestCase):
    def test_new_tables_are_added_without_touching_existing_rows(self):
        path = os.path.join(tempfile.mkdtemp(), "legacy.sqlite")
        legacy = sqlite3.connect(path)
        legacy.execute("CREATE TABLE wallets (wallet TEXT PRIMARY KEY, label TEXT, added_ms INTEGER)")
        legacy.execute("INSERT INTO wallets VALUES (?,?,?)", (W1, "", 7))
        legacy.execute("CREATE TABLE equity (wallet TEXT, time_ms INTEGER, account_value REAL, series TEXT, "
                       "PRIMARY KEY (wallet, time_ms))")
        legacy.execute("INSERT INTO equity VALUES (?,?,?,?)", (W1, 1, 48_352.56, "perpWeek"))
        legacy.commit(); legacy.close()
        store = Store(path)
        tables = {r[0] for r in store.db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        for t in ("apex_instances", "wallet_assignments", "assignment_events", "instance_snapshots", "report_cache"):
            self.assertIn(t, tables)
        self.assertEqual(store.wallets(), [W1])
        self.assertEqual([(p.account_value, p.basis) for p in store.equity(W1)], [(48_352.56, None)])
        self.assertEqual(store.instances(), []); self.assertEqual(store.assignments(), [])
