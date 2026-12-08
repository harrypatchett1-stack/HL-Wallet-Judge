"""Read-only yield report for the copyability-first queue order (Harry, 2026-12-08).

Measures, from stored evidence only, whether the screen's tiers predict what a full check later finds - history
span, fills per day, measured months, completeness, 90-day copyable share and typical clip - and compares the
composition of the next-up wallets under the new order against the old longevity order. No API calls, no writes.
"""
from __future__ import annotations

import json
import statistics
from typing import Optional

from ..models import ROLE_VAULT
from ..store import Store
from . import pipeline as pl

DAY_MS = 86_400_000
TIERS = ("pass", "young", "small", "large", "short_window", "high_turnover", "unknown")


def _median(xs):
    xs = [x for x in xs if x is not None]
    return round(statistics.median(xs), 2) if xs else None


def observed_for(store: Store, address: str) -> Optional[dict]:
    """What a completed full check actually found for one wallet, or None if none has run."""
    t2 = store.tier2(address)
    if not t2:
        return None
    m = t2["metrics"]
    cov = store.coverage(address, "fills")
    span = ((cov.latest_ms - cov.earliest_ms) / DAY_MS) if cov and cov.earliest_ms and cov.latest_ms else None
    fits = {r[0]: json.loads(r[1]) for r in store.db.execute(
        "SELECT equity_value, data FROM copy_fit_cache WHERE wallet=? ORDER BY computed_ms DESC", (address,))}
    fit = next(iter(fits.values()), None)
    return {"span_days": None if span is None else round(span, 1),
            "fills_per_day": (round(cov.count / span, 1) if cov and span else None),
            "months_active": m.get("months_active"), "completeness": m.get("completeness"),
            "copyable_share": fit.get("copyable_pct") if fit else None,
            "typical_clip_usd": fit.get("typical_copy_usd") if fit else None,
            "fit_entries": fit.get("entries") if fit else None}


def yield_report(store: Store, top_n: int = 15) -> dict:
    """Per-tier medians of the observed outcomes for every individual wallet with a full check, plus the tier
    composition of the next `top_n` wallets under (a) the stored priority, (b) the old longevity formula and
    (c) the copyability formula - all recomputed in memory, nothing written."""
    cands = [c for c in store.candidates() if ROLE_VAULT not in c.role_set]
    tier_of, observed = {}, {}
    probes = store.probes()
    import time as _t
    now = int(_t.time() * 1000)
    for c in cands:
        t1 = store.tier1(c.address)
        tier_of[c.address] = pl.copyability_screen(t1["metrics"] if t1 else None, probes.get(c.address), now)["tier"]
        o = observed_for(store, c.address)
        if o:
            observed[c.address] = o
    per_tier = {}
    for t in TIERS:
        rows = [observed[a] for a in observed if tier_of[a] == t]
        per_tier[t] = {"checked": len(rows),
                       "median_span_days": _median([r["span_days"] for r in rows]),
                       "median_fills_per_day": _median([r["fills_per_day"] for r in rows]),
                       "median_months_active": _median([r["months_active"] for r in rows]),
                       "completeness": {k: sum(1 for r in rows if r["completeness"] == k) for k in ("complete", "possibly_truncated", "truncated")},
                       "median_copyable_share": _median([r["copyable_share"] for r in rows]),
                       "median_typical_clip_usd": _median([r["typical_clip_usd"] for r in rows])}
    # next-up composition under three orders (read-only recomputation)
    queued = [c for c in cands if c.status == "queued"]
    seeds = set(store.wallets())

    def score(c, order):
        import os
        prev = os.environ.get("WJ_QUEUE_ORDER")
        os.environ["WJ_QUEUE_ORDER"] = order
        try:
            s = store.sighting_summary(c.address)
            s["seed_counterparties"] = sum(1 for x in store.sightings(c.address, limit=2000)
                                           if x.source == "ws_trades" and json.loads(x.detail).get("seed_counterparties"))
            t1 = store.tier1(c.address)
            # what-if: band every wallet that has a proxy, regardless of the staged-rollout gate
            return pl.compute_priority(s, t1["metrics"] if t1 else None, pl.profile_label(s), seeds, c.role_set,
                                       tier1_fetched_ms=pl.ORDER_V2_SINCE_MS if t1 else None, probe=probes.get(c.address), now_ms=now)[0]
        finally:
            if prev is None:
                os.environ.pop("WJ_QUEUE_ORDER", None)
            else:
                os.environ["WJ_QUEUE_ORDER"] = prev

    def composition(addrs):
        return {t: sum(1 for a in addrs if tier_of[a] == t) for t in TIERS}
    stored = [c.address for c in sorted(queued, key=lambda c: (-c.priority, c.first_seen_ms))[:top_n]]
    longevity = [c.address for c in sorted(queued, key=lambda c: (-score(c, "longevity"), c.first_seen_ms))[:top_n]]
    copyab = [c.address for c in sorted(queued, key=lambda c: (-score(c, "copyability"), c.first_seen_ms))[:top_n]]
    banded = sum(1 for c in queued if pl.QUEUE_ORDER_VERSION in (c.priority_reasons or ""))
    return {"individual_wallets": len(cands), "queued": len(queued), "queued_banded": banded, "queued_legacy": len(queued) - banded,
            "probed": sum(1 for c in queued if c.address in probes), "demoted_short_window": sum(1 for c in queued if tier_of[c.address] == "short_window"),
            "checked": len(observed), "per_tier": per_tier, "queue_tiers": composition([c.address for c in queued]),
            "next_up": {"stored_priority": composition(stored), "longevity_order": composition(longevity), "copyability_order": composition(copyab)},
            "prediction": "pass: median span >= 60 days and typical clip >= $20 at the entered equity; high_turnover: < 7 days and < $5. Judge after 30 checked wallets."}
