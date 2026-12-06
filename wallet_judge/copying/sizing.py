"""Copy sizing. Default (v1): same percentage of equity as the source wallet used.

Rules from Harry:
- pct = source trade notional / source equity at the time of the trade
- copy notional = pct x my equity at the time the copy would be placed (latest available)
- copy notional < minimum ($10) => NOT copyable. Never rounded up.
- If source equity can't be established reliably, flag it. Never substitute an assumed value.
"""
from __future__ import annotations

import bisect
from abc import ABC, abstractmethod
from dataclasses import asdict, dataclass
from typing import Callable, Optional, Sequence

from ..models import is_all_dex, AssetMeta, EquityPoint, LedgerEvent
from ..trades import Order

HOUR_MS = 3_600_000


@dataclass
class SizingConfig:
    min_trade_usd: float = 10.0
    method: str = "same_pct_equity"
    ok_max_gap_ms: int = 1 * HOUR_MS        # equity point this close + no ledger events => "ok"
    stale_max_gap_ms: int = 24 * HOUR_MS    # beyond this => "unavailable", no size calculated


@dataclass
class SourceEquity:
    value: Optional[float]
    point_ms: Optional[int]
    gap_ms: Optional[int]
    reliability: str                        # ok | stale | unavailable
    reason: str = ""


@dataclass
class CopyEvaluation:
    wallet: str
    oid: int
    time_ms: int
    coin: str
    direction: int
    source_notional: float
    source_equity: Optional[float]
    source_equity_ms: Optional[int]
    source_equity_gap_ms: Optional[int]
    source_equity_reliability: str
    pct_of_equity: Optional[float]
    my_equity: Optional[float]
    my_equity_ms: Optional[int]
    my_equity_source: Optional[str]
    copy_notional: Optional[float]
    copyable: bool
    reason: str

    def to_dict(self) -> dict:
        return asdict(self)


class SourceEquityLookup:
    """Last observed account value at or before t, graded for reliability."""

    def __init__(self, points: Sequence[EquityPoint], ledger: Sequence[LedgerEvent], cfg: SizingConfig):
        # Only points on the all-dex basis: a main-dex-only snapshot understates a HIP-3 wallet's
        # equity ~5x, which would overstate the copy percentage by the same factor.
        self.points = sorted((p for p in points if is_all_dex(p)), key=lambda p: p.time_ms)
        self.times = [p.time_ms for p in self.points]
        self.ledger_times = sorted(e.time_ms for e in ledger)
        self.cfg = cfg

    def at(self, t: int) -> SourceEquity:
        i = bisect.bisect_right(self.times, t) - 1
        if i < 0:
            return SourceEquity(None, None, None, "unavailable", "no account-value point before trade")
        p = self.points[i]
        gap = t - p.time_ms
        if gap > self.cfg.stale_max_gap_ms:
            return SourceEquity(None, p.time_ms, gap, "unavailable",
                                f"nearest account-value point is {gap / HOUR_MS:.1f}h before trade")
        if p.account_value <= 0:
            return SourceEquity(None, p.time_ms, gap, "unavailable", "account value <= 0 at nearest point")
        lo = bisect.bisect_right(self.ledger_times, p.time_ms)
        hi = bisect.bisect_right(self.ledger_times, t)
        reasons = []
        if hi > lo:
            reasons.append(f"{hi - lo} deposit/withdraw/transfer event(s) between equity point and trade")
        if gap > self.cfg.ok_max_gap_ms:
            reasons.append(f"equity point is {gap / HOUR_MS:.1f}h old")
        return SourceEquity(p.account_value, p.time_ms, gap, "stale" if reasons else "ok", "; ".join(reasons))


class MyEquitySnapshots:
    """Harry's dated equity snapshots (D4: manual paper equity for v1).

    mode "historical": each trade uses the snapshot in force at that trade's time.
    mode "today":      every trade uses the latest snapshot ("what could I copy now?").
    """

    def __init__(self, snapshots: Sequence[EquityPoint], mode: str = "historical"):
        self.snaps = sorted(snapshots, key=lambda p: p.time_ms)
        self.times = [p.time_ms for p in self.snaps]
        self.mode = mode

    def at(self, t: int) -> Optional[EquityPoint]:
        if not self.snaps:
            return None
        if self.mode == "today":
            return self.snaps[-1]
        i = bisect.bisect_right(self.times, t) - 1
        return self.snaps[i] if i >= 0 else None


class SizingMethod(ABC):
    name: str

    @abstractmethod
    def size(self, order: Order, src: SourceEquity, my_equity: EquityPoint) -> tuple[Optional[float], Optional[float], str]:
        """Return (pct_of_equity, copy_notional, problem). copy_notional None => can't size."""


class SamePctEquity(SizingMethod):
    name = "same_pct_equity"

    def size(self, order, src, my_equity):
        if src.value is None:
            return None, None, f"source equity unavailable: {src.reason}"
        pct = order.opening_notional / src.value
        return pct, pct * my_equity.account_value, ""


SIZING_METHODS: dict[str, type[SizingMethod]] = {SamePctEquity.name: SamePctEquity}


def evaluate_copyability(orders: Sequence[Order], lookup: SourceEquityLookup, my_equity: MyEquitySnapshots,
                         assets: dict[str, AssetMeta], cfg: SizingConfig) -> list[CopyEvaluation]:
    """Evaluates every source opening order. Equity used is recorded on every row."""
    method = SIZING_METHODS[cfg.method]()
    out = []
    for o in orders:
        if not o.is_opening:
            continue                       # closes are copied proportionally to the copied position
        src = lookup.at(o.first_ms)
        mine = my_equity.at(o.first_ms)
        if mine is None:
            pct = o.opening_notional / src.value if src.value else None
            copy_notional, problem = None, "no equity snapshot of yours at or before this trade"
        else:
            pct, copy_notional, problem = method.size(o, src, mine)
        meta = assets.get(o.coin)
        if problem:
            copyable, reason = False, problem
        elif meta is None:
            copyable, reason = False, "asset not in current Hyperliquid perp universe"
        elif meta.delisted:
            copyable, reason = False, "asset delisted"
        elif copy_notional < cfg.min_trade_usd:
            copyable, reason = False, f"below ${cfg.min_trade_usd:g} minimum"
        else:
            copyable, reason = True, ""
        if copyable and src.reliability == "stale":
            reason = f"source equity stale: {src.reason}"
        out.append(CopyEvaluation(o.wallet, o.oid, o.first_ms, o.coin, o.direction, o.opening_notional,
                                  src.value, src.point_ms, src.gap_ms, src.reliability, pct,
                                  mine.account_value if mine else None, mine.time_ms if mine else None,
                                  mine.series if mine else None, copy_notional, copyable, reason))
    return out


def summarize(evals: Sequence[CopyEvaluation]) -> dict:
    n = len(evals)
    by_reason: dict[str, int] = {}
    for e in evals:
        if not e.copyable:
            key = e.reason.split(":")[0]
            by_reason[key] = by_reason.get(key, 0) + 1
    ok = sum(1 for e in evals if e.copyable)
    return {
        "entries": n,
        "copyable": ok,
        "copyable_pct": (ok / n) if n else None,
        "copyable_with_stale_equity": sum(1 for e in evals if e.copyable and e.source_equity_reliability == "stale"),
        "not_copyable_by_reason": by_reason,
    }
