"""Provider-neutral records. Scoring code only ever sees these types."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional


@dataclass(frozen=True)
class Fill:
    wallet: str
    time_ms: int
    coin: str
    side: str            # "B" buy / "A" sell
    px: float
    sz: float
    dir: str             # e.g. "Open Long", "Close Short", "Long > Short", "Liquidated..."
    start_position: float
    closed_pnl: float
    fee: float           # exchange fee in USDC (negative = rebate)
    builder_fee: float
    oid: int
    tid: int
    liquidation: bool = False

    @property
    def is_perp(self) -> bool:
        # Spot fills use "@<index>" or "BASE/QUOTE" coin names.
        # "#<n>" = outcome/prediction markets, not perps.
        return not (self.coin.startswith("@") or self.coin.startswith("#") or "/" in self.coin)

    @property
    def signed_start(self) -> float:
        """startPosition with its sign checked against `dir`. If Hyperliquid reports an unsigned size
        for short positions, this restores the sign (a short can't have a positive starting size)."""
        s, d = self.start_position, self.dir
        if s == 0:
            return s
        if d in ("Open Short", "Close Short", "Short > Long") and s > 0:
            return -s
        if d in ("Open Long", "Close Long", "Long > Short") and s < 0:
            return -s
        return s

    @property
    def notional(self) -> float:
        return self.px * self.sz

    @property
    def signed_delta(self) -> float:
        return self.sz if self.side == "B" else -self.sz


@dataclass(frozen=True)
class FundingEvent:
    wallet: str
    time_ms: int
    coin: str
    usdc: float          # positive = received


@dataclass(frozen=True)
class LedgerEvent:
    """Non-trading balance change: deposit, withdraw, transfer, etc."""
    wallet: str
    time_ms: int
    kind: str
    usdc: Optional[float]
    perp_flow: Optional[float] = None   # signed USDC into (+) / out of (-) the perp account; None = unclassifiable


@dataclass(frozen=True)
class EquityPoint:
    wallet: str
    time_ms: int
    account_value: float
    series: str          # which provider series it came from


@dataclass(frozen=True)
class AssetMeta:
    coin: str
    sz_decimals: int
    max_leverage: int
    delisted: bool


@dataclass
class Coverage:
    """What a provider could and could not return. Never assume completeness."""
    wallet: str
    kind: str                     # "fills", "funding", "ledger", "equity"
    earliest_ms: Optional[int]
    latest_ms: Optional[int]
    count: int
    truncated: bool                 # True = definitely missing older data
    notes: list[str] = field(default_factory=list)
    completeness: str = "unknown"   # complete | possibly_truncated | truncated | unknown


@dataclass(frozen=True)
class Candle:
    coin: str
    interval: str
    open_ms: int
    close_ms: int
    o: float
    h: float
    l: float
    c: float
    v: float
