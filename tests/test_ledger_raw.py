"""Raw ledger payload capture (Harry, 2026-12-08): evidence preservation only - no extra request, no classification change."""
import json
import os
import sqlite3
import tempfile
import unittest

from wallet_judge.models import LedgerEvent
from wallet_judge.providers.hyperliquid import HyperliquidProvider, WeightLimiter
from wallet_judge.store import Store

W = "0x" + "a" * 40
T0 = 1_796_000_000_000


class Capture(unittest.TestCase):
    def provider(self, rows):
        calls = []

        def transport(body):
            calls.append(body)
            return rows if calls.count(body) == 1 or body.get("startTime", 0) <= rows[-1]["time"] else []
        p = HyperliquidProvider(limiter=WeightLimiter(sleep=lambda s: None), transport=transport)
        return p, calls

    def test_raw_delta_is_kept_verbatim_with_no_extra_request(self):
        rows = [{"time": T0, "hash": "h1", "delta": {"type": "vaultWithdraw", "vault": "0xv", "user": W, "requestedUsd": "123.4", "netWithdrawnUsd": "120.0"}},
                {"time": T0 + 1, "hash": "h2", "delta": {"type": "vaultDeposit", "vault": "0xv", "usdc": "50.5"}},
                {"time": T0 + 2, "hash": "h3", "delta": {"type": "deposit", "usdc": "10"}}]
        p, calls = self.provider(rows)
        ev, cov = p.ledger(W)
        self.assertEqual([c["type"] for c in calls].count("userNonFundingLedgerUpdates"), len(calls))   # only the one paged query
        self.assertEqual(len(ev), 3)
        wd, dep, dp = ev
        self.assertEqual(json.loads(wd.raw), rows[0]["delta"])                 # withdrawal payload now preserved
        self.assertIsNone(wd.usdc); self.assertIsNone(wd.perp_flow)              # ...and still unclassified, amount still not inferred
        self.assertEqual(dep.usdc, 50.5); self.assertIsNone(dep.perp_flow); self.assertEqual(json.loads(dep.raw)["type"], "vaultDeposit")
        self.assertEqual((dp.usdc, dp.perp_flow), (10.0, 10.0))                 # unchanged classification for known kinds
        self.assertEqual((cov.kind, cov.earliest_ms, cov.latest_ms, cov.count), ("ledger", T0, T0 + 2, 3))

    def test_missing_or_malformed_delta_is_stored_not_dropped(self):
        rows = [{"time": T0, "hash": "h1"},                                            # no delta at all
                {"time": T0 + 1, "hash": "h2", "delta": "not-an-object"},             # non-dict delta
                {"time": T0 + 2, "hash": "h3", "delta": {"type": "deposit", "usdc": "garbage"}},   # unparsable amount
                {"time": T0 + 3, "hash": "h4", "delta": {"type": "withdraw"}}]        # usdc missing
        p, _ = self.provider(rows)
        ev, _ = p.ledger(W)
        self.assertEqual([e.kind for e in ev], ["unknown", "unknown", "deposit", "withdraw"])
        self.assertEqual([e.raw for e in ev][:2], [None, '"not-an-object"'])
        self.assertEqual([e.usdc for e in ev], [None, None, None, None])
        self.assertEqual([e.perp_flow for e in ev], [None, None, None, None])     # nothing guessed


class Storage(unittest.TestCase):
    def test_round_trip_and_default_none(self):
        s = Store(os.path.join(tempfile.mkdtemp(), "t.sqlite"))
        s.replace_ledger(W, [LedgerEvent(W, T0, "vaultWithdraw", None, None, '{"a":1}'), LedgerEvent(W, T0 + 1, "deposit", 5.0, 5.0)])
        back = s.ledger(W)
        self.assertEqual([e.raw for e in back], ['{"a":1}', None]); self.assertEqual(back[1].perp_flow, 5.0)

    def test_migration_adds_the_column_to_an_existing_table_and_keeps_old_rows(self):
        path = os.path.join(tempfile.mkdtemp(), "old.sqlite")
        db = sqlite3.connect(path)
        db.execute("CREATE TABLE ledger (wallet TEXT, time_ms INTEGER, kind TEXT, usdc REAL, perp_flow REAL)")
        db.execute("INSERT INTO ledger VALUES (?,?,?,?,?)", (W, T0, "vaultDeposit", 7.0, None)); db.commit(); db.close()
        s = Store(path)
        cols = [r[1] for r in s.db.execute("PRAGMA table_info(ledger)")]
        self.assertEqual(cols, ["wallet", "time_ms", "kind", "usdc", "perp_flow", "raw"])
        old = s.ledger(W)
        self.assertEqual((old[0].kind, old[0].usdc, old[0].raw), ("vaultDeposit", 7.0, None))   # untouched, raw simply absent
        s2 = Store(path)                                                                      # idempotent
        self.assertEqual(len([r for r in s2.db.execute("PRAGMA table_info(ledger)")]), 6)


if __name__ == "__main__":
    unittest.main()


class Concurrency(unittest.TestCase):
    def test_store_opens_in_wal_mode_and_a_reader_does_not_block_a_writer(self):
        import sqlite3 as sq
        from wallet_judge.models import Candidate
        path = os.path.join(tempfile.mkdtemp(), "c.sqlite")
        a = Store(path)
        self.assertEqual(a.db.execute("PRAGMA journal_mode").fetchone()[0], "wal")
        self.assertEqual(a.db.execute("PRAGMA busy_timeout").fetchone()[0], 30000)
        a.replace_ledger(W, [LedgerEvent(W, T0 + i, "deposit", 1.0, 1.0) for i in range(500)])
        cur = a.db.execute("SELECT time_ms FROM ledger WHERE wallet=?", (W,)); next(cur)      # reader mid-statement
        b = Store(path)
        b.db.execute("PRAGMA busy_timeout=500")                                               # fail fast if blocked
        b.put_candidate(Candidate("0x" + "b" * 40, 1, 1, status="queued"))                     # writer commits while the read is open
        self.assertEqual(len(list(cur)), 499)
        self.assertIsNotNone(b.candidate("0x" + "b" * 40))

    def test_asset_universe_write_failure_does_not_fail_the_report_run(self):
        from wallet_judge.copying.sizing import SizingConfig
        from wallet_judge.models import AssetMeta
        from wallet_judge.report import compute_reports
        store = Store(os.path.join(tempfile.mkdtemp(), "t.sqlite"))
        store.add_my_equity(T0, 3000.0)
        store.put_asset_universe = lambda *a, **k: (_ for _ in ()).throw(sq_err("database is locked"))

        class P:
            def assets(self):
                return {"BTC": AssetMeta("BTC", 4, 50, False)}
        self.assertEqual(compute_reports(store, P(), SizingConfig(), "historical", wallets=[], now_ms=T0), [])


def sq_err(msg):
    import sqlite3 as sq
    return sq.OperationalError(msg)
