"""Fills -> orders. Defines the 'trade' unit used by scoring (decision D1)."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable

from .models import Fill


# ---- Execution order of fills ----------------------------------------------------------------

def _chains_from(f: Fill, target: float) -> bool:
    return abs(f.signed_start - target) <= 1e-9 * max(1.0, abs(target), f.sz)


def _chain_head(pool: list[Fill]) -> Fill:
    """The fill in a same-millisecond group that no other fill in the group leads into."""
    for f in pool:
        if not any(g is not f and _chains_from(f, g.signed_start + g.signed_delta) for g in pool):
            return f
    flat = [f for f in pool if f.signed_start == 0]      # opened and closed inside one millisecond
    return flat[0] if flat else pool[0]


def order_fills(fills: Iterable[Fill]) -> list[Fill]:
    """Fills in execution order.

    Hyperliquid stamps every fill of one order with the same millisecond, and `tid` is a random id,
    not a sequence, so sorting by (time, tid) scrambles them — which breaks every position rebuilt
    from `startPosition`. Within one coin and one millisecond the true order is recoverable from the
    exchange's own numbers: each fill starts where the previous one ended. Where the chain can't be
    followed (history the API didn't return) the next fill is the one nothing else leads into.
    """
    groups: dict[tuple[str, str, int], list[Fill]] = {}
    for f in fills:
        groups.setdefault((f.wallet, f.coin, f.time_ms), []).append(f)
    end: dict[tuple[str, str], float] = {}
    ranked: list[tuple[int, str, str, int, Fill]] = []
    for key in sorted(groups):                 # per coin, ascending time
        wallet, coin, t = key
        pool = sorted(groups[key], key=lambda f: f.tid)
        pos = end.get((wallet, coin))
        for i in range(len(pool)):
            nxt = next((f for f in pool if _chains_from(f, pos)), None) if pos is not None else None
            if nxt is None:                    # start of the account, or a gap in the history
                nxt = _chain_head(pool)
            pool.remove(nxt)
            ranked.append((t, wallet, coin, i, nxt))
            pos = nxt.signed_start + nxt.signed_delta
        end[(wallet, coin)] = pos
    ranked.sort(key=lambda r: r[:4])
    return [r[4] for r in ranked]


def coins_starting_mid_position(fills: Iterable[Fill]) -> list[str]:
    """Perp coins whose earliest fill we hold already had a position open: older fills exist that
    the API did not return."""
    first: dict[str, Fill] = {}
    for f in order_fills(fills):
        if f.is_perp:
            first.setdefault(f.coin, f)
    return sorted(c for c, f in first.items() if abs(f.signed_start) > 0)


@dataclass
class Order:
    wallet: str
    oid: int
    coin: str
    fills: list[Fill]

    @property
    def first_ms(self) -> int:
        return self.fills[0].time_ms

    @property
    def last_ms(self) -> int:
        return self.fills[-1].time_ms

    @property
    def closed_pnl(self) -> float:
        return sum(f.closed_pnl for f in self.fills)

    @property
    def fees(self) -> float:
        return sum(f.fee + f.builder_fee for f in self.fills)

    @property
    def net_pnl(self) -> float:
        return self.closed_pnl - self.fees

    @property
    def is_closing(self) -> bool:
        """Realises PnL: closes, partially closes, flips, or is liquidated."""
        return any(_closes(f) for f in self.fills)

    @property
    def opening_notional(self) -> float:
        """Notional that increased exposure. For flips, only the part beyond the old position."""
        return sum(_opening_size(f) * f.px for f in self.fills)

    @property
    def is_opening(self) -> bool:
        return self.opening_notional > 0

    @property
    def direction(self) -> int:
        """+1 if the order's opening part is long, -1 if short, 0 if it opens nothing."""
        for f in self.fills:
            if _opening_size(f) > 0:
                return 1 if f.side == "B" else -1
        return 0


def _closes(f: Fill) -> bool:
    if f.liquidation or f.closed_pnl != 0:
        return True
    d = f.dir.lower()
    return d.startswith("close") or ">" in d or "liquidat" in d


def _opening_size(f: Fill) -> float:
    """Size of the fill that adds to |position|, derived from startPosition and side."""
    start = f.signed_start
    end = start + f.signed_delta
    if start == 0 or (start > 0) == (f.signed_delta > 0):
        return f.sz                      # opening or adding in the same direction
    if (start > 0) != (end > 0) and end != 0:
        return abs(end)                  # flip: only the part beyond zero opens
    return 0.0                           # reducing


def build_orders(fills: Iterable[Fill], perp_only: bool = True) -> list[Order]:
    groups: dict[tuple[str, int, str], list[Fill]] = {}
    for f in fills:
        if perp_only and not f.is_perp:
            continue
        groups.setdefault((f.wallet, f.oid, f.coin), []).append(f)
    orders = [Order(w, oid, coin, order_fills(fs))
              for (w, oid, coin), fs in groups.items()]
    return sorted(orders, key=lambda o: (o.first_ms, o.oid))


# ---- Round trips (decision D1: a trade = a position taken from flat back to flat) -----------

@dataclass
class RoundTrip:
    wallet: str
    coin: str
    direction: int                 # +1 long, -1 short
    open_ms: int
    close_ms: int | None = None
    closed_pnl: float = 0.0
    fees: float = 0.0
    fill_count: int = 0
    opened_before_data: bool = False   # first fill seen already had a position
    close_status: str = "open"         # open | closed | flipped | liquidated | unobserved

    @property
    def is_closed(self) -> bool:
        return self.close_status in ("closed", "flipped", "liquidated")

    @property
    def net_pnl(self) -> float:
        """Win/loss test for the round trip: realised PnL minus its own fees (funding excluded)."""
        return self.closed_pnl - self.fees


def _is_zero(x: float, scale: float) -> bool:
    return abs(x) <= 1e-9 * max(1.0, abs(scale))


def build_round_trips(fills: Iterable[Fill], perp_only: bool = True) -> list[RoundTrip]:
    by_coin: dict[tuple[str, str], list[Fill]] = {}
    for f in fills:
        if perp_only and not f.is_perp:
            continue
        by_coin.setdefault((f.wallet, f.coin), []).append(f)

    out: list[RoundTrip] = []
    for (wallet, coin), fs in by_coin.items():
        fs = order_fills(fs)
        cur: RoundTrip | None = None
        for f in fs:
            start = f.signed_start
            end = start + f.signed_delta
            fee = f.fee + f.builder_fee

            if _is_zero(start, f.sz):
                if cur is not None:              # data says flat but we never saw the close
                    cur.close_status = "unobserved"
                    out.append(cur)
                cur = RoundTrip(wallet, coin, 1 if f.side == "B" else -1, f.time_ms)
            elif cur is None:                    # first fill we can see is mid-position
                cur = RoundTrip(wallet, coin, 1 if start > 0 else -1, f.time_ms, opened_before_data=True)

            flips = not _is_zero(start, f.sz) and not _is_zero(end, f.sz) and (start > 0) != (end > 0)
            if flips:
                close_part = abs(start) / f.sz
                cur.closed_pnl += f.closed_pnl
                cur.fees += fee * close_part
                cur.fill_count += 1
                cur.close_ms, cur.close_status = f.time_ms, "liquidated" if f.liquidation else "flipped"
                out.append(cur)
                cur = RoundTrip(wallet, coin, 1 if end > 0 else -1, f.time_ms)
                cur.fees += fee * (1 - close_part)
                cur.fill_count += 1
                continue

            cur.closed_pnl += f.closed_pnl
            cur.fees += fee
            cur.fill_count += 1
            if _is_zero(end, f.sz):
                cur.close_ms, cur.close_status = f.time_ms, "liquidated" if f.liquidation else "closed"
                out.append(cur)
                cur = None
        if cur is not None:
            out.append(cur)
    return sorted(out, key=lambda r: (r.close_ms or r.open_ms, r.coin))


# ---- Open positions at a point in time (for month-end unrealised P&L) ------------------------

@dataclass
class OpenPosition:
    coin: str
    size: float                  # signed
    avg_entry: float | None      # None when the position was opened before our data starts


def positions_at(fills: Iterable[Fill], t_ms: int, perp_only: bool = True) -> dict[str, OpenPosition]:
    """Position per coin after all fills strictly before t_ms, with average entry price.
    Entry is tracked from flat; adds re-average, reductions keep it, flips restart at the fill price."""
    state: dict[str, OpenPosition] = {}
    for f in order_fills(fills):
        if f.time_ms >= t_ms:
            break
        if perp_only and not f.is_perp:
            continue
        start = f.signed_start
        end = start + f.signed_delta
        cur = state.get(f.coin)
        if _is_zero(start, f.sz):
            entry = f.px
        elif cur is None or not _is_zero(cur.size - start, max(abs(start), f.sz)):
            entry = None                                   # opened before data / gap in data
        else:
            entry = cur.avg_entry
        if _is_zero(end, f.sz):
            state[f.coin] = OpenPosition(f.coin, 0.0, None)
            continue
        if not _is_zero(start, f.sz) and (start > 0) != (end > 0):
            state[f.coin] = OpenPosition(f.coin, end, f.px)  # flip: new position at fill price
            continue
        if abs(end) > abs(start) and entry is not None:      # adding
            entry = (entry * abs(start) + f.px * (abs(end) - abs(start))) / abs(end)
        state[f.coin] = OpenPosition(f.coin, end, entry)
    return {c: p for c, p in state.items() if not _is_zero(p.size, 1.0)}
