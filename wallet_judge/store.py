"""SQLite cache of normalised provider data, so re-scoring needs no API calls."""
from __future__ import annotations

import json
import sqlite3
from dataclasses import asdict
from typing import Optional

from .models import (ApexInstance, Assignment, AssignmentEvent, Candidate, CandidateEvent, Candle, Coverage,
                     EquityPoint, Fill, FundingEvent, LedgerEvent, Sighting, VaultLink)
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
-- M2 discovery: candidates from activity, every sighting kept, evidence, and run accounting. Additive.
CREATE TABLE IF NOT EXISTS candidates (address TEXT PRIMARY KEY, first_seen_ms INTEGER, last_seen_ms INTEGER,
    status TEXT, evidence_level TEXT, profile TEXT, priority REAL, priority_reasons TEXT, next_due_ms INTEGER,
    attempts INTEGER, last_error TEXT, screen_rule TEXT, decision TEXT, decision_note TEXT, decision_ms INTEGER);
CREATE TABLE IF NOT EXISTS sightings (address TEXT, source TEXT, coin TEXT, minute_ms INTEGER, count INTEGER,
    detail TEXT, PRIMARY KEY (address, source, coin, minute_ms));
CREATE INDEX IF NOT EXISTS sightings_addr ON sightings (address, minute_ms);
CREATE TABLE IF NOT EXISTS candidate_events (seq INTEGER PRIMARY KEY AUTOINCREMENT, time_ms INTEGER, address TEXT,
    kind TEXT, from_value TEXT, to_value TEXT, actor TEXT, detail TEXT);
CREATE TABLE IF NOT EXISTS tier1_evidence (address TEXT PRIMARY KEY, fetched_ms INTEGER, payload TEXT, metrics TEXT,
    api_weight REAL);
CREATE TABLE IF NOT EXISTS tier2_metrics (address TEXT PRIMARY KEY, computed_ms INTEGER, metrics TEXT);
CREATE TABLE IF NOT EXISTS run_log (run_id TEXT PRIMARY KEY, kind TEXT, started_ms INTEGER, ended_ms INTEGER,
    items INTEGER, failures INTEGER, api_weight REAL, backlog INTEGER, cap_hit INTEGER, detail TEXT);
CREATE TABLE IF NOT EXISTS stream_runs (run_id TEXT PRIMARY KEY, started_ms INTEGER, ended_ms INTEGER, coins TEXT,
    coin_sources TEXT, errors TEXT, frames INTEGER, trades INTEGER, sightings INTEGER, reconnects INTEGER);
-- Vault entities: observed vault<->leader relationships with provenance (additive, 2026-12-06).
CREATE TABLE IF NOT EXISTS vault_links (vault_address TEXT, leader_address TEXT, relationship TEXT, parent_address TEXT,
    child_addresses TEXT, name TEXT, created_ms INTEGER, tvl REAL, is_closed INTEGER, followers INTEGER,
    leader_fraction REAL, leader_commission REAL, source TEXT, observed_ms INTEGER,
    PRIMARY KEY (vault_address, leader_address, source));
-- Wallet Manager (additive, 2026-12-08): the perp universe captured during the existing daily ingest so
-- copyability can be recomputed offline, and the per-(wallet, equity) copy-fit results.
CREATE TABLE IF NOT EXISTS asset_universe (coin TEXT PRIMARY KEY, sz_decimals INTEGER, max_leverage INTEGER,
    delisted INTEGER, fetched_ms INTEGER);
CREATE TABLE IF NOT EXISTS copy_fit_cache (wallet TEXT, equity_value REAL, window_days INTEGER, computed_ms INTEGER,
    data TEXT, PRIMARY KEY (wallet, equity_value, window_days));
