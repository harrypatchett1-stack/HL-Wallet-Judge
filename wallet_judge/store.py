"""SQLite cache of normalised provider data, so re-scoring needs no API calls."""
from __future__ import annotations

import json
import sqlite3
from dataclasses import asdict
from typing import Optional

from .models import (ApexInstance, Assignment, AssignmentEvent, Candle, Coverage, EquityPoint, Fill,
                     FundingEvent, LedgerEvent)
from .trades import order_fills

SCHEMA = """
CREATE TABLE IF NOT EXISTS fills (wallet TEXT, tid INTEGER, oid INTEGER, time_ms INTEGER, data TEXT,
    PRIMARY KEY (wallet, tid, oid, time_ms));
CREATE TABLE IF NOT EXISTS funding (wallet TEXT, time_ms INTEGER, coin TEXT, usdc REAL,
    PRIMARY KEY (wallet, time_ms, coin));
CREATE TABLE IF NOT EXISTS ledger (wallet TEXT, time_ms INTEGER, kind TEXT, usdc REAL, perp_flow REAL);
CREATE TABLE IF NOT EXISTS equity (wallet TEXT, time_ms INTEGER, account_value REAL, series TEXT,
    basis TEXT, PRIMARY KEY (wallet, time_ms));
CREATE TABLE IF NOT EXISTS coverage (wallet TEXT, kind TEXT, data TEXT, fetched_ms INTEGER,
    PRIMARY KEY (wallet, kind));
CREATE TABLE IF NOT EXISTS my_equity (time_ms INTEGER PRIMARY KEY, value REAL, note TEXT);
CREATE TABLE IF NOT EXISTS marks (coin TEXT, time_ms INTEGER, px REAL, source TEXT, PRIMARY KEY (coin, time_ms));
CREATE TABLE IF NOT EXISTS candles (coin TEXT, interval TEXT, open_ms INTEGER, close_ms INTEGER,
    o REAL, h REAL, l REAL, c REAL, v REAL, PRIMARY KEY (coin, interval, open_ms));
CREATE TABLE IF NOT EXISTS live_positions (wallet TEXT, coin TEXT, szi REAL, time_ms INTEGER,
    PRIMARY KEY (wallet, coin));
CREATE TABLE IF NOT EXISTS wallets (wallet TEXT PRIMARY KEY, label TEXT, added_ms INTEGER);
-- M1: Apex instances as independent traders, Wallet Finder's assignment intents, and an audit trail.
-- All additive; nothing above is altered.
CREATE TABLE IF NOT EXISTS apex_instances (id TEXT PRIMARY KEY, label TEXT, base_url TEXT, token_env TEXT,
    enabled INTEGER, added_ms INTEGER, expected_identity TEXT);
CREATE TABLE IF NOT EXISTS wallet_assignments (wallet TEXT, instance_id TEXT, state TEXT, intent_ms INTEGER,
    actor TEXT, reason TEXT, PRIMARY KEY (wallet, instance_id));
CREATE TABLE IF NOT EXISTS assignment_events (seq INTEGER PRIMARY KEY AUTOINCREMENT, time_ms INTEGER, wallet TEXT,
    instance_id TEXT, action TEXT, dry_run INTEGER, confirmed INTEGER, outcome TEXT, detail TEXT);
CREATE TABLE IF NOT EXISTS instance_snapshots (instance_id TEXT, kind TEXT, time_ms INTEGER, data TEXT,
    PRIMARY KEY (instance_id, kind));
CREATE TABLE IF NOT EXISTS report_cache (wallet TEXT PRIMARY KEY, computed_ms INTEGER, data TEXT);
"""


