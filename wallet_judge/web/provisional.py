"""Provisional decision track (Harry, 2026-12-08): a clearly labelled, dollar-based view of individual wallets that
already have a full check, for informed decisions BEFORE any wallet reaches the approved six-measured-month bar.

Nothing here changes qualification: the approved repeatability label and Impact % rules are untouched and the
Recommended list stays empty until a wallet earns `sustained`. This track uses only stored evidence - completed
calendar months of realised dollar P&L from the wallet's own fills, trade-history span and completeness, observed
activity, the Tier-2 drawdown figures, the measured months where they exist, and the 90-day equity fit - and it says
plainly what is missing. No blended score: wallets are bucketed by explicit rules and ordered by named components.
"""
from __future__ import annotations

from typing import Optional

LABEL = "PROVISIONAL - dollar-based evidence, not evidence-qualified, not a validated recommendation"
DAY_MS = 86_400_000

MIN_ACTIVE_MONTHS = 3        # fewer completed active months -> "insufficient data" (ranking input only)
MIN_SPAN_DAYS = 60           # shorter held trade history -> "insufficient data"
POOR_POSITIVE_SHARE = 0.40   # the approved "few" band boundary, reused: below it -> "poor performance so far"
HF_FILLS_PER_DAY = 1000      # heuristic label only: ">1,000 fills/day" is flagged as a copying risk, never excluded

INSUFFICIENT, POOR, CANDIDATE = "insufficient_data", "poor_so_far", "candidate"


def _share_band(x: Optional[float]) -> Optional[str]:
    if x is None:
        return None
    return "most" if x >= 0.67 else "about half" if x >= 0.40 else "few"


def provisional_evidence(report: dict, tier2: Optional[dict], coverage, fit: dict, now_ms: int, flags: list) -> dict:
    """Everything the provisional view shows for one wallet, from stored fields only. Current (incomplete) month excluded."""
    months = report.get("months") or []
    cur = months[-1]["month"] if months else None
    completed_active = [m for m in months if (m.get("fills") or 0) > 0 and m["month"] != cur]
    active = len(completed_active)
    positive = sum(1 for m in completed_active if (m.get("net_pnl") or 0) > 0)
    net = round(sum(m.get("net_pnl") or 0.0 for m in completed_active), 2)
    share = (positive / active) if active else None
    rep = report.get("repeatability") or {}
    m2 = (tier2 or {}).get("metrics") or {}
    span = ((coverage.latest_ms - coverage.earliest_ms) / DAY_MS) if coverage and coverage.earliest_ms and coverage.latest_ms else None
    fills_per_day = (coverage.count / span) if coverage and span else None
    last_age = ((now_ms - coverage.latest_ms) / DAY_MS) if coverage and coverage.latest_ms else None
    # Drawdown and gains from the completed months' dollar series (same definition as discovery/metrics.py:
    # largest peak-to-trough fall of the cumulative monthly net). Computed here so hand-added wallets without a
    # Tier-2 metrics row get the same figure; the Tier-2 value is used when present and identical in definition.
    nets = [m.get("net_pnl") or 0.0 for m in completed_active]
    gains = m2.get("gains_total") if m2.get("gains_total") is not None else (round(sum(v for v in nets if v > 0), 2) if nets else None)
    mdd = m2.get("max_drawdown_usd") if m2.get("max_drawdown_usd") is not None else _max_drawdown(nets)
    dd_now = m2.get("drawdown_now_usd") if m2.get("drawdown_now_usd") is not None else _drawdown_now(nets)
    dd_ratio = (mdd / gains) if (mdd is not None and gains) else None
    flows_blocked = sum(1 for m in months if "external flows" in (m.get("equity_reason") or ""))
    risks = []
    if coverage and coverage.completeness == "truncated":
        risks.append("trade history incomplete (exchange did not return the oldest trades)")
    elif coverage and coverage.completeness == "possibly_truncated":
        risks.append("trade history may be incomplete")
    if coverage is not None and getattr(coverage, "coverage_complete", None) is False:
        risks.append(f"fill coverage incomplete: {len(getattr(coverage, 'gaps', []) or [])} unqueried gap(s)")
    if "POSITIONS_DONT_RECONCILE" in flags:
        risks.append("some trades missing (positions do not reconcile)")
    if fills_per_day is not None and fills_per_day > HF_FILLS_PER_DAY:
        risks.append(f"very high frequency: {fills_per_day:,.0f} fills/day (hard to copy, short history)")
    if any(f.startswith("UNREALISED_WARNING") for f in flags):
        risks.append("open positions warning at the latest month end")
    if flows_blocked:
        risks.append(f"{flows_blocked} month(s) with deposits/withdrawals above 50% of equity (Impact undefined)")
    if fit.get("status") == "ok" and fit.get("small_sample"):
        risks.append(f"equity fit based on only {fit.get('entries')} trades")
    if last_age is not None and last_age > 14:
        risks.append(f"no trade for {last_age:.0f} days")
    return {
        "active_months": active, "positive_months": positive, "positive_share": share, "positive_band": _share_band(share),
        "net_usd": net, "gains_usd": gains, "losses_usd": m2.get("losses_total"),
        "max_drawdown_usd": mdd, "drawdown_now_usd": dd_now, "drawdown_ratio": dd_ratio,
        "span_days": None if span is None else round(span, 1), "fills_per_day": None if fills_per_day is None else round(fills_per_day, 1),
        "completeness": coverage.completeness if coverage else None, "last_trade_days_ago": None if last_age is None else round(last_age, 1),
        "measured_months": rep.get("calculable_months") or 0, "median_impact_pct": rep.get("median_pct"),
        "fit_status": fit.get("status"), "fit_band": fit.get("band"), "copyable_share": fit.get("copyable_pct"),
        "typical_clip_usd": fit.get("typical_copy_usd"), "fit_entries": fit.get("entries"),
        "risks": risks,
    }


