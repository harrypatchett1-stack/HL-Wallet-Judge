"""The live source: Hyperliquid's public `trades` WebSocket feed, one subscription per coin.

Every trade carries `users: [a, b]` - the two counterparties. We never treat a sighting as a trade or
its frequency as quality: observations are aggregated per (address, coin, minute) with a count and the
available side / user-slot information, and every bucket is kept.

Coin set per run (Harry, 2026-12-06): the top 30 main-dex perps by 24h notional volume PLUS every coin
the seed wallets have traded. The exact set, its sources and the timestamp are recorded in
`stream_runs` so coverage is reproducible. Re-ranked every REFRESH_S while running; changes are logged.
"""
from __future__ import annotations

import json
import time
import uuid
from collections import defaultdict
from typing import Callable, Iterable, Optional

from ..models import Sighting
from ..store import Store
from .sources import ensure_candidate
from .ws import WebSocket, WsClosed, WsError

MINUTE = 60_000
TOP_N = 30
REFRESH_S = 6 * 3600
BACKOFF_S = (1, 2, 5, 10, 30, 60)
FLUSH_EVERY_S = 30
# Hyperliquid documents `users` as the two counterparties; which slot is taker vs maker is NOT verified,
# so slots are stored as 0/1 and only labelled with that caveat.
SLOT_NOTE = "users[0]/users[1] slot kept as given; taker/maker assignment unverified"


# ---- coin selection ----------------------------------------------------------------------------
def select_coins(post: Callable[[dict], object], seed_fill_coins: Iterable[str], top_n: int = TOP_N) -> tuple[list[str], dict, list[str]]:
    """-> (coins, {coin: [sources]}, skipped). Sources are 'top30' and/or 'seed'. Coins not in today's
    universe (main or HIP-3) are skipped and reported rather than silently dropped."""
    meta, ctxs = post({"type": "metaAndAssetCtxs"})
    vol = {a["name"]: float(c.get("dayNtlVlm") or 0) for a, c in zip(meta["universe"], ctxs)}
    live = set(vol)
    try:
        for d in post({"type": "perpDexs"}) or []:
            name = d.get("name") if isinstance(d, dict) else None
            if not name:
                continue
            m2, _ = post({"type": "metaAndAssetCtxs", "dex": name})
            live |= {a["name"] if ":" in a["name"] else f"{name}:{a['name']}" for a in m2["universe"]}
    except Exception:  # noqa: BLE001 - HIP-3 enumeration failing must not stop the main-dex stream
        pass
    sources: dict[str, list[str]] = defaultdict(list)
    for coin in sorted(vol, key=lambda c: -vol[c])[:top_n]:
        sources[coin].append("top30")
    skipped = []
    for coin in sorted(set(seed_fill_coins)):
        if coin in live:
            sources[coin].append("seed")
        else:
            skipped.append(coin)
    coins = sorted(sources)
    return coins, dict(sources), skipped


# ---- aggregation -------------------------------------------------------------------------------
class SightingBuffer:
    """(address, coin, minute) -> count + sides + slots + seed counterparties. Flushed as upserts, so
    replaying the same minute after a restart replaces the bucket instead of double counting."""

    def __init__(self, seeds: Iterable[str]):
        self.seeds = {s.lower() for s in seeds}
        self.buckets: dict[tuple[str, str, int], dict] = {}
        self.trades = 0

    def add_trade(self, t: dict) -> None:
        users = [str(u).lower() for u in (t.get("users") or []) if u]
        if len(users) != 2:
            return
        self.trades += 1
        coin, side = str(t.get("coin", "")), str(t.get("side", ""))
        minute = int(t.get("time", 0)) - int(t.get("time", 0)) % MINUTE
        for slot, addr in enumerate(users):
            other = users[1 - slot]
            b = self.buckets.setdefault((addr, coin, minute), {"count": 0, "sides": defaultdict(int),
                                                                "slots": defaultdict(int), "seed_counterparties": set()})
            b["count"] += 1
            b["sides"][side] += 1
            b["slots"][str(slot)] += 1
            if other in self.seeds:
                b["seed_counterparties"].add(other)

    def drain(self) -> list[Sighting]:
        out = []
        for (addr, coin, minute), b in self.buckets.items():
            detail = {"sides": dict(b["sides"]), "slots": dict(b["slots"]), "slot_note": SLOT_NOTE,
                      "seed_counterparties": sorted(b["seed_counterparties"])}
            out.append(Sighting(addr, "ws_trades", coin, minute, b["count"], json.dumps(detail)))
        self.buckets = {}
        return out


