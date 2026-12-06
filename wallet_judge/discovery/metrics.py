"""Consistency EVIDENCE for a wallet - never a score, never a gate (Harry, 2026-12-06).

Two bases that are kept apart and labelled:
  tier1  - the exchange's weekly cumulative P&L series from `portfolio` (perpAllTime.pnlHistory). A PROXY:
           weekly-sampled, whether it marks unrealised P&L is unverified. Costs one call.
  tier2  - the approved monthly Net P&L from fills (closedPnl - fees + funding) and round trips. Needs the
           full fill history.
Every metric dict carries `basis` so the UI can never present one as the other.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timezone
from typing import Iterable, Optional, Sequence

from ..models import Fill, FundingEvent
from ..scoring.impact import month_key
from ..trades import build_round_trips

TIER1, TIER2 = "tier1_weekly_pnl_proxy", "tier2_fills"
TIER1_VAULT = "tier1_vault_proxy"          # a vault's own exchange P&L series (vaultDetails.portfolio)
SCOPE_PERSONAL, SCOPE_VAULT = "personal", "vault"   # whose performance a metric set describes - never mixed
NEGLIGIBLE_GAINS_USD = 100.0          # below this, best-month share is meaningless
MIN_MONTHS_FOR_SHARE = 3
ADEQUATE_MONTHS = 6
ADEQUATE_ROUND_TRIPS = 20


def _month_of(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m")


def _months_between(a: str, b: str) -> int:
    ya, ma = map(int, a.split("-")); yb, mb = map(int, b.split("-"))
    return (yb - ya) * 12 + (mb - ma) + 1


def _drawdown(path: Sequence[float]) -> tuple[float, float]:
    """(max peak-to-trough, current distance from peak) on a cumulative path, in dollars (>= 0)."""
    peak, maxdd = 0.0, 0.0
    cum = 0.0
    for v in path:
        cum += v
        peak = max(peak, cum)
        maxdd = max(maxdd, peak - cum)
    return maxdd, (peak - cum)


def summarise_months(monthly: dict[str, float], current_month: str, basis: str,
                     round_trips: Optional[int] = None, history_from_ms: Optional[int] = None,
                     completeness: Optional[str] = None) -> dict:
    """The shared metric set over completed ACTIVE months (current month excluded). `monthly` must only
    contain months that count as active for the basis in question."""
    months = sorted(m for m in monthly if m < current_month)
    vals = [monthly[m] for m in months]
    out: dict = {"basis": basis, "months_active": len(months), "months_spanned": 0, "activity_ratio": None,
                 "first_month": months[0] if months else None, "last_month": months[-1] if months else None,
                 "positive_month_share": None, "gains_total": 0.0, "losses_total": 0.0, "net_total": 0.0,
                 "best_month": None, "best_month_share": None, "best_month_share_note": None,
                 "worst_month": None, "max_drawdown_usd": None, "drawdown_now_usd": None,
                 "recent_3m_net": None, "prior_net": None, "round_trips_total": round_trips,
                 "round_trips_per_active_month": None, "evidence_level": "none", "evidence_note": "",
                 "history_from_ms": history_from_ms, "completeness": completeness, "monthly": dict(zip(months, vals))}
    if not months:
        out["evidence_note"] = "no completed active months"
        return out
    out["months_spanned"] = _months_between(months[0], months[-1])
    out["activity_ratio"] = round(len(months) / out["months_spanned"], 3)
    pos = [v for v in vals if v > 0]
    out["positive_month_share"] = round(len(pos) / len(vals), 3)
    out["gains_total"], out["losses_total"] = round(sum(pos), 2), round(sum(v for v in vals if v < 0), 2)
    out["net_total"] = round(sum(vals), 2)
    out["best_month"], out["worst_month"] = round(max(vals), 2), round(min(vals), 2)
    if sum(pos) <= 0:
        out["best_month_share_note"] = "n/a (no gains)"
    elif sum(pos) < NEGLIGIBLE_GAINS_USD:
        out["best_month_share_note"] = f"n/a (negligible gains < ${NEGLIGIBLE_GAINS_USD:.0f})"
    elif len(months) < MIN_MONTHS_FOR_SHARE:
        out["best_month_share_note"] = f"n/a (fewer than {MIN_MONTHS_FOR_SHARE} months)"
    else:
        out["best_month_share"] = round(max(vals) / sum(pos), 3)   # computed even when net_total < 0
    mdd, now = _drawdown(vals)
    out["max_drawdown_usd"], out["drawdown_now_usd"] = round(mdd, 2), round(now, 2)
    out["recent_3m_net"] = round(sum(vals[-3:]), 2)
    out["prior_net"] = round(sum(vals[:-3]), 2) if len(vals) > 3 else None
    if round_trips is not None:
        out["round_trips_per_active_month"] = round(round_trips / len(months), 2)
    # Evidence sufficiency uses TOTAL trades, never a per-month minimum, so low-frequency traders with a
    # long record are "adequate" and only genuinely short records are "thin".
    enough_months = len(months) >= ADEQUATE_MONTHS
    enough_trades = round_trips is None or round_trips >= ADEQUATE_ROUND_TRIPS
    if enough_months and enough_trades:
        out["evidence_level"] = "adequate"
    else:
        out["evidence_level"] = "thin"
        why = []
        if not enough_months:
            why.append(f"{len(months)} active month(s) < {ADEQUATE_MONTHS}")
        if not enough_trades:
            why.append(f"{round_trips} closed round trip(s) < {ADEQUATE_ROUND_TRIPS}")
        out["evidence_note"] = "; ".join(why)
    if completeness in ("truncated", "possibly_truncated"):
        out["evidence_note"] = (out["evidence_note"] + "; " if out["evidence_note"] else "") + \
            f"history {completeness}: metrics cover from {_month_of(history_from_ms) if history_from_ms else '?'} only"
    return out


# ---- tier 1: the weekly series from `portfolio` ------------------------------------------------
def tier1_from_portfolio(portfolio: list | dict, now_ms: int, account_value: Optional[float] = None,
                         scope: str = SCOPE_PERSONAL, may_include_vault_pnl: bool = False) -> dict:
    """`portfolio` payload -> proxy metrics. Weekly cumulative pnl deltas are bucketed into calendar months
    by point timestamp; a month is active if any delta inside it is non-zero."""
    d = dict(portfolio) if not isinstance(portfolio, dict) else portfolio
    all_time = d.get("perpAllTime") or {}
    hist = [(int(t), float(v)) for t, v in all_time.get("pnlHistory", [])]
    monthly: dict[str, float] = defaultdict(float)
    touched: set = set()
    for (t0, p0), (t1, p1) in zip(hist, hist[1:]):
        delta = p1 - p0
        m = _month_of(t1)
        monthly[m] += delta
        if abs(delta) > 1e-9:
            touched.add(m)
    monthly = {m: v for m, v in monthly.items() if m in touched}
    basis = TIER1_VAULT if scope == SCOPE_VAULT else TIER1
    out = summarise_months(monthly, _month_of(now_ms), basis, history_from_ms=hist[0][0] if hist else None)
    note = ("PROXY: the VAULT's exchange weekly P&L series (pooled account), weekly-sampled; unrealised treatment "
            "unverified; vault performance, not the leader's" if scope == SCOPE_VAULT else
            "PROXY: exchange weekly P&L series, weekly-sampled; unrealised treatment unverified; "
            "not equivalent to fill-derived (tier2) metrics")
    if may_include_vault_pnl:
        note += "; this address LEADS a vault and its portfolio series may include vault-derived P&L - NOT its personal trading record"
    out.update({"account_age_weeks": max(0, len(hist) - 1), "lifetime_volume_usd": float(all_time.get("vlm") or 0),
                "account_value_usd": account_value, "scope": scope, "may_include_vault_pnl": bool(may_include_vault_pnl),
                "proxy_note": note})
    return out


# ---- tier 2: fills + funding (approved Net P&L and trade definitions) ---------------------------
def tier2_from_fills(fills: Iterable[Fill], funding: Iterable[FundingEvent], now_ms: int,
                     history_from_ms: Optional[int] = None, completeness: Optional[str] = None,
                     scope: str = SCOPE_PERSONAL) -> dict:
    perp = [f for f in fills if f.is_perp]
    active = {month_key(f.time_ms) for f in perp}          # a month needs a FILL to be active (funding-only is not)
    monthly: dict[str, float] = defaultdict(float)
    for f in perp:
        monthly[month_key(f.time_ms)] += f.closed_pnl - f.fee - f.builder_fee
    for e in funding:
        m = month_key(e.time_ms)
        if m in active:
            monthly[m] += e.usdc
    monthly = {m: v for m, v in monthly.items() if m in active}
    closed = sum(1 for r in build_round_trips(perp) if r.is_closed)
    out = summarise_months(monthly, month_key(now_ms), TIER2, round_trips=closed,
                           history_from_ms=history_from_ms, completeness=completeness)
    out["scope"] = scope
    if scope == SCOPE_VAULT:
        out["scope_note"] = "fills of the VAULT address: pooled-account performance, not the leader's personal trading"
    return out
