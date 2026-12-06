"""DataProvider interface. Add paid providers by implementing this; scoring never changes."""
from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Optional

from ..models import AssetMeta, Candle, Coverage, EquityPoint, Fill, FundingEvent, LedgerEvent


class DataProvider(ABC):
    name: str = "base"

    @abstractmethod
    def fills(self, wallet: str, start_ms: int = 0, end_ms: Optional[int] = None) -> tuple[list[Fill], Coverage]: ...

    @abstractmethod
    def funding(self, wallet: str, start_ms: int = 0, end_ms: Optional[int] = None) -> tuple[list[FundingEvent], Coverage]: ...

    @abstractmethod
    def ledger(self, wallet: str, start_ms: int = 0, end_ms: Optional[int] = None) -> tuple[list[LedgerEvent], Coverage]: ...

    @abstractmethod
    def equity_history(self, wallet: str) -> tuple[list[EquityPoint], Coverage]: ...

    @abstractmethod
    def current_equity(self, wallet: str) -> EquityPoint: ...

    @abstractmethod
    def assets(self) -> dict[str, AssetMeta]: ...

    @abstractmethod
    def candles(self, coin: str, interval: str, start_ms: int, end_ms: int) -> list[Candle]: ...

    @abstractmethod
    def mids(self) -> dict[str, float]: ...

    def open_positions(self, wallet: str) -> dict[str, float]:
        """Live signed position per coin, for reconciliation. Optional for providers."""
        raise NotImplementedError