class Store:
    def __init__(self, path: str):
        self.db = sqlite3.connect(path)
        self.db.executescript(SCHEMA)
        self._migrate()

    def _migrate(self) -> None:
        """Additive only. Never rewrites a stored value: existing equity rows keep basis NULL, which
        `models.is_all_dex` reads as 'provenance unknown' rather than as all-dex."""
        cols = {r[1] for r in self.db.execute("PRAGMA table_info(equity)")}
        if "basis" not in cols:
            self.db.execute("ALTER TABLE equity ADD COLUMN basis TEXT")
            self.db.commit()

    def close(self):
        self.db.close()

    # writes
    def add_wallet(self, wallet: str, label: str = "", now_ms: int = 0):
        self.db.execute("INSERT OR IGNORE INTO wallets VALUES (?,?,?)", (wallet.lower(), label, now_ms))
        self.db.commit()

    def wallets(self) -> list[str]:
        return [r[0] for r in self.db.execute("SELECT wallet FROM wallets ORDER BY added_ms, wallet")]

    def put_fills(self, fills: list[Fill]):
        self.db.executemany("INSERT OR IGNORE INTO fills VALUES (?,?,?,?,?)",
                            [(f.wallet, f.tid, f.oid, f.time_ms, json.dumps(asdict(f))) for f in fills])
        self.db.commit()

    def put_funding(self, ev: list[FundingEvent]):
        self.db.executemany("INSERT OR IGNORE INTO funding VALUES (?,?,?,?)",
                            [(e.wallet, e.time_ms, e.coin, e.usdc) for e in ev])
        self.db.commit()

    def replace_ledger(self, wallet: str, ev: list[LedgerEvent]):
        self.db.execute("DELETE FROM ledger WHERE wallet=?", (wallet,))
        self.db.executemany("INSERT INTO ledger VALUES (?,?,?,?,?)",
                            [(e.wallet, e.time_ms, e.kind, e.usdc, e.perp_flow) for e in ev])
        self.db.commit()

    def put_equity(self, pts: list[EquityPoint]):
        self.db.executemany("INSERT OR REPLACE INTO equity VALUES (?,?,?,?,?)",
                            [(p.wallet, p.time_ms, p.account_value, p.series, p.basis) for p in pts])
        self.db.commit()

    def put_coverage(self, cov: Coverage, fetched_ms: int):
        self.db.execute("INSERT OR REPLACE INTO coverage VALUES (?,?,?,?)",
                        (cov.wallet, cov.kind, json.dumps(asdict(cov)), fetched_ms))
        self.db.commit()

    # reads
    def fills(self, wallet: str) -> list[Fill]:
        rows = [Fill(**json.loads(r[0])) for r in
                self.db.execute("SELECT data FROM fills WHERE wallet=? ORDER BY time_ms, tid", (wallet,))]
        return order_fills(rows)

    def funding(self, wallet: str) -> list[FundingEvent]:
        return [FundingEvent(wallet, t, c, u) for t, c, u in
                self.db.execute("SELECT time_ms, coin, usdc FROM funding WHERE wallet=? ORDER BY time_ms", (wallet,))]

    def ledger(self, wallet: str) -> list[LedgerEvent]:
        return [LedgerEvent(wallet, t, k, u, pf) for t, k, u, pf in
                self.db.execute("SELECT time_ms, kind, usdc, perp_flow FROM ledger WHERE wallet=? ORDER BY time_ms", (wallet,))]

    def equity(self, wallet: str) -> list[EquityPoint]:
        """Basis is returned exactly as stored - NULL stays None, never defaulted to all-dex."""
        return [EquityPoint(wallet, t, v, s, b) for t, v, s, b in
                self.db.execute("SELECT time_ms, account_value, series, basis FROM equity "
                                "WHERE wallet=? ORDER BY time_ms", (wallet,))]

    def coverage(self, wallet: str, kind: str) -> Optional[Coverage]:
        r = self.db.execute("SELECT data FROM coverage WHERE wallet=? AND kind=?", (wallet, kind)).fetchone()
        return Coverage(**json.loads(r[0])) if r else None

    def last_time(self, table: str, wallet: str) -> Optional[int]:
        r = self.db.execute(f"SELECT MAX(time_ms) FROM {table} WHERE wallet=?", (wallet,)).fetchone()
        return r[0]

    # Harry's own equity snapshots (manual paper equity, D4)
    def add_my_equity(self, time_ms: int, value: float, note: str = "manual"):
        self.db.execute("INSERT OR REPLACE INTO my_equity VALUES (?,?,?)", (time_ms, value, note))
        self.db.commit()

    def my_equity(self) -> list[EquityPoint]:
        return [EquityPoint("me", t, v, n) for t, v, n in
                self.db.execute("SELECT time_ms, value, note FROM my_equity ORDER BY time_ms")]

    # Mark prices used for month-end unrealised P&L: key = (coin, time the price applies at)
    def put_marks(self, rows: list[tuple[str, int, float, str]]):
        self.db.executemany("INSERT OR REPLACE INTO marks VALUES (?,?,?,?)", rows)
        self.db.commit()

    def marks(self) -> dict[tuple[str, int], float]:
        return {(c, t): px for c, t, px in self.db.execute("SELECT coin, time_ms, px FROM marks")}

    def latest_marks(self) -> dict[str, tuple[int, float]]:
        out = {}
        for c, t, px in self.db.execute("SELECT coin, time_ms, px FROM marks WHERE source='allMids' ORDER BY time_ms"):
            out[c] = (t, px)
        return out

    def put_candles(self, cs: list[Candle]):
        self.db.executemany("INSERT OR REPLACE INTO candles VALUES (?,?,?,?,?,?,?,?,?)",
                            [(c.coin, c.interval, c.open_ms, c.close_ms, c.o, c.h, c.l, c.c, c.v) for c in cs])
        self.db.commit()

    def candles(self, interval: str) -> dict[str, list[Candle]]:
        out: dict[str, list[Candle]] = {}
        for row in self.db.execute("SELECT coin, interval, open_ms, close_ms, o, h, l, c, v FROM candles "
                                   "WHERE interval=? ORDER BY coin, open_ms", (interval,)):
            out.setdefault(row[0], []).append(Candle(*row))
        return out

    def last_candle_ms(self, coin: str, interval: str):
        return self.db.execute("SELECT MAX(open_ms) FROM candles WHERE coin=? AND interval=?",
                               (coin, interval)).fetchone()[0]

    def put_live_positions(self, wallet: str, pos: dict, t: int):
        self.db.execute("DELETE FROM live_positions WHERE wallet=?", (wallet,))
        self.db.executemany("INSERT INTO live_positions VALUES (?,?,?,?)", [(wallet, c, v, t) for c, v in pos.items()])
        self.db.commit()

    def live_positions(self, wallet: str) -> dict:
        return {c: v for c, v in self.db.execute("SELECT coin, szi FROM live_positions WHERE wallet=?", (wallet,))}

    # ---- M1: Apex instances, assignments, snapshots, report cache -----------------------------------
    def put_instance(self, inst: ApexInstance):
        self.db.execute("INSERT OR REPLACE INTO apex_instances VALUES (?,?,?,?,?,?,?)",
                        (inst.id, inst.label, inst.base_url, inst.token_env, int(inst.enabled), inst.added_ms,
                         json.dumps(inst.expected_identity) if inst.expected_identity is not None else None))
        self.db.commit()

    def instances(self) -> list[ApexInstance]:
        return [self._inst(r) for r in self.db.execute(
            "SELECT id, label, base_url, token_env, enabled, added_ms, expected_identity FROM apex_instances "
            "ORDER BY added_ms, id")]

    def instance(self, instance_id: str) -> Optional[ApexInstance]:
        r = self.db.execute("SELECT id, label, base_url, token_env, enabled, added_ms, expected_identity "
                            "FROM apex_instances WHERE id=?", (instance_id,)).fetchone()
        return self._inst(r) if r else None

    @staticmethod
    def _inst(r) -> ApexInstance:
        return ApexInstance(r[0], r[1], r[2], r[3], bool(r[4]), r[5], json.loads(r[6]) if r[6] else None)

    def put_assignment(self, a: Assignment):
        self.db.execute("INSERT OR REPLACE INTO wallet_assignments VALUES (?,?,?,?,?,?)",
                        (a.wallet, a.instance_id, a.state, a.intent_ms, a.actor, a.reason))
        self.db.commit()

    def assignments(self, instance_id: Optional[str] = None, wallet: Optional[str] = None) -> list[Assignment]:
        q, args = "SELECT wallet, instance_id, state, intent_ms, actor, reason FROM wallet_assignments", []
        where = []
        if instance_id is not None:
            where.append("instance_id=?"); args.append(instance_id)
        if wallet is not None:
            where.append("wallet=?"); args.append(wallet)
        if where:
            q += " WHERE " + " AND ".join(where)
        return [Assignment(*r) for r in self.db.execute(q + " ORDER BY intent_ms, wallet", args)]

    def add_assignment_event(self, e: AssignmentEvent):
        self.db.execute("INSERT INTO assignment_events (time_ms, wallet, instance_id, action, dry_run, confirmed, "
                        "outcome, detail) VALUES (?,?,?,?,?,?,?,?)",
                        (e.time_ms, e.wallet, e.instance_id, e.action, int(e.dry_run), int(e.confirmed), e.outcome,
                         e.detail))
        self.db.commit()

    def assignment_events(self, limit: int = 200, instance_id: Optional[str] = None) -> list[AssignmentEvent]:
        q = ("SELECT time_ms, wallet, instance_id, action, dry_run, confirmed, outcome, detail FROM assignment_events"
             + (" WHERE instance_id=?" if instance_id else "") + " ORDER BY seq DESC LIMIT ?")
        args = ([instance_id] if instance_id else []) + [limit]
        return [AssignmentEvent(r[0], r[1], r[2], r[3], bool(r[4]), bool(r[5]), r[6], r[7])
                for r in self.db.execute(q, args)]

    def put_instance_snapshot(self, instance_id: str, kind: str, data: dict, t: int):
        self.db.execute("INSERT OR REPLACE INTO instance_snapshots VALUES (?,?,?,?)",
                        (instance_id, kind, t, json.dumps(data, default=str)))
        self.db.commit()

    def instance_snapshot(self, instance_id: str, kind: str) -> Optional[tuple[int, dict]]:
        r = self.db.execute("SELECT time_ms, data FROM instance_snapshots WHERE instance_id=? AND kind=?",
                            (instance_id, kind)).fetchone()
        return (r[0], json.loads(r[1])) if r else None

    def put_report_cache(self, wallet: str, report: dict, t: int):
        self.db.execute("INSERT OR REPLACE INTO report_cache VALUES (?,?,?)",
                        (wallet, t, json.dumps(report, default=str)))
        self.db.commit()

    def report_cache(self, wallet: str) -> Optional[tuple[int, dict]]:
        r = self.db.execute("SELECT computed_ms, data FROM report_cache WHERE wallet=?", (wallet,)).fetchone()
        return (r[0], json.loads(r[1])) if r else None

    def report_cache_all(self) -> dict[str, tuple[int, dict]]:
        return {w: (t, json.loads(d)) for w, t, d in
                self.db.execute("SELECT wallet, computed_ms, data FROM report_cache")}
