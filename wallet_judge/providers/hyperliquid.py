"""Hyperliquid public Info API provider (POST https://api.hyperliquid.xyz/info)."""
from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from collections import deque
from typing import Callable, Optional

from ..models import ALL_DEX, AssetMeta, Candle, Coverage, EquityPoint, Fill, FundingEvent, LedgerEvent
from ..trades import coins_starting_mid_position
from .base import DataProvider

INFO_URL = "https://api.hyperliquid.xyz/info"

# Documented limits (see project memory hl-data-feasibility.md).
WEIGHT_PER_MINUTE = 1200
FILLS_PAGE_MAX = 2000          # userFillsByTime max per response
FUNDING_PAGE_MAX = 500


def _f(x) -> float:
    return float(x) if x not in (None, "") else 0.0


class WeightLimiter:
    """Sliding-window limiter on request weight. Runs below the IP cap by `headroom`."""

    def __init__(self, per_minute: int = WEIGHT_PER_MINUTE, headroom: float = 0.8,
                 clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep):
        self.budget = per_minute * headroom
        self.window: deque[tuple[float, float]] = deque()
        self.clock, self.sleep = clock, sleep

    def _used(self, now: float) -> float:
        while self.window and now - self.window[0][0] >= 60:
            self.window.popleft()
        return sum(w for _, w in self.window)

    def acquire(self, weight: float) -> None:
        while True:
            now = self.clock()
            if self._used(now) + weight <= self.budget or not self.window:
                self.window.append((now, weight))
                return
            self.sleep(max(0.05, 60 - (now - self.window[0][0])))

    def charge_extra(self, weight: float) -> None:
        """Weight that depends on response size is charged after the fact."""
        if weight > 0:
            self.window.append((self.clock(), weight))


def _request_weight(body: dict) -> float:
    t = body.get("type")
    if t in ("clearinghouseState", "l2Book", "allMids", "exchangeStatus", "spotClearinghouseState"):
        return 2
    if t == "userRole":
        return 60
    return 20


def _extra_weight(body: dict, n_items: int) -> float:
    t = body.get("type")
    if t in ("userFills", "userFillsByTime", "userFunding", "userNonFundingLedgerUpdates",
             "historicalOrders", "userTwapSliceFills", "fundingHistory"):
        return n_items // 20
    if t == "candleSnapshot":
        return n_items // 60
    return 0


SPOT_ONLY_LEDGER = {"spotTransfer", "spotGenesis", "cStakingTransfer"}
SPOT_DEX = "spot"        # `sourceDex`/`destinationDex` value for the spot account ("" = main perp dex)
NOT_A_FLOW = {"liquidation"}


def classify_perp_flow(wallet: str, d: dict) -> Optional[float]:
    """Signed external flow into the perp account. 0.0 = no perp effect. None = can't classify."""
    t = d.get("type")
    w = wallet.lower()
    if t in SPOT_ONLY_LEDGER or t in NOT_A_FLOW:
        return 0.0
    if t == "send":
        # Generalised transfer. `sourceDex`/`destinationDex` say which ledger each leg sits on:
        # "" = the main perp dex, "spot" = the spot account, anything else = a HIP-3 perp dex.
        # The measured equity (`portfolio`) is the sum of ALL perp dexes, so a leg on the spot side
        # moves nothing there - the same reason `spotTransfer` is 0.0. Perp margin is USDC-only, so a
        # non-USDC send that claims to touch a perp dex is not understood and stays unclassified.
        dest, src = str(d.get("destination", "")).lower(), str(d.get("user", "")).lower()
        src_dex, dst_dex = str(d.get("sourceDex", "")), str(d.get("destinationDex", ""))
        if src_dex == SPOT_DEX and dst_dex == SPOT_DEX:
            return 0.0
        val = d.get("usdcValue", d.get("amount"))
        if val is None or d.get("token", "USDC") != "USDC":
            return None
        if dest == src:
            # Self-send between this wallet's own accounts (Harry's approved boundary rule, 2026-12-06):
            # the measured account is every perp dex, so only crossing the spot boundary is a flow.
            # perp -> spot = out, spot -> perp = in, perp -> perp (HIP-3 included) = internal.
            left_perp, entered_perp = src_dex != SPOT_DEX, dst_dex != SPOT_DEX
            if left_perp == entered_perp:
                return 0.0
            return abs(_f(val)) if entered_perp else -abs(_f(val))
        if dest == w:
            return abs(_f(val))
        if src == w:
            return -abs(_f(val))
        return None
    if "usdc" not in d:
        return None
    amt = abs(_f(d["usdc"]))
    if t == "deposit":
        return amt
    if t == "withdraw":
        return -amt
    if t == "accountClassTransfer":
        return amt if d.get("toPerp") else -amt
    if t in ("internalTransfer", "subAccountTransfer"):
        dest, src = str(d.get("destination", "")).lower(), str(d.get("user", "")).lower()
        if dest == w and src != w:
            return amt
        if src == w and dest != w:
            return -amt
        return None
    return None                       # vault flows and anything new: not guessed