def _max_drawdown(nets: list) -> Optional[float]:
    if not nets:
        return None
    cum = peak = mdd = 0.0
    for v in nets:
        cum += v; peak = max(peak, cum); mdd = max(mdd, peak - cum)
    return round(mdd, 2)


def _drawdown_now(nets: list) -> Optional[float]:
    if not nets:
        return None
    cum = peak = 0.0
    for v in nets:
        cum += v; peak = max(peak, cum)
    return round(peak - cum, 2)


def bucket(ev: dict) -> tuple[str, str]:
    """Explicit rules, no score. Insufficient data is kept apart from poor results."""
    missing = []
    if ev["active_months"] < MIN_ACTIVE_MONTHS:
        missing.append(f"only {ev['active_months']} completed month(s) with trades (need {MIN_ACTIVE_MONTHS} to say anything)")
    if ev["span_days"] is None or ev["span_days"] < MIN_SPAN_DAYS:
        missing.append(f"trade history spans {ev['span_days'] or 0:.0f} days (need {MIN_SPAN_DAYS})")
    if missing:
        return INSUFFICIENT, "Insufficient data: " + "; ".join(missing) + "."
    if ev["net_usd"] <= 0:
        return POOR, f"Poor so far: net result {ev['net_usd']:+,.0f} USD over {ev['active_months']} completed months."
    if (ev["positive_share"] or 0) < POOR_POSITIVE_SHARE:
        return POOR, (f"Poor so far: positive in only {ev['positive_months']} of {ev['active_months']} completed months "
                      f"({ev['positive_share']:.0%}).")
    return CANDIDATE, (f"Positive in {ev['positive_months']} of {ev['active_months']} completed months ({ev['positive_share']:.0%}); "
                       f"net {ev['net_usd']:+,.0f} USD" + (f"; largest drop {ev['max_drawdown_usd']:,.0f} USD" if ev['max_drawdown_usd'] is not None else "")
                       + (f" = {ev['drawdown_ratio']:.0%} of gains" if ev['drawdown_ratio'] is not None else "") + ".")


def order_key(ev: dict):
    """Named components, in this order: positive-month share (desc), drawdown as a share of gains (asc, unknown last),
    copyable share at the entered equity (desc, unknown last). Printed on every row."""
    return (-(ev["positive_share"] or 0.0),
            ev["drawdown_ratio"] if ev["drawdown_ratio"] is not None else float("inf"),
            -(ev["copyable_share"] if ev["copyable_share"] is not None else -1.0))


def provisional_view(rows: list[dict]) -> dict:
    """rows = Manager rows for INDIVIDUAL wallets (vaults handled separately by the caller) with a full report."""
    cands, poor, insufficient = [], [], []
    for r in rows:
        ev = r["provisional"]
        b, why = bucket(ev)
        r["provisional"]["bucket"], r["provisional"]["why"] = b, why
        (cands if b == CANDIDATE else poor if b == POOR else insufficient).append(r)
    cands.sort(key=lambda r: order_key(r["provisional"]))
    for i, r in enumerate(cands, 1):
        ev = r["provisional"]
        r["provisional"]["rank"] = i
        r["provisional"]["rank_reason"] = (f"#{i}: positive-month share {ev['positive_share']:.0%}"
                                           + (f", largest drop {ev['drawdown_ratio']:.0%} of gains" if ev["drawdown_ratio"] is not None else ", drawdown share unknown")
                                           + (f", {ev['copyable_share']:.0%} of recent trades copyable" if ev["copyable_share"] is not None else ", equity fit pending"))
    poor.sort(key=lambda r: order_key(r["provisional"]))
    insufficient.sort(key=lambda r: (-r["provisional"]["active_months"], -(r["provisional"]["span_days"] or 0)))
    return {"label": LABEL, "rules": {"min_active_months": MIN_ACTIVE_MONTHS, "min_span_days": MIN_SPAN_DAYS,
                                      "poor_positive_share": POOR_POSITIVE_SHARE, "hf_fills_per_day": HF_FILLS_PER_DAY},
            "candidates": cands, "poor": poor, "insufficient": insufficient,
            "what_could_change": ["more completed months (one per calendar month)", "the first measured months (equity read at month start) from January 2027",
                                  "a different entered equity changes copyable share and typical clip", "re-check after exchange history gaps"]}