# ---- the run loop ------------------------------------------------------------------------------
class StreamRun:
    def __init__(self, store: Store, coins: list[str], coin_sources: dict, seeds: Iterable[str], skipped: list[str],
                 ws_factory: Callable[[], WebSocket], now: Callable[[], float] = time.time,
                 sleep: Callable[[float], None] = time.sleep, log: Callable[[str], None] = lambda m: None):
        self.store, self.coins, self.coin_sources, self.skipped = store, coins, coin_sources, skipped
        self.seeds = [s.lower() for s in seeds]
        self.ws_factory, self.now, self.sleep, self.log = ws_factory, now, sleep, log
        self.run_id = f"stream-{uuid.uuid4().hex[:10]}"
        self.started_ms = int(self.now() * 1000)
        self.buffer = SightingBuffer(self.seeds)
        self.frames = self.sightings = self.reconnects = self.malformed = 0
        self.errors: list[str] = [f"skipped (not in universe): {c}" for c in skipped]
        self._record()

    def _record(self, ended: bool = False) -> None:
        self.store.put_stream_run(self.run_id, self.started_ms, int(self.now() * 1000) if ended else None, self.coins,
                                  self.coin_sources, self.errors[-50:], self.frames, self.buffer.trades + getattr(self, "_trades_flushed", 0),
                                  self.sightings, self.reconnects)

    def flush(self) -> int:
        rows = self.buffer.drain()
        if not rows:
            return 0
        n = self.store.upsert_sightings(rows)
        now_ms = int(self.now() * 1000)
        for addr in {r.address for r in rows}:
            ensure_candidate(self.store, addr, now_ms)
        self.sightings += n
        self._trades_flushed = getattr(self, "_trades_flushed", 0) + self.buffer.trades
        self.buffer.trades = 0
        self._record()
        return n

    def _subscribe(self, ws: WebSocket) -> None:
        for c in self.coins:
            ws.send_json({"method": "subscribe", "subscription": {"type": "trades", "coin": c}})

    def _handle(self, text: str) -> None:
        try:
            msg = json.loads(text)
        except ValueError:
            self.malformed += 1
            return
        ch = msg.get("channel") if isinstance(msg, dict) else None
        if ch == "trades":
            for t in msg.get("data") or []:
                if isinstance(t, dict):
                    self.buffer.add_trade(t)
        elif ch == "error":
            self.errors.append(f"server error: {str(msg.get('data'))[:200]}")
            self.log(self.errors[-1])

    def run(self, seconds: Optional[float] = None) -> dict:
        """Runs until `seconds` elapse (None = forever). Reconnects with backoff on any WsError; never raises
        for a transport problem; flushes on a cadence and on exit."""
        deadline = None if seconds is None else self.now() + seconds
        attempt, last_flush = 0, self.now()
        ws: Optional[WebSocket] = None
        try:
            while deadline is None or self.now() < deadline:
                if ws is None:
                    try:
                        ws = self.ws_factory()
                        ws.connect()
                        self._subscribe(ws)
                        attempt = 0
                        self.log(f"connected, {len(self.coins)} subscriptions")
                    except (WsError, OSError) as e:
                        ws = None
                        wait = BACKOFF_S[min(attempt, len(BACKOFF_S) - 1)]
                        attempt += 1
                        self.errors.append(f"connect failed ({e}); retry in {wait}s")
                        self.log(self.errors[-1])
                        self.sleep(wait)
                        continue
                try:
                    text = ws.recv_text()
                    self.frames = ws.frames_in
                    if text is not None:
                        self._handle(text)
                except WsClosed as e:
                    self.errors.append(f"disconnected ({e})"); self.log(self.errors[-1])
                    ws.close(); ws = None; self.reconnects += 1
                except WsError as e:
                    self.errors.append(f"protocol error ({e}); reconnecting"); self.log(self.errors[-1])
                    self.malformed += 1
                    ws.close(); ws = None; self.reconnects += 1
                if self.now() - last_flush >= FLUSH_EVERY_S:
                    self.flush(); last_flush = self.now()
        finally:
            if ws is not None:
                ws.close()
            self.flush()
            self._record(ended=True)
        return {"run_id": self.run_id, "coins": len(self.coins), "frames": self.frames, "sightings": self.sightings,
                "reconnects": self.reconnects, "malformed": self.malformed, "errors": self.errors[-10:]}