-- Queue-order rollout (additive, 2026-12-08): which legacy wallets were opted into the banded order, and the exact
-- priority/reasons they had before, so the one-time re-prioritisation is auditable and reversible.
CREATE TABLE IF NOT EXISTS priority_optin (address TEXT PRIMARY KEY, run_id TEXT, time_ms INTEGER);
-- Fill coverage (additive, 2026-12-08): the merged, disjoint time ranges each wallet's fills have been queried and
-- answered for, plus truncation events the collector could not page past.
CREATE TABLE IF NOT EXISTS fill_coverage (wallet TEXT, start_ms INTEGER, end_ms INTEGER, PRIMARY KEY (wallet, start_ms));
CREATE TABLE IF NOT EXISTS fill_coverage_events (wallet TEXT, time_ms INTEGER, kind TEXT, detail TEXT,
    PRIMARY KEY (wallet, time_ms, kind));
-- Window probe (additive, 2026-12-09): one userFillsByTime page from t=0 per screened candidate, BEFORE a Tier-2 slot
-- is spent, recording how old the exchange's oldest available perp fill is. Ordering input only.
CREATE TABLE IF NOT EXISTS fill_probes (address TEXT PRIMARY KEY, probed_ms INTEGER, first_available_ms INTEGER,
    page_rows INTEGER, perp_rows INTEGER, page_span_ms INTEGER, api_weight REAL);
CREATE TABLE IF NOT EXISTS priority_audit (run_id TEXT, address TEXT, old_priority REAL, old_reasons TEXT,
    new_priority REAL, new_reasons TEXT, time_ms INTEGER, PRIMARY KEY (run_id, address));
