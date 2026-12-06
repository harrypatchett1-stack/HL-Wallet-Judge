"""Tier 0 (labels, non-trader screening, priority), Tier 1 (one `portfolio` + an all-dex equity read),
Tier 2 (the existing full ingest + approved scoring), with daily caps that are never exceeded silently.

Nothing here is a quality score. Priority decides WHICH candidate gets budget next and carries its
reasons; evidence levels say how much there is to look at; the only automatic `screened_out` rules are
for non-traders, named and reversible.
"""
from __future__ import annotations

import json
import time
import traceback
import uuid
from typing import Callable, Optional

from ..config import Settings
from ..copying.sizing import SizingConfig
from ..ingest import ingest_wallet
from ..models import Candidate, CandidateEvent
from ..providers.hyperliquid import HyperliquidProvider, WeightLimiter, _f
from ..report import compute_reports
from ..store import Store
from .metrics import tier1_from_portfolio, tier2_from_fills

DAY_MS = 86_400_000
BACKOFF_MS = (3_600_000, 4 * 3_600_000, 24 * 3_600_000)   # then parked for the operator
STALE_EVALUATING_MS = 2 * 3_600_000
MM_PEAK_PER_MIN = 30             # labels only - a label never removes a candidate
MM_MANY_COINS, MM_AVG_PER_MIN = 10, 10
MM_BUCKET_SHARE = 0.20           # at most this share of a day's Tier-1 cap goes to market-maker-like wallets


class MeteredLimiter(WeightLimiter):
    """The existing limiter, plus a running total of weight actually charged - so runs report real cost."""

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.total = 0.0

    def acquire(self, weight: float) -> None:
        super().acquire(weight)
        self.total += weight

    def charge_extra(self, weight: float) -> None:
        super().charge_extra(weight)
        self.total += max(0.0, weight)


class CachedDexProvider(HyperliquidProvider):
    """The stock provider re-fetches the HIP-3 dex list (`perpDexs`, weight 20) on EVERY all-dex equity read.
    Measured 2026-12-06: that made Tier 1 cost 62 weight per wallet instead of 42. The list changes rarely,
    so the pipeline's provider caches it for the run. Scoped here on purpose - ingest is left untouched."""

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self._dexes: Optional[list[str]] = None

    def perp_dexes(self) -> list[str]:
        if self._dexes is None:
            self._dexes = super().perp_dexes()
        return self._dexes


def _event(store: Store, c: Candidate, kind: str, frm: str, to: str, detail: str, now_ms: int, actor: str = "pipeline"):
    store.add_candidate_event(CandidateEvent(now_ms, c.address, kind, frm, to, actor, detail))


def _set(store: Store, c: Candidate, now_ms: int, **changes) -> Candidate:
    new = Candidate(**{**c.__dict__, **changes})
    if "status" in changes and changes["status"] != c.status:
        _event(store, c, "status", c.status, changes["status"], changes.get("last_error", ""), now_ms)
    store.put_candidate(new)
    return new


# ---- tier 0 ------------------------------------------------------------------------------------
def profile_label(summary: dict) -> str:
    peak, coins, buckets, total = summary.get("peak_per_minute") or 0, summary.get("distinct_coins") or 0, \
        summary.get("buckets") or 0, summary.get("total_count") or 0
    avg = total / buckets if buckets else 0
    if peak >= MM_PEAK_PER_MIN or (coins >= MM_MANY_COINS and avg >= MM_AVG_PER_MIN):
        return "market-maker-like"
    return ""


