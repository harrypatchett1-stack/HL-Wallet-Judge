"""Market velocity, approved by Harry 2026-12-06.

Measures the ASSETS a wallet trades, not the wallet's result.

  bar move        = |ln(close_k / close_{k-1})| on 4h candles (absolute: sharp drops count as velocity)
  asset velocity  = mean bar move over the 42 completed 4h bars (7 days) before the entry
  percentile      = rank of that velocity among all perps with a velocity at the same 4h bar
  wallet velocity = notional-weighted mean percentile of the wallet's entries
  bands           = high >= 70th, medium 40th-70th, low < 40th
  insufficient    = under 80% of entries (by count) have a percentile
"""
from __future__ import annotations

import bisect
import math
from dataclasses import asdict, dataclass, field
from typing import Optional, Sequence

from ..models import Candle
from ..trades import Order

BAR_MS = 4 * 3_600_000


@dataclass
class VelocityConfig:
    interval: str = "4h"
    lookback_bars: int = 42
    high_pct: float = 70.0
    low_pct: float = 40.0
    min_coverage: float = 0.80
    min_universe: int = 10          # need at least this many perps at that bar to rank against


@dataclass
class VelocityResult:
    label: str                      # high | medium | low | insufficient
    wallet_percentile: Optional[float]
    entries: int
    entries_with_data: int
    coverage: Optional[float]
    by_month: dict = field(default_factory=dict)
    definition: str = ("4h bar move = |ln(close/prev close)|; asset velocity = mean of last 42 bars (7d); "
                       "percentile vs all perps at the same bar; wallet = notional-weighted mean percentile; "
                       "high >= 70, medium 40-70, low < 40; insufficient if < 80% of entries have data")

    def to_dict(self) -> dict:
        return asdict(self)


class VelocityIndex:
    """Per-coin velocity at each 4h bar close, and the cross-section at each bar."""

    def __init__(self, candles_by_coin: dict[str, Sequence[Candle]], cfg: VelocityConfig = VelocityConfig()):
        self.cfg = cfg
        self.vel: dict[str, dict[int, float]] = {}            # coin -> bar close time -> velocity
        cross: dict[int, list[float]] = {}
        for coin, cs in candles_by_coin.items():
            cs = sorted(cs, key=lambda c: c.open_ms)
            moves: list[tuple[int, float]] = []                # (bar end time, abs log move)
            for prev, cur in zip(cs, cs[1:]):
                if cur.open_ms - prev.open_ms != BAR_MS or prev.c <= 0 or cur.c <= 0:
                    moves.append((cur.open_ms + BAR_MS, math.nan))   # gap breaks the window
                    continue
                moves.append((cur.open_ms + BAR_MS, abs(math.log(cur.c / prev.c))))
            out: dict[int, float] = {}
            n = cfg.lookback_bars
            for i in range(n - 1, len(moves)):
                window = [m for _, m in moves[i - n + 1:i + 1]]
                if any(math.isnan(m) for m in window):
                    continue
                out[moves[i][0]] = sum(window) / n
            self.vel[coin] = out
            for t, v in out.items():
                cross.setdefault(t, []).append(v)
        self.cross = {t: sorted(v) for t, v in cross.items()}

    @staticmethod
    def bar_end_at_or_before(t_ms: int) -> int:
        return t_ms - (t_ms % BAR_MS)

    def asset_velocity(self, coin: str, t_ms: int) -> Optional[float]:
        return self.vel.get(coin, {}).get(self.bar_end_at_or_before(t_ms))

    def percentile(self, coin: str, t_ms: int) -> Optional[float]:
        T = self.bar_end_at_or_before(t_ms)
        v = self.vel.get(coin, {}).get(T)
        pool = self.cross.get(T)
        if v is None or not pool or len(pool) < self.cfg.min_universe:
            return None
        below = bisect.bisect_left(pool, v)
        ties = bisect.bisect_right(pool, v) - below
        return (below + 0.5 * ties) / len(pool) * 100.0


def _band(p: Optional[float], cfg: VelocityConfig) -> str:
    if p is None:
        return "insufficient"
    return "high" if p >= cfg.high_pct else "low" if p < cfg.low_pct else "medium"


def _summarize(rows: list[tuple[float, Optional[float]]], cfg: VelocityConfig) -> VelocityResult:
    n = len(rows)
    have = [(w, p) for w, p in rows if p is not None]
    cov = len(have) / n if n else None
    wp = (sum(w * p for w, p in have) / sum(w for w, _ in have)) if have and sum(w for w, _ in have) > 0 else None
    label = _band(wp, cfg) if cov is not None and cov >= cfg.min_coverage else "insufficient"
    return VelocityResult(label, wp, n, len(have), cov)


def wallet_velocity(orders: Sequence[Order], index: VelocityIndex, month_of, since_ms: Optional[int] = None,
                    cfg: VelocityConfig = VelocityConfig()) -> VelocityResult:
    entries = [o for o in orders if o.is_opening and (since_ms is None or o.first_ms >= since_ms)]
    rows = [(o.opening_notional, index.percentile(o.coin, o.first_ms)) for o in entries]
    res = _summarize(rows, cfg)
    months: dict[str, list] = {}
    for o, r in zip(entries, rows):
        months.setdefault(month_of(o.first_ms), []).append(r)
    res.by_month = {m: {"label": s.label, "wallet_percentile": s.wallet_percentile, "entries": s.entries,
                        "coverage": s.coverage}
                    for m, s in ((m, _summarize(r, cfg)) for m, r in sorted(months.items()))}
    return res