"""


class Store:
    def __init__(self, path: str):
        self.db = sqlite3.connect(path)
        # WAL (2026-12-08): the web app, the daily ingest and the pipeline are separate processes on one file; in rollback
        # mode a long read blocks a writer's commit (observed: a Tier-2 evaluation failed with 'database is locked' while a
        # report was being read). WAL lets readers and the single writer proceed; 30s busy timeout covers the rest.
        try:
            self.db.execute("PRAGMA journal_mode=WAL")
        except sqlite3.DatabaseError:
            pass                                   # read-only or locked file: keep going in the existing mode
        self.db.execute("PRAGMA busy_timeout=30000")
        self.db.executescript(SCHEMA)
        self._migrate()

    def _migrate(self) -> None:
        """Additive only. Never rewrites a stored value: existing equity rows keep basis NULL, which
        `models.is_all_dex` reads as 'provenance unknown' rather than as all-dex."""
        cols = {r[1] for r in self.db.execute("PRAGMA table_info(equity)")}
        if "basis" not in cols:
            self.db.execute("ALTER TABLE equity ADD COLUMN basis TEXT")
            self.db.commit()
        ccols = {r[1] for r in self.db.execute("PRAGMA table_info(candidates)")}
        if "roles" not in ccols:
            self.db.execute("ALTER TABLE candidates ADD COLUMN roles TEXT DEFAULT ''")
            self.db.commit()
        lcols = {r[1] for r in self.db.execute("PRAGMA table_info(ledger)")}
        if "raw" not in lcols:
            # Evidence preservation (Harry, 2026-12-08): the raw `delta` of every ledger event. Existing rows keep
            # NULL until the next ingest re-fetches that wallet's ledger (which it already does in full each run).
            self.db.execute("ALTER TABLE ledger ADD COLUMN raw TEXT")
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
        self.db.executemany("INSERT INTO ledger (wallet, time_ms, kind, usdc, perp_flow, raw) VALUES (?,?,?,?,?,?)",
                            [(e.wallet, e.time_ms, e.kind, e.usdc, e.perp_flow, e.raw) for e in ev])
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

    def fills_since(self, wallet: str, since_ms: int) -> list[Fill]:
        """Fills at or after since_ms only (the copy-fit window); same ordering rules as fills()."""
        rows = [Fill(**json.loads(r[0])) for r in
                self.db.execute("SELECT data FROM fills WHERE wallet=? AND time_ms>=? ORDER BY time_ms, tid", (wallet, since_ms))]
        return order_fills(rows)

    def funding(self, wallet: str) -> list[FundingEvent]:
        return [FundingEvent(wallet, t, c, u) for t, c, u in
                self.db.execute("SELECT time_ms, coin, usdc FROM funding WHERE wallet=? ORDER BY time_ms", (wallet,))]

    def ledger(self, wallet: str) -> list[LedgerEvent]:
        return [LedgerEvent(wallet, t, k, u, pf, raw) for t, k, u, pf, raw in
                self.db.execute("SELECT time_ms, kind, usdc, perp_flow, raw FROM ledger WHERE wallet=? ORDER BY time_ms", (wallet,))]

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

    # ---- M2 discovery ------------------------------------------------------------------------------
    _CAND_COLS = ("address, first_seen_ms, last_seen_ms, status, evidence_level, profile, priority, priority_reasons, "
                  "next_due_ms, attempts, last_error, screen_rule, decision, decision_note, decision_ms, roles")

    def put_candidate(self, c: Candidate):
        self.db.execute(f"INSERT OR REPLACE INTO candidates ({self._CAND_COLS}) VALUES ({','.join('?' * 16)})",
                        (c.address, c.first_seen_ms, c.last_seen_ms, c.status, c.evidence_level, c.profile, c.priority,
                         c.priority_reasons, c.next_due_ms, c.attempts, c.last_error, c.screen_rule, c.decision,
                         c.decision_note, c.decision_ms, c.roles))
        self.db.commit()

    def candidate(self, address: str) -> Optional[Candidate]:
        r = self.db.execute(f"SELECT {self._CAND_COLS} FROM candidates WHERE address=?", (address.lower(),)).fetchone()
        return Candidate(*[x if x is not None else "" for x in r]) if r else None

    def candidates(self, status: Optional[str] = None, decision: Optional[str] = None,
                   order: str = "priority DESC, last_seen_ms DESC", limit: int = 100000) -> list[Candidate]:
        where, args = [], []
        if status:
            where.append("status=?"); args.append(status)
        if decision:
            where.append("decision=?"); args.append(decision)
        q = f"SELECT {self._CAND_COLS} FROM candidates" + (" WHERE " + " AND ".join(where) if where else "")
        return [Candidate(*[x if x is not None else "" for x in r])
                for r in self.db.execute(q + f" ORDER BY {order} LIMIT ?", args + [limit])]

    def upsert_sightings(self, rows: list[Sighting]) -> int:
        """Idempotent per (address, source, coin, minute): re-ingesting the same minute REPLACES the bucket
        rather than double counting, so a stream restart over an overlap cannot inflate counts."""
        self.db.executemany("INSERT OR REPLACE INTO sightings VALUES (?,?,?,?,?,?)",
                            [(x.address, x.source, x.coin, x.minute_ms, x.count, x.detail) for x in rows])
        self.db.commit()
        return len(rows)

    def sightings(self, address: str, limit: int = 5000) -> list[Sighting]:
        return [Sighting(*r) for r in self.db.execute(
            "SELECT address, source, coin, minute_ms, count, detail FROM sightings WHERE address=? "
            "ORDER BY minute_ms DESC LIMIT ?", (address.lower(), limit))]

    def sighting_summary(self, address: str) -> dict:
        r = self.db.execute("SELECT COUNT(*), COALESCE(SUM(count),0), COUNT(DISTINCT coin), MIN(minute_ms), MAX(minute_ms), "
                            "COUNT(DISTINCT minute_ms / 86400000), MAX(count), GROUP_CONCAT(DISTINCT source) "
                            "FROM sightings WHERE address=?", (address.lower(),)).fetchone()
        return {"buckets": r[0], "total_count": r[1], "distinct_coins": r[2], "first_ms": r[3], "last_ms": r[4],
                "distinct_days": r[5], "peak_per_minute": r[6], "sources": sorted((r[7] or "").split(",")) if r[7] else []}

    def add_candidate_event(self, e: CandidateEvent):
        self.db.execute("INSERT INTO candidate_events (time_ms, address, kind, from_value, to_value, actor, detail) "
                        "VALUES (?,?,?,?,?,?,?)", (e.time_ms, e.address, e.kind, e.from_value, e.to_value, e.actor, e.detail))
        self.db.commit()

    def candidate_events(self, address: Optional[str] = None, limit: int = 200) -> list[CandidateEvent]:
        q = "SELECT time_ms, address, kind, from_value, to_value, actor, detail FROM candidate_events"
        args: list = []
        if address:
            q += " WHERE address=?"; args.append(address.lower())
        return [CandidateEvent(*r) for r in self.db.execute(q + " ORDER BY seq DESC LIMIT ?", args + [limit])]

    def put_tier1(self, address: str, payload: dict, metrics: dict, api_weight: float, t: int):
        self.db.execute("INSERT OR REPLACE INTO tier1_evidence VALUES (?,?,?,?,?)",
                        (address, t, json.dumps(payload, default=str), json.dumps(metrics, default=str), api_weight))
        self.db.commit()

    def tier1(self, address: str) -> Optional[dict]:
        r = self.db.execute("SELECT fetched_ms, metrics, api_weight FROM tier1_evidence WHERE address=?", (address.lower(),)).fetchone()
        return {"fetched_ms": r[0], "metrics": json.loads(r[1]), "api_weight": r[2]} if r else None

    def put_tier2(self, address: str, metrics: dict, t: int):
        self.db.execute("INSERT OR REPLACE INTO tier2_metrics VALUES (?,?,?)", (address, t, json.dumps(metrics, default=str)))
        self.db.commit()

    def tier2(self, address: str) -> Optional[dict]:
        r = self.db.execute("SELECT computed_ms, metrics FROM tier2_metrics WHERE address=?", (address.lower(),)).fetchone()
        return {"computed_ms": r[0], "metrics": json.loads(r[1])} if r else None

    def put_run(self, run_id: str, kind: str, started_ms: int, ended_ms: Optional[int], items: int, failures: int,
                api_weight: float, backlog: int, cap_hit: bool, detail: dict):
        self.db.execute("INSERT OR REPLACE INTO run_log VALUES (?,?,?,?,?,?,?,?,?,?)",
                        (run_id, kind, started_ms, ended_ms, items, failures, api_weight, backlog, int(cap_hit),
                         json.dumps(detail, default=str)))
        self.db.commit()

    def runs(self, kind: Optional[str] = None, limit: int = 50) -> list[dict]:
        q = "SELECT run_id, kind, started_ms, ended_ms, items, failures, api_weight, backlog, cap_hit, detail FROM run_log"
        args: list = []
        if kind:
            q += " WHERE kind=?"; args.append(kind)
        return [{"run_id": r[0], "kind": r[1], "started_ms": r[2], "ended_ms": r[3], "items": r[4], "failures": r[5],
                 "api_weight": r[6], "backlog": r[7], "cap_hit": bool(r[8]), "detail": json.loads(r[9] or "{}")}
                for r in self.db.execute(q + " ORDER BY started_ms DESC LIMIT ?", args + [limit])]

    def put_stream_run(self, run_id: str, started_ms: int, ended_ms: Optional[int], coins: list[str], coin_sources: dict,
                       errors: list, frames: int, trades: int, sightings: int, reconnects: int):
        self.db.execute("INSERT OR REPLACE INTO stream_runs VALUES (?,?,?,?,?,?,?,?,?,?)",
                        (run_id, started_ms, ended_ms, json.dumps(coins), json.dumps(coin_sources), json.dumps(errors),
                         frames, trades, sightings, reconnects))
        self.db.commit()

    def stream_runs(self, limit: int = 20) -> list[dict]:
        return [{"run_id": r[0], "started_ms": r[1], "ended_ms": r[2], "coins": json.loads(r[3]), "coin_sources": json.loads(r[4]),
                 "errors": json.loads(r[5]), "frames": r[6], "trades": r[7], "sightings": r[8], "reconnects": r[9]}
                for r in self.db.execute("SELECT * FROM stream_runs ORDER BY started_ms DESC LIMIT ?", (limit,))]

    def day_counts(self, kind: str, day_start_ms: int) -> tuple[int, float]:
        """Items processed and API weight charged by runs of `kind` since day_start_ms - the cap accounting."""
        r = self.db.execute("SELECT COALESCE(SUM(items),0), COALESCE(SUM(api_weight),0) FROM run_log WHERE kind=? AND started_ms>=?",
                            (kind, day_start_ms)).fetchone()
        return int(r[0]), float(r[1])

    # ---- vault entities ------------------------------------------------------------------------------
    def put_vault_link(self, v: VaultLink):
        self.db.execute("INSERT OR REPLACE INTO vault_links VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (v.vault_address, v.leader_address, v.relationship, v.parent_address, v.child_addresses, v.name,
                         v.created_ms, v.tvl, int(v.is_closed), v.followers, v.leader_fraction, v.leader_commission,
                         v.source, v.observed_ms))
        self.db.commit()

    def vault_links(self, address: str) -> list[VaultLink]:
        """Every relationship this address takes part in, as vault OR as leader."""
        a = address.lower()
        return [VaultLink(r[0], r[1], r[2], r[3], r[4], r[5], r[6], r[7], bool(r[8]), r[9], r[10], r[11], r[12], r[13])
                for r in self.db.execute("SELECT * FROM vault_links WHERE vault_address=? OR leader_address=? "
                                         "ORDER BY observed_ms DESC", (a, a))]

    # ---- Wallet Manager ------------------------------------------------------------------------------
    def put_asset_universe(self, assets: dict, t: int):
        """Snapshot of the perp universe as fetched by the daily ingest. Replaces the previous snapshot of
        the same coin (it is a cache of live metadata, not a historical record)."""
        self.db.executemany("INSERT OR REPLACE INTO asset_universe VALUES (?,?,?,?,?)",
                            [(a.coin, a.sz_decimals, a.max_leverage, int(a.delisted), t) for a in assets.values()])
        self.db.commit()

    def asset_universe(self) -> tuple[Optional[int], dict]:
        from .models import AssetMeta
        rows = self.db.execute("SELECT coin, sz_decimals, max_leverage, delisted, fetched_ms FROM asset_universe").fetchall()
        if not rows:
            return None, {}
        return max(r[4] for r in rows), {r[0]: AssetMeta(r[0], r[1], r[2], bool(r[3])) for r in rows}

    def put_copy_fit(self, wallet: str, equity_value: float, window_days: int, data: dict, t: int):
        self.db.execute("INSERT OR REPLACE INTO copy_fit_cache VALUES (?,?,?,?,?)",
                        (wallet, float(equity_value), int(window_days), t, json.dumps(data, default=str)))
        self.db.commit()

    def copy_fit(self, wallet: str, equity_value: float, window_days: int) -> Optional[tuple[int, dict]]:
        r = self.db.execute("SELECT computed_ms, data FROM copy_fit_cache WHERE wallet=? AND equity_value=? AND window_days=?",
                            (wallet, float(equity_value), int(window_days))).fetchone()
        return (r[0], json.loads(r[1])) if r else None

    # ---- window probes ------------------------------------------------------------------------------------
    def put_probe(self, address: str, probe: dict, t: int):
        self.db.execute("INSERT OR REPLACE INTO fill_probes VALUES (?,?,?,?,?,?,?)",
                        (address, t, probe.get("first_available_ms"), probe.get("page_rows"), probe.get("perp_rows"),
                         probe.get("page_span_ms"), probe.get("api_weight")))
        self.db.commit()

    def probe(self, address: str) -> Optional[dict]:
        r = self.db.execute("SELECT probed_ms, first_available_ms, page_rows, perp_rows, page_span_ms, api_weight FROM fill_probes WHERE address=?",
                            (address,)).fetchone()
        return None if not r else {"probed_ms": r[0], "first_available_ms": r[1], "page_rows": r[2], "perp_rows": r[3],
                                   "page_span_ms": r[4], "api_weight": r[5]}

    def probes(self) -> dict:
        return {r[0]: {"probed_ms": r[1], "first_available_ms": r[2], "page_rows": r[3], "perp_rows": r[4], "page_span_ms": r[5]}
                for r in self.db.execute("SELECT address, probed_ms, first_available_ms, page_rows, perp_rows, page_span_ms FROM fill_probes")}

    # ---- fill coverage intervals -----------------------------------------------------------------------
    def fill_intervals(self, wallet: str) -> list:
        return [[a, b] for a, b in self.db.execute("SELECT start_ms, end_ms FROM fill_coverage WHERE wallet=? ORDER BY start_ms", (wallet,))]

    def add_fill_interval(self, wallet: str, start_ms: int, end_ms: int):
        """Merge [start_ms, end_ms] into the wallet's intervals, in one transaction."""
        from .fillcov import merge
        iv = merge(self.fill_intervals(wallet) + [[start_ms, end_ms]])
        with self.db:
            self.db.execute("DELETE FROM fill_coverage WHERE wallet=?", (wallet,))
            self.db.executemany("INSERT INTO fill_coverage VALUES (?,?,?)", [(wallet, a, b) for a, b in iv])

    def add_fill_coverage_event(self, wallet: str, time_ms: int, kind: str, detail: str):
        self.db.execute("INSERT OR IGNORE INTO fill_coverage_events VALUES (?,?,?,?)", (wallet, time_ms, kind, detail))
        self.db.commit()

    def fill_coverage_events(self, wallet: str) -> list:
        return [{"time_ms": t, "kind": k, "detail": d} for t, k, d in
                self.db.execute("SELECT time_ms, kind, detail FROM fill_coverage_events WHERE wallet=? ORDER BY time_ms", (wallet,))]

    # ---- queue-order rollout (opt-in + audit) -------------------------------------------------------
    def optin_addresses(self) -> set:
        return {r[0] for r in self.db.execute("SELECT address FROM priority_optin")}

    def set_priority_audited(self, run_id: str, address: str, old_priority: float, old_reasons: str,
                             new_priority: float, new_reasons: str, t: int):
        """Writes ONLY candidates.priority / priority_reasons, keeps the old pair in priority_audit, opts the address in."""
        self.db.execute("INSERT OR REPLACE INTO priority_audit VALUES (?,?,?,?,?,?,?)",
                        (run_id, address, old_priority, old_reasons, new_priority, new_reasons, t))
        self.db.execute("INSERT OR REPLACE INTO priority_optin VALUES (?,?,?)", (address, run_id, t))
        self.db.execute("UPDATE candidates SET priority=?, priority_reasons=? WHERE address=?", (new_priority, new_reasons, address))

    def priority_audit(self, run_id: str) -> list[tuple]:
        return self.db.execute("SELECT address, old_priority, old_reasons, new_priority, new_reasons FROM priority_audit WHERE run_id=? ORDER BY address",
                               (run_id,)).fetchall()

    def revert_priority(self, run_id: str, address: str, old_priority: float, old_reasons: str):
        self.db.execute("UPDATE candidates SET priority=?, priority_reasons=? WHERE address=?", (old_priority, old_reasons, address))
        self.db.execute("DELETE FROM priority_optin WHERE address=? AND run_id=?", (address, run_id))

    def vault_addresses(self) -> set:
        return {r[0] for r in self.db.execute("SELECT DISTINCT vault_address FROM vault_links")}

    def leader_addresses(self) -> set:
        return {r[0] for r in self.db.execute("SELECT DISTINCT leader_address FROM vault_links")}
