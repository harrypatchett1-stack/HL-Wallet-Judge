"""SQLite cache of normalised provider data, so re-scoring needs no API calls."""
from __future__ import annotations

import json
import sqlite3
from dataclasses import asdict
from typing import Optional

from .models import Candle, Coverage, EquityPoint, Fill, FundingEvent, LedgerEvent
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
