"""Monthly buckets and Monthly Impact (%), as specified by Harry (v2, 2026-12-06):
(The original "Net Profit x Win Rate x min(1, Trades/50)" formula was replaced by Harry.)

    Monthly Impact (%) = (Monthly Net P&L / Average Wallet Equity During the Month) x 100
    Monthly Net P&L    = Closed P&L - Fees + Funding          (same wallet, same UTC month)

- Losses stay negative.
- A month with no trades is N/A (impact None), not zero.
- No reliable equity for the month => dollar P&L shown, Impact % unavailable. Never estimated.
- Win rate and trade count are shown as context only. They are NOT multiplied into Impact.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Iterable, Optional, Sequence

from ..models import Coverage, EquityPoint, Fill, FundingEvent, LedgerEvent
from ..trades import build_round_trips, positions_at

HOUR_MS = 3_600_000


@dataclass
class EquityConfig:
    """Denominator rules (Modified Dietz, perp account). Approved by Harry 2026-12-06.
    Account-value sampling frequency is NOT verified; months that fail these rules are unavailable."""
    approved: bool = True                   # approved by Harry 2026-12-06
    start_max_gap_ms: int = 6 * HOUR_MS     # observed account value must be this close to month start
    approx_flow_ratio: float = 0.10         # gross flows above this share of V_start => "approximate"
    max_flow_ratio: float = 0.50            # above this => unavailable


def month_key(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m")


def month_bounds(m: str) -> tuple[int, int]:
    y, mo = map(int, m.split("-"))
    start = datetime(y, mo, 1, tzinfo=timezone.utc)
    end = datetime(y + (mo == 12), 1 if mo == 12 else mo + 1, 1, tzinfo=timezone.utc)
    return int(start.timestamp() * 1000), int(end.timestamp() * 1000)


def months_between(a: str, b: str) -> list[str]:
    y, m = map(int, a.split("-"))
    yb, mb = map(int, b.split("-"))
    out = []
    while (y, m) <= (yb, mb):
        out.append(f"{y:04d}-{m:02d}")
        m += 1
        if m == 13:
            y, m = y + 1, 1
    return out


@dataclass
class MonthEquity:
    denominator: Optional[float]   # V_start + sum(w_i * F_i)
    status: str                    # reliable | approximate | unavailable | pending_approval
    reason: str
    v_start: Optional[float]
    v_start_ms: Optional[int]
    flows_net: float
    flows_gross: float
    flow_events: int


def modified_dietz_denominator(points: Sequence[EquityPoint], ledger: Sequence[LedgerEvent], month: str,
                               cfg: EquityConfig, until_ms: Optional[int] = None) -> MonthEquity:
    """Perp-account Modified Dietz denominator: V_start + sum(w_i * F_i), w_i = share of the
    period remaining after flow i. Uses only observed values and classified flows; never estimates."""
    lo, hi = month_bounds(month)
    if until_ms is not None:
        hi = min(hi, until_ms)
    period = hi - lo
    in_month = [e for e in ledger if lo <= e.time_ms < hi]
    unknown = [e for e in in_month if e.perp_flow is None]
    flows = [e for e in in_month if e.perp_flow]
    net = sum(e.perp_flow for e in flows)
    gross = sum(abs(e.perp_flow) for e in flows)

    def result(denom, status, reason, v=None, vms=None):
        return MonthEquity(denom, status, reason, v, vms, net, gross, len(flows))

    # V_start: observed point nearest the month start, within the allowed gap.
    near = [p for p in points if abs(p.time_ms - lo) <= cfg.start_max_gap_ms]
    if not near:
        return result(None, "unavailable",
                      f"no perp account-value point within {cfg.start_max_gap_ms / HOUR_MS:.0f}h of month start")
    p = min(near, key=lambda q: (abs(q.time_ms - lo), q.time_ms))
    gap_events = [e for e in ledger if min(p.time_ms, lo) <= e.time_ms < max(p.time_ms, lo)]
    if any(e.perp_flow is None for e in gap_events):
        return result(None, "unavailable", "unclassifiable ledger event between equity point and month start")
    gap_flow = sum(e.perp_flow for e in gap_events)
    # Point before month start: flows in the gap already happened by lo -> add. Point after: remove.
    v_start = p.account_value + gap_flow if p.time_ms <= lo else p.account_value - gap_flow

    if unknown:
        return result(None, "unavailable", f"{len(unknown)} ledger event(s) of unclassified type: "
                      + ", ".join(sorted({e.kind for e in unknown})), v_start, p.time_ms)
    if v_start <= 0:
        return result(None, "unavailable", "perp account value at month start <= 0", v_start, p.time_ms)
    denom = v_start + sum(e.perp_flow * (hi - e.time_ms) / period for e in flows)
    if denom <= 0:
        return result(None, "unavailable", "Modified Dietz denominator <= 0", v_start, p.time_ms)
    ratio = gross / v_start
    if ratio > cfg.max_flow_ratio:
        return result(None, "unavailable", f"external flows {ratio:.0%} of starting equity "
                      f"(limit {cfg.max_flow_ratio:.0%})", v_start, p.time_ms)
    if not cfg.approved:
        return result(denom, "pending_approval", "denominator method awaiting approval", v_start, p.time_ms)
    if ratio > cfg.approx_flow_ratio:
        return result(denom, "approximate", f"external flows {ratio:.0%} of starting equity", v_start, p.time_ms)
    return result(denom, "reliable", "", v_start, p.time_ms)


@dataclass
class MonthBucket:
    month: str
    data_status: str             # complete | partial | no_data
    fills: int
    trades: int                  # closed round trips (context only)
    wins: int
    win_rate: Optional[float]    # None when trades == 0
    closed_pnl: float
    fees: float
    funding: float
    net_pnl: float
    v_start: Optional[float]
    denominator: Optional[float]
    flows_net: float
    equity_status: str           # reliable | approximate | unavailable | pending_approval
    equity_reason: str
    impact_pct: Optional[float]  # None => N/A or unavailable (see impact_status)
    impact_status: str           # ok | approximate | no_trades | equity_unavailable | pending_approval | no_data
    sign: str                    # positive | negative | flat (of net P&L)
    notes: list[str] = field(default_factory=list)
    # Month-end open positions: shown beside Impact as a warning, NOT part of Impact.
    open_positions: int = 0
    unrealised_pnl: Optional[float] = None
    open_exposure: Optional[float] = None
    exposure_to_equity: Optional[float] = None
    unrealised_status: str = "flat"      # flat | ok | partial | unavailable
    unrealised_warning: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class UnrealisedConfig:
    """When month-end unrealised P&L triggers a warning. Proposed defaults, shown to Harry."""
    loss_share_of_equity: float = 0.05    # unrealised loss >= 5% of the month's equity base
    loss_vs_net_pnl: bool = True          # or unrealised loss >= that month's positive net P&L


def _month_end_unrealised(b: "MonthBucket", fills, month: str, marks: dict, latest_marks: dict,
                          now_ms: Optional[int], ucfg: UnrealisedConfig) -> None:
    lo, hi = month_bounds(month)
    in_progress = now_ms is not None and hi > now_ms
    t = now_ms if in_progress else hi
    pos = positions_at(fills, t + (1 if in_progress else 0))
    b.open_positions = len(pos)
    if not pos:
        b.unrealised_status, b.unrealised_pnl, b.open_exposure = "flat", 0.0, 0.0
        return
    upnl, expo, missing = 0.0, 0.0, []
    for coin, p in pos.items():
        px = latest_marks.get(coin, (None, None))[1] if in_progress else marks.get((coin, hi))
        if px is None:
            missing.append((coin, "no mark price"))
            continue
        expo += abs(p.size) * px
        if p.avg_entry is None:
            missing.append((coin, "entry before data start"))
            continue
        upnl += p.size * (px - p.avg_entry)
    b.open_exposure = expo if len(missing) < len(pos) or expo else None
    b.unrealised_pnl = upnl if len(missing) < len(pos) else None
    b.unrealised_status = "ok" if not missing else ("partial" if b.unrealised_pnl is not None else "unavailable")
    base = b.denominator or b.v_start
    if base and b.open_exposure is not None:
        b.exposure_to_equity = b.open_exposure / base
    warn = []
    if b.unrealised_pnl is not None and b.unrealised_pnl < 0:
        loss = -b.unrealised_pnl
        if base and loss >= ucfg.loss_share_of_equity * base:
            warn.append(f"unrealised loss {loss:,.2f} = {loss / base:.1%} of equity")
        if ucfg.loss_vs_net_pnl and b.net_pnl > 0 and loss >= b.net_pnl:
            warn.append(f"unrealised loss {loss:,.2f} wipes out the month's net P&L {b.net_pnl:,.2f}")
    if missing:
        why = sorted({r for _, r in missing})
        shown = ", ".join(c for c, _ in missing[:5])
        warn.append(f"unrealised P&L incomplete: {len(missing)} of {len(pos)} open positions ({'; '.join(why)}: "
                    f"{shown}{'…' if len(missing) > 5 else ''})")
    b.unrealised_warning = "; ".join(warn)


def impact_pct(net_pnl: float, denominator: float) -> float:
    return net_pnl / denominator * 100.0


def monthly_buckets(fills: Iterable[Fill], funding: Iterable[FundingEvent], coverage: Coverage,
                    equity: Sequence[EquityPoint] = (), ledger: Sequence[LedgerEvent] = (),
                    first_month: Optional[str] = None, last_month: Optional[str] = None,
                    now_ms: Optional[int] = None, cfg: EquityConfig = EquityConfig(),
                    marks: Optional[dict] = None, latest_marks: Optional[dict] = None,
                    ucfg: "UnrealisedConfig" = None) -> list[MonthBucket]:
    marks = marks or {}
    latest_marks = latest_marks or {}
    ucfg = ucfg or UnrealisedConfig()
    fills = [f for f in fills if f.is_perp]
    equity = sorted(equity, key=lambda p: p.time_ms)
    zero = lambda: {"fills": 0, "trades": 0, "wins": 0, "pnl": 0.0, "fees": 0.0, "funding": 0.0}
    stats: dict[str, dict] = {}

    # Net P&L = closedPnl - fees + funding. Each fill and funding payment counted exactly once,
    # in the month it happened (fill-month basis).
    for f in fills:
        b = stats.setdefault(month_key(f.time_ms), zero())
        b["fills"] += 1
        b["pnl"] += f.closed_pnl
        b["fees"] += f.fee + f.builder_fee
    for rt in build_round_trips(fills):   # trade = round trip fully closed, in its close month
        if rt.is_closed:
            b = stats.setdefault(month_key(rt.close_ms), zero())
            b["trades"] += 1
            b["wins"] += 1 if rt.net_pnl > 0 else 0
    for e in funding:
        stats.setdefault(month_key(e.time_ms), zero())["funding"] += e.usdc

    keys = sorted(stats)
    lo = first_month or (keys[0] if keys else None)
    hi = last_month or (keys[-1] if keys else None)
    if lo is None:
        return []
    coverage_start = month_key(coverage.earliest_ms) if coverage.earliest_ms else None
    current = month_key(now_ms) if now_ms else None

    out = []
    for m in months_between(lo, hi):
        if coverage.truncated and coverage_start and m < coverage_start:
            out.append(MonthBucket(m, "no_data", 0, 0, 0, None, 0, 0, 0, 0, None, None, 0.0, "unavailable",
                                   "before earliest retrievable fill", None, "no_data", "flat",
                                   ["before earliest retrievable fill"]))
            continue
        b = stats.get(m, zero())
        notes = []
        status = "complete"
        if coverage.truncated and m == coverage_start:
            status = "partial"
            notes.append("fill history truncated inside this month")
        elif getattr(coverage, "completeness", "unknown") != "complete" and m == coverage_start:
            notes.append("first month with data; history before it may be missing")
        if m == current:
            notes.append("month in progress")
        net = b["pnl"] - b["fees"] + b["funding"]
        wr = (b["wins"] / b["trades"]) if b["trades"] else None
        eq = modified_dietz_denominator(equity, ledger, m, cfg, until_ms=now_ms if m == current else None)
        if eq.flow_events:
            notes.append(f"{eq.flow_events} external flow(s), net {eq.flows_net:+,.2f} USDC (time-weighted in denominator)")
        if b["fills"] == 0:
            imp, istat = None, "no_trades"
        elif eq.status == "pending_approval":
            imp, istat = None, "pending_approval"
        elif eq.status == "unavailable":
            imp, istat = None, "equity_unavailable"
        else:
            imp, istat = impact_pct(net, eq.denominator), "ok" if eq.status == "reliable" else "approximate"
        if b["trades"] == 0 and b["fills"] > 0:
            notes.append("traded but no round trip closed: win rate N/A")
        sign = "positive" if net > 0 else "negative" if net < 0 else "flat"
        bucket = MonthBucket(m, status, b["fills"], b["trades"], b["wins"], wr, b["pnl"], b["fees"],
                             b["funding"], net, eq.v_start, eq.denominator, eq.flows_net, eq.status,
                             eq.reason, imp, istat, sign, notes)
        _month_end_unrealised(bucket, fills, m, marks, latest_marks, now_ms, ucfg)
        out.append(bucket)
    return out