def compute_priority(summary: dict, tier1: Optional[dict], profile: str, seeds: set) -> tuple[float, list[str]]:
    """Queue ORDER with reasons. Explicitly not quality: longevity and evidence first, because those are
    the wallets whose consistency can actually be judged; recency and seed proximity break ties."""
    score, why = 0.0, []
    if any(s in ("vault",) for s in summary.get("sources", [])):
        score += 2; why.append("vault leader (public track record)")
    seeds_hit = summary.get("seed_counterparties", 0)
    if seeds_hit:
        score += 3; why.append(f"counterparty of {seeds_hit} seed trade(s)")
    coins = summary.get("distinct_coins") or 0
    if coins:
        add = min(coins, 3); score += add; why.append(f"seen on {coins} coin(s)")
    days = summary.get("distinct_days") or 0
    if days >= 2:
        score += 1; why.append(f"seen on {days} day(s)")
    if tier1:
        m = tier1.get("months_active") or 0
        if m:
            add = min(m / 6.0, 3.0); score += add; why.append(f"{m} active month(s) in the exchange P&L series (proxy)")
        if tier1.get("evidence_level") == "adequate":
            score += 2; why.append("adequate longevity evidence (proxy)")
        if (tier1.get("drawdown_now_usd") or 0) > 0 and m >= 6:
            why.append("currently in a drawdown with a long record - review, don't skip")
    if profile == "market-maker-like":
        score -= 3; why.append("market-maker-like activity: deprioritised, not excluded")
    return round(score, 2), why


def refresh_tier0(store: Store, settings: Settings, seeds: set, now_ms: int, addresses: Optional[list[str]] = None) -> int:
    """Re-derive profile + priority for candidates from their kept sightings. Touches no decision."""
    n = 0
    cands = [store.candidate(a) for a in addresses] if addresses else store.candidates()
    for c in cands:
        if c is None:
            continue
        s = store.sighting_summary(c.address)
        s["seed_counterparties"] = sum(1 for x in store.sightings(c.address, limit=2000)
                                       if x.source == "ws_trades" and json.loads(x.detail).get("seed_counterparties"))
        t1 = store.tier1(c.address)
        profile = profile_label(s)
        prio, why = compute_priority(s, t1["metrics"] if t1 else None, profile, seeds)
        changes = {"profile": profile, "priority": prio, "priority_reasons": "; ".join(why)}
        if c.status == "new":
            changes["status"] = "tier1_pending"
        _set(store, c, now_ms, **changes)
        n += 1
    return n


# ---- tier 1 ------------------------------------------------------------------------------------
def tier1_one(store: Store, provider: HyperliquidProvider, limiter: MeteredLimiter, c: Candidate, now_ms: int) -> Candidate:
    before = limiter.total
    try:
        portfolio = provider.post({"type": "portfolio", "user": c.address}) or []
        eq = provider.current_equity(c.address)        # all-dex basis, same as the Impact denominator
        metrics = tier1_from_portfolio(portfolio, now_ms, account_value=eq.account_value)
        weight = limiter.total - before
        store.put_tier1(c.address, {"portfolio_series": [k for k, _ in portfolio] if isinstance(portfolio, list) else list(portfolio)},
                        metrics, weight, now_ms)
        # the ONLY automatic screen besides is_vault: an account with no life at all is not a trader
        if (metrics.get("account_age_weeks") or 0) <= 1 and not metrics.get("months_active") and (eq.account_value or 0) <= 0:
            c = _set(store, c, now_ms, status="screened_out", screen_rule="empty_account", evidence_level="none",
                     last_error="", attempts=0)
            _event(store, c, "screen", "tier1_pending", "screened_out", "empty_account: no P&L history and zero equity", now_ms)
            return c
        return _set(store, c, now_ms, status="tier1_done", evidence_level=metrics["evidence_level"], last_error="", attempts=0)
    except Exception as e:  # noqa: BLE001 - one wallet failing must not stop the run
        return _fail(store, c, now_ms, f"tier1: {type(e).__name__}: {e}")


def _fail(store: Store, c: Candidate, now_ms: int, err: str) -> Candidate:
    attempts = c.attempts + 1
    if attempts > len(BACKOFF_MS):
        return _set(store, c, now_ms, status="failed", last_error=err + " (parked: retries exhausted)", attempts=attempts,
                    next_due_ms=0)
    return _set(store, c, now_ms, status="failed", last_error=err, attempts=attempts,
                next_due_ms=now_ms + BACKOFF_MS[attempts - 1])