class HyperliquidProvider(DataProvider):
    name = "hyperliquid"

    def __init__(self, url: str = INFO_URL, limiter: Optional[WeightLimiter] = None,
                 transport: Optional[Callable[[dict], object]] = None, max_retries: int = 5):
        self.url = url
        self.limiter = limiter or WeightLimiter()
        self.transport = transport or self._http
        self.max_retries = max_retries

    # ---- transport -------------------------------------------------------
    def _http(self, body: dict):
        req = urllib.request.Request(self.url, data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read())

    def post(self, body: dict):
        delay = 2.0
        for attempt in range(self.max_retries + 1):
            self.limiter.acquire(_request_weight(body))
            try:
                data = self.transport(body)
            except urllib.error.HTTPError as e:
                if e.code == 429 and attempt < self.max_retries:
                    time.sleep(delay)
                    delay *= 2
                    continue
                raise
            if isinstance(data, list):
                self.limiter.charge_extra(_extra_weight(body, len(data)))
            return data
        raise RuntimeError("unreachable")

    # ---- paging helper ---------------------------------------------------
    def _page_by_time(self, body: dict, start_ms: int, end_ms: Optional[int], page_max: int,
                      key: Callable[[dict], object]) -> list[dict]:
        out: dict[object, dict] = {}
        cursor = start_ms
        while True:
            req = dict(body, startTime=cursor)
            if end_ms is not None:
                req["endTime"] = end_ms
            batch = self.post(req) or []
            new = 0
            for row in batch:
                k = key(row)
                if k not in out:
                    out[k] = row
                    new += 1
            if len(batch) < page_max or new == 0:
                break
            last = max(int(r["time"]) for r in batch)
            # Re-request from the same ms (deduped) unless the page was entirely one ms.
            cursor = last if last > cursor else last + 1
        return sorted(out.values(), key=lambda r: int(r["time"]))

    # ---- DataProvider ----------------------------------------------------
    @staticmethod
    def _fill(wallet, r) -> Fill:
        return Fill(wallet=wallet, time_ms=int(r["time"]), coin=r["coin"], side=r["side"],
                    px=_f(r["px"]), sz=_f(r["sz"]), dir=r.get("dir", ""),
                    start_position=_f(r.get("startPosition")), closed_pnl=_f(r.get("closedPnl")),
                    fee=_f(r.get("fee")), builder_fee=_f(r.get("builderFee")),
                    oid=int(r.get("oid", 0)), tid=int(r.get("tid", 0)),
                    liquidation=bool(r.get("liquidation")))

    def fills_page(self, wallet, start_ms, end_ms, page_max=FILLS_PAGE_MAX):
        """ONE userFillsByTime page: (parsed fills ascending, raw row count). Raises on failure so the collector
        can stop and resume later; the raw count tells it whether the page was full."""
        rows = self.post({"type": "userFillsByTime", "user": wallet, "aggregateByTime": False,
                          "startTime": int(start_ms), "endTime": int(end_ms)}) or []
        seen, out = set(), []
        for r in rows:
            k = (r.get("tid"), r.get("hash"), r.get("oid"))
            if k not in seen:
                seen.add(k); out.append(self._fill(wallet, r))
        return sorted(out, key=lambda f: f.time_ms), len(rows)

    def fills(self, wallet, start_ms=0, end_ms=None):
        rows = self._page_by_time({"type": "userFillsByTime", "user": wallet, "aggregateByTime": False},
                                  start_ms, end_ms, FILLS_PAGE_MAX, key=lambda r: (r.get("tid"), r.get("hash"), r.get("oid")))
        fills = [self._fill(wallet, r) for r in rows]
        cov = Coverage(wallet, "fills", fills[0].time_ms if fills else None,
                       fills[-1].time_ms if fills else None, len(fills), truncated=False)
        # Live run (2026-12-06): paging userFillsByTime from 0 returned up to ~49k fills, so the documented
        # 10k cap is NOT used as a truncation signal. The real signal: a coin whose earliest returned fill
        # already starts from a non-zero position means older fills exist that we didn't get.
        if start_ms == 0 and fills:
            mid = coins_starting_mid_position(fills)
            if mid:
                cov.truncated = True
                cov.notes.append(f"history starts mid-position in {len(mid)} coin(s) "
                                 f"({', '.join(mid[:8])}{'…' if len(mid) > 8 else ''}): earlier fills not returned")
        return fills, cov

    def funding(self, wallet, start_ms=0, end_ms=None):
        rows = self._page_by_time({"type": "userFunding", "user": wallet}, start_ms, end_ms,
                                  FUNDING_PAGE_MAX, key=lambda r: (r["time"], r["delta"].get("coin")))
        ev = [FundingEvent(wallet, int(r["time"]), r["delta"].get("coin", ""), _f(r["delta"].get("usdc")))
              for r in rows if r.get("delta", {}).get("type") == "funding"]
        return ev, Coverage(wallet, "funding", ev[0].time_ms if ev else None,
                            ev[-1].time_ms if ev else None, len(ev), truncated=False)

    def ledger(self, wallet, start_ms=0, end_ms=None):
        rows = self._page_by_time({"type": "userNonFundingLedgerUpdates", "user": wallet}, start_ms, end_ms,
                                  FUNDING_PAGE_MAX, key=lambda r: (r["time"], r.get("hash")))
        ev = []
        for r in rows:
            delta = r.get("delta")
            # Raw payload kept verbatim (evidence preservation, 2026-12-08) from the same response - no extra
            # request. Parsing below tolerates a missing or non-object delta: such an event is stored with
            # type "unknown", no amount and no classification, never dropped.
            raw = json.dumps(delta, sort_keys=True, separators=(",", ":"), default=str) if delta is not None else None
            d = delta if isinstance(delta, dict) else {}
            usdc = d.get("usdc", d.get("usdcValue"))
            try:
                amt = _f(usdc) if usdc is not None else None
                flow = classify_perp_flow(wallet, d) if d else None
            except (TypeError, ValueError, AttributeError):
                amt, flow = None, None                      # malformed amount: keep the event and its raw payload, classify nothing
            ev.append(LedgerEvent(wallet, int(r["time"]), str(d.get("type", "unknown")), amt, flow, raw))
        return ev, Coverage(wallet, "ledger", ev[0].time_ms if ev else None,
                            ev[-1].time_ms if ev else None, len(ev), truncated=False)

    def equity_history(self, wallet):
        data = self.post({"type": "portfolio", "user": wallet}) or []
        pts: dict[int, EquityPoint] = {}
        # Perp-only series, to match perp-only P&L. Finer series win on equal timestamps.
        for series in ("perpAllTime", "perpMonth", "perpWeek", "perpDay"):
            for name, payload in data:
                if name != series:
                    continue
                for t, v in payload.get("accountValueHistory", []):
                    pts[int(t)] = EquityPoint(wallet, int(t), _f(v), series, basis=ALL_DEX)
        out = sorted(pts.values(), key=lambda p: p.time_ms)
        cov = Coverage(wallet, "equity", out[0].time_ms if out else None,
                       out[-1].time_ms if out else None, len(out), truncated=False,
                       notes=["Account value includes deposits/withdrawals; sampled, not continuous."])
        return out, cov

    def current_equity(self, wallet):
        """Perp account value summed over every perp dex, to match the `portfolio` series.

        `clearinghouseState` without a `dex` returns the MAIN dex only. The `portfolio` history is the
        sum across all perp dexes, so a main-dex-only snapshot pooled with it understates equity by
        whatever sits on HIP-3 dexes (observed live: 9.9M main vs 27.9M all-dex). Both feed V_start,
        so they have to be the same quantity.
        """
        st = self.post({"type": "clearinghouseState", "user": wallet})
        total = _f(st["marginSummary"]["accountValue"])
        for dex in self.perp_dexes():
            if not dex:
                continue
            try:
                other = self.post({"type": "clearinghouseState", "user": wallet, "dex": dex}) or {}
            except Exception:  # noqa: BLE001 - one dex failing must not silently shrink the total
                raise
            total += _f(other.get("marginSummary", {}).get("accountValue"))
        return EquityPoint(wallet, int(st.get("time", time.time() * 1000)), total, "snapshot", basis=ALL_DEX)

    def perp_dexes(self) -> list[str]:
        """'' = the main perp dex; others are HIP-3 builder-deployed dexes (coins like 'xyz:SILVER')."""
        try:
            rows = self.post({"type": "perpDexs"}) or []
        except Exception:  # noqa: BLE001
            return [""]
        return [""] + [r["name"] for r in rows if isinstance(r, dict) and r.get("name")]

    def assets(self):
        out = {}
        for dex in self.perp_dexes():
            try:
                meta = self.post({"type": "meta", "dex": dex} if dex else {"type": "meta"})
            except Exception:  # noqa: BLE001 - one dex failing must not hide the others
                continue
            for a in meta.get("universe", []):
                name = a["name"] if (not dex or ":" in a["name"]) else f"{dex}:{a['name']}"
                out[name] = AssetMeta(name, int(a.get("szDecimals", 0)), int(a.get("maxLeverage", 1)),
                                      bool(a.get("isDelisted", False)))
        return out

    def candles(self, coin, interval, start_ms, end_ms):
        """Note: Hyperliquid serves only the most recent 5000 candles per coin and interval."""
        rows = self.post({"type": "candleSnapshot",
                          "req": {"coin": coin, "interval": interval, "startTime": start_ms, "endTime": end_ms}}) or []
        return [Candle(coin, interval, int(r["t"]), int(r["T"]), _f(r["o"]), _f(r["h"]), _f(r["l"]),
                       _f(r["c"]), _f(r.get("v"))) for r in rows]

    def mids(self):
        out = {}
        for dex in self.perp_dexes():
            try:
                rows = self.post({"type": "allMids", "dex": dex} if dex else {"type": "allMids"}) or {}
            except Exception:  # noqa: BLE001
                continue
            for k, v in rows.items():
                out[k if (not dex or ":" in k) else f"{dex}:{k}"] = _f(v)
        return out

    def open_positions(self, wallet):
        """Live signed position size per coin, across the main dex and HIP-3 dexes."""
        out = {}
        for dex in self.perp_dexes():
            body = {"type": "clearinghouseState", "user": wallet}
            if dex:
                body["dex"] = dex
            try:
                st = self.post(body) or {}
            except Exception:  # noqa: BLE001
                continue
            for ap in st.get("assetPositions", []):
                p = ap.get("position", {})
                coin = p.get("coin", "")
                if dex and ":" not in coin:
                    coin = f"{dex}:{coin}"
                if _f(p.get("szi")):
                    out[coin] = _f(p.get("szi"))
        return out