# ---- tier 2 ------------------------------------------------------------------------------------
def tier2_one(store: Store, provider: HyperliquidProvider, c: Candidate, now_ms: int) -> Candidate:
    c = _set(store, c, now_ms, status="evaluating")
    try:
        ingest_wallet(provider, store, c.address, now_ms)
        rep = compute_reports(store, provider, SizingConfig(), "historical", wallets=[c.address], now_ms=now_ms)[0]
        store.put_report_cache(c.address, rep, now_ms)
        cov = store.coverage(c.address, "fills")
        m = tier2_from_fills(store.fills(c.address), store.funding(c.address), now_ms,
                             history_from_ms=cov.earliest_ms if cov else None, completeness=cov.completeness if cov else None)
        store.put_tier2(c.address, m, now_ms)
        return _set(store, c, now_ms, status="evaluated", evidence_level=m["evidence_level"], last_error="", attempts=0)
    except Exception as e:  # noqa: BLE001
        return _fail(store, c, now_ms, f"tier2: {type(e).__name__}: {e}\n{traceback.format_exc()[-400:]}")


# ---- the scheduled run -------------------------------------------------------------------------
def recover_stale(store: Store, now_ms: int) -> int:
    n = 0
    for c in store.candidates(status="evaluating"):
        ev = store.candidate_events(c.address, limit=1)
        last = ev[0].time_ms if ev else 0
        if now_ms - last > STALE_EVALUATING_MS:
            _set(store, c, now_ms, status="queued", last_error="recovered: evaluating for >2h (previous run died)")
            n += 1
    return n


def _due(c: Candidate, now_ms: int) -> bool:
    return c.next_due_ms == 0 or c.next_due_ms <= now_ms


def run_pipeline(store: Store, settings: Settings, provider: Optional[HyperliquidProvider] = None,
                 tier1_cap: Optional[int] = None, tier2_cap: Optional[int] = None, now_ms: Optional[int] = None,
                 log: Callable[[str], None] = lambda m: None) -> dict:
    """One bounded run. Caps are per UTC day across all runs (run_log is the ledger), configurable, and a
    cap being reached is logged with the backlog - never silent."""
    now_ms = now_ms or int(time.time() * 1000)
    day0 = now_ms - now_ms % DAY_MS
    limiter = MeteredLimiter()
    provider = provider or CachedDexProvider(limiter=limiter)
    if getattr(provider, "limiter", None) is not limiter:
        limiter = provider.limiter if isinstance(provider.limiter, MeteredLimiter) else limiter
    t1_cap = settings.tier1_daily_cap if tier1_cap is None else tier1_cap
    t2_cap = settings.tier2_daily_cap if tier2_cap is None else tier2_cap
    seeds = set(store.wallets())
    run_id = f"run-{uuid.uuid4().hex[:10]}"
    # The cap ledger is keyed by the run's OWN clock (now_ms), so "today" means the same thing to the caps
    # as to the data; wall-clock is kept separately for the measured runtime.
    started, wall0 = now_ms, time.time()
    out = {"run_id": run_id, "recovered": recover_stale(store, now_ms), "tier0": 0, "tier1": 0, "tier2": 0,
           "failures": 0, "screened_out": 0, "cap_hit": [], "backlog": {}, "api_weight": 0.0}

    out["tier0"] = refresh_tier0(store, settings, seeds, now_ms)

    # ---- tier 1, with the market-maker bucket capped so it can't starve the rest
    done_today, _ = store.day_counts("tier1", day0)
    room = max(0, t1_cap - done_today)
    pending = [c for c in store.candidates(status="tier1_pending") if _due(c, now_ms)]
    retry = [c for c in store.candidates(status="failed") if _due(c, now_ms) and c.last_error.startswith("tier1") and c.attempts <= len(BACKOFF_MS)]
    queue = pending + retry
    mm_room = int(t1_cap * MM_BUCKET_SHARE)
    mm_done = 0
    for c in queue:
        if room <= 0:
            out["cap_hit"].append("tier1"); break
        if c.profile == "market-maker-like":
            if mm_done >= mm_room:
                continue
            mm_done += 1
        c2 = tier1_one(store, provider, limiter, c, now_ms)
        out["tier1"] += 1; room -= 1
        if c2.status == "failed":
            out["failures"] += 1
        elif c2.status == "screened_out":
            out["screened_out"] += 1
    out["backlog"]["tier1_pending"] = len([c for c in store.candidates(status="tier1_pending")])
    refresh_tier0(store, settings, seeds, now_ms, addresses=[c.address for c in queue[:out["tier1"]]])

    # ---- queue for tier 2: tier1_done by priority, plus explicit operator queueing
    for c in store.candidates(status="tier1_done"):
        _set(store, c, now_ms, status="queued")

    done_today, _ = store.day_counts("tier2", day0)
    room = max(0, t2_cap - done_today)
    q = [c for c in store.candidates(status="queued", order="priority DESC, first_seen_ms ASC") if _due(c, now_ms)]
    for c in q:
        if room <= 0:
            out["cap_hit"].append("tier2"); break
        log(f"tier2 {c.address[:10]} (priority {c.priority}: {c.priority_reasons})")
        c2 = tier2_one(store, provider, c, now_ms)
        out["tier2"] += 1; room -= 1
        if c2.status == "failed":
            out["failures"] += 1
    out["backlog"]["queued"] = len(store.candidates(status="queued"))
    out["api_weight"] = round(limiter.total, 1)
    out["runtime_s"] = round(time.time() - wall0, 1)
    ended = started + int(out["runtime_s"] * 1000)
    # one ledger row per tier so the daily caps can be enforced across runs
    store.put_run(run_id + "-t1", "tier1", started, ended, out["tier1"], 0, 0.0, out["backlog"]["tier1_pending"], "tier1" in out["cap_hit"], {})
    store.put_run(run_id + "-t2", "tier2", started, ended, out["tier2"], 0, 0.0, out["backlog"]["queued"], "tier2" in out["cap_hit"], {})
    store.put_run(run_id, "pipeline", started, ended, out["tier1"] + out["tier2"], out["failures"], out["api_weight"],
                  sum(out["backlog"].values()), bool(out["cap_hit"]), out)
    if out["cap_hit"]:
        log(f"cap reached for {out['cap_hit']}; backlog {out['backlog']}")
    return out


def set_decision(store: Store, address: str, decision: str, note: str, now_ms: Optional[int] = None) -> Candidate:
    """Operator-only field. Never changes pipeline status."""
    now_ms = now_ms or int(time.time() * 1000)
    if decision not in ("undecided", "shortlisted", "watching", "rejected"):
        raise ValueError("decision must be undecided, shortlisted, watching or rejected")
    c = store.candidate(address)
    if c is None:
        raise ValueError("unknown candidate")
    _event(store, c, "decision", c.decision, decision, note, now_ms, actor="operator")
    return _set(store, c, now_ms, decision=decision, decision_note=note, decision_ms=now_ms)


def unscreen(store: Store, address: str, now_ms: Optional[int] = None) -> Candidate:
    """Reverse an automatic screen: back to tier1_pending with the rule cleared."""
    now_ms = now_ms or int(time.time() * 1000)
    c = store.candidate(address)
    if c is None or c.status != "screened_out":
        raise ValueError("candidate is not screened out")
    _event(store, c, "screen", c.screen_rule, "", "operator reversed the screen", now_ms, actor="operator")
    return _set(store, c, now_ms, status="tier1_pending", screen_rule="")


def queue_now(store: Store, address: str, now_ms: Optional[int] = None) -> Candidate:
    """Operator: evaluate this one next (skips Tier 1 if not done; still counts against the Tier-2 cap)."""
    now_ms = now_ms or int(time.time() * 1000)
    c = store.candidate(address)
    if c is None:
        raise ValueError("unknown candidate")
    return _set(store, c, now_ms, status="queued", priority=max(c.priority, 99.0),
                priority_reasons="operator requested evaluation; " + c.priority_reasons, next_due_ms=0)
