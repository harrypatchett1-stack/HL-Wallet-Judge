"""Tier 0 (labels, non-trader screening, priority), Tier 1 (one `portfolio` + an all-dex equity read),
Tier 2 (the existing full ingest + approved scoring), with daily caps that are never exceeded silently.

Nothing here is a quality score. Priority decides WHICH candidate gets budget next and carries its
reasons; evidence levels say how much there is to look at; the only automatic `screened_out` rules are
for non-traders, named and reversible.
"""
from __future__ import annotations

import json
import math
import os
import time
import traceback
import uuid
from typing import Callable, Optional

from ..config import Settings
from ..copying.sizing import SizingConfig
from ..ingest import ingest_wallet
from ..models import ROLE_LEADER, ROLE_VAULT, ROLE_WALLET, Candidate, CandidateEvent, VaultLink
from ..providers.hyperliquid import HyperliquidProvider, WeightLimiter, _f
from ..report import compute_reports
from ..store import Store
from .metrics import SCOPE_PERSONAL, SCOPE_VAULT, tier1_from_portfolio, tier2_from_fills
from .sources import add_role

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


# ---- queue priority --------------------------------------------------------------------------------
# Base-score terms. Every term compute_priority can add is listed here so the bound below is tied to the
# formula itself (tests assert the sum), not to a sampled grid.
BASE_TERMS = {"vault_entity": 2.0, "seed": 3.0, "coins_max": 3.0, "days": 1.0, "months_max": 3.0, "adequate": 2.0,
              "market_maker": -3.0}
WALLET_BASE_MAX = BASE_TERMS["seed"] + BASE_TERMS["coins_max"] + BASE_TERMS["days"] + BASE_TERMS["months_max"] + BASE_TERMS["adequate"]   # 12
WALLET_BASE_MIN = BASE_TERMS["market_maker"]                                                                                           # -3

# ---- copyability-first queue order (Harry, 2026-12-08; staged rollout) -----------------------------------
# RANKING ONLY. Adds a band to a wallet's priority; never removes a candidate, never changes eligibility, the
# reserved caps, the 6-month bar or scoring, and fetches nothing - the inputs are Tier-1 proxies already stored.
# The cutoffs are UNVALIDATED queue-ordering heuristics (a turnover proxy and an equity band), not evidence of
# copyability; `discover-yield-report` measures whether they predict history span and clip size.
# Staged rollout: only wallets whose priority is (re)computed from now on get a band; legacy rows keep their
# old 0-12 values and sort below any banded wallet. No bulk re-prioritisation is performed.
SCREEN_EQUITY_LO, SCREEN_EQUITY_HI = 5_000.0, 2_000_000.0
SCREEN_MIN_MONTHS = 6
SCREEN_MAX_TURNOVER = 50.0                 # lifetime volume / active proxy months / equity, per month (proxy!)
SCREEN_MIN_EQUITY_ASSESSABLE = 1_000.0
TIER_BAND = {"pass": 400.0, "young": 300.0, "small": 200.0, "large": 200.0, "high_turnover": 0.0, "unknown": 0.0,
             "short_window": 0.0}
# Window probe (2026-12-09). Replay on the first 14 discovery-checked wallets: "oldest available perp fill is less
# than 60 days old" identified every window-capped high-frequency wallet (9/9) with no false positives (5/5
# long-history wallets kept). A probed wallet whose window is short is DEMOTED to band 0 (ordering only - it stays
# queued, is never excluded, and the Tier-2 guard and evidence rules are unchanged). Unprobed wallets keep their tier.
SHORT_WINDOW_DAYS = 60
PROBE_PER_RUN = int(os.environ.get("WJ_PROBE_PER_RUN", "60"))      # ~120 weight each; the whole screened backlog in ~4 runs
PROBE_MIN_BAND = 200.0                                               # only wallets the screen already ranks (pass/young/small/large)
OPERATOR_PRIORITY_V2 = 1000.0              # "Evaluate next" must exceed the maximum possible wallet priority
OPERATOR_PRIORITY_V1 = 99.0                # the pre-change value, kept for the longevity order
QUEUE_ORDER_VERSION = "order-v2-copyability"
WALLET_PRIORITY_MAX = max(TIER_BAND.values()) + WALLET_BASE_MAX                                   # 412
# Staged rollout gate: only a wallet whose Tier-1 proxy was fetched at/after this instant is banded. The daily
# Tier-0 refresh rewrites every candidate's priority each run (pre-existing behaviour), so without this gate the
# first cycle would band all 3,750 legacy rows - the bulk change Harry has not authorised. Moving this constant
# back (or an explicitly approved re-prioritisation) is how legacy rows would be brought in later.
ORDER_V2_SINCE_MS = 1_796_740_000_000        # 2026-12-08T14:26:40Z


def queue_order() -> str:
    """'copyability' (default) or 'longevity' (the pre-2026-12-08 formula). WJ_QUEUE_ORDER switches it: instant rollback."""
    v = os.environ.get("WJ_QUEUE_ORDER", "copyability").strip().lower()
    return v if v in ("copyability", "longevity") else "copyability"


def operator_priority() -> float:
    return OPERATOR_PRIORITY_V2 if queue_order() == "copyability" else OPERATOR_PRIORITY_V1


def _num(x) -> Optional[float]:
    """Strict numeric read for proxy fields: int/float (not bool) or a numeric string, finite, >= 0. Anything else -> None,
    so a missing, null, negative or malformed value can never masquerade as 'low'."""
    if isinstance(x, bool) or x is None:
        return None
    if isinstance(x, str):
        try:
            x = float(x.strip())
        except ValueError:
            return None
    if not isinstance(x, (int, float)):
        return None
    x = float(x)
    if math.isnan(x) or math.isinf(x) or x < 0:
        return None
    return x


def window_probe(provider, limiter, address: str, now_ms: int) -> Optional[dict]:
    """One userFillsByTime page from t=0: the exchange's OLDEST available fills. Returns the first available perp
    fill's age and the page's span, or None when the request failed (nothing stored; retried next run)."""
    w0 = float(getattr(limiter, "total", 0.0) or 0.0)
    page = provider.post({"type": "userFillsByTime", "user": address, "startTime": 0}) or []
    perp = [int(r["time"]) for r in page if r.get("time") and not (str(r.get("coin", "")).startswith(("@", "#")) or "/" in str(r.get("coin", "")))]
    return {"first_available_ms": min(perp) if perp else None, "page_rows": len(page), "perp_rows": len(perp),
            "page_span_ms": (max(perp) - min(perp)) if perp else None,
            "api_weight": float(getattr(limiter, "total", 0.0) or 0.0) - w0, "probed_ms": now_ms}


def probe_says_short(probe: Optional[dict], now_ms: int) -> Optional[bool]:
    """True = the oldest available perp fill is younger than SHORT_WINDOW_DAYS (window-capped or brand new);
    False = older; None = no usable probe (not probed, request failed, or no perp fills on the page)."""
    if not probe or not probe.get("first_available_ms"):
        return None
    return (now_ms - int(probe["first_available_ms"])) < SHORT_WINDOW_DAYS * DAY_MS


def copyability_screen(tier1: Optional[dict], probe: Optional[dict] = None, now_ms: Optional[int] = None) -> dict:
    """Zero-API read of the Tier-1 proxies -> {"tier", "reason", signals}.
       pass           equity $5k-$2M, >= 6 proxy months, turnover proxy <= 50x/month
       young          turnover + equity ok, 1-5 proxy months
       small          turnover + months ok, equity $1k-$5k
       large          turnover + months ok, equity > $2M
       high_turnover  turnover proxy > 50x/month (a frequency PROXY, not a measurement of trading style)
       unknown        not assessable: no Tier 1, may include vault P&L, equity missing/invalid/< $1k, volume
                      missing/invalid/zero, months missing or 0 -> no band, no penalty."""
    base = _screen_from_tier1(tier1)
    short = probe_says_short(probe, now_ms or int(time.time() * 1000))
    if short and base["tier"] in ("pass", "young", "small", "large"):
        age = (now_ms or int(time.time() * 1000)) - int(probe["first_available_ms"])
        return {**base, "tier": "short_window", "screen_tier": base["tier"],
                "reason": f"demoted from {base['tier']}: probe shows the exchange's oldest available fill is only "
                          f"{age / DAY_MS:.1f} days old ({probe.get('perp_rows')} perp fills on the first page) - short window / high frequency"}
    if probe and short is False:
        base = {**base, "probe_days": round(((now_ms or int(time.time() * 1000)) - int(probe["first_available_ms"])) / DAY_MS, 1)}
    return base


def _screen_from_tier1(tier1: Optional[dict]) -> dict:
    if not tier1:
        return {"tier": "unknown", "reason": "not assessable: no Tier-1 proxy"}
    if tier1.get("may_include_vault_pnl"):
        return {"tier": "unknown", "reason": "not assessable: proxy may include vault P&L"}
    eq, vol, months = _num(tier1.get("account_value_usd")), _num(tier1.get("lifetime_volume_usd")), _num(tier1.get("months_active"))
    sig = {"equity": eq, "volume": vol, "months": None if months is None else int(months)}
    if eq is None or eq < SCREEN_MIN_EQUITY_ASSESSABLE:
        return {**sig, "tier": "unknown", "reason": "not assessable: equity missing, invalid or below $1k"}
    if vol is None:
        return {**sig, "tier": "unknown", "reason": "not assessable: lifetime volume missing or invalid"}
    if months is None or months < 1:
        return {**sig, "tier": "unknown", "reason": "not assessable: no active proxy months"}
    if vol == 0:
        return {**sig, "tier": "unknown", "reason": "not assessable: no volume recorded despite active months"}
    months = int(months)
    turnover = vol / months / eq
    sig["turnover"] = round(turnover, 1)
    if turnover > SCREEN_MAX_TURNOVER:
        return {**sig, "tier": "high_turnover", "reason": f"turnover proxy {turnover:,.0f}x equity/month (> {SCREEN_MAX_TURNOVER:g}x)"}
    in_band = SCREEN_EQUITY_LO <= eq <= SCREEN_EQUITY_HI
    if in_band and months >= SCREEN_MIN_MONTHS:
        return {**sig, "tier": "pass", "reason": f"turnover proxy {turnover:,.1f}x/month, equity ${eq:,.0f}, {months} proxy months"}
    if in_band:
        return {**sig, "tier": "young", "reason": f"turnover proxy ok, equity ok, only {months} proxy month(s)"}
    if months >= SCREEN_MIN_MONTHS and eq < SCREEN_EQUITY_LO:
        return {**sig, "tier": "small", "reason": f"turnover proxy ok, equity ${eq:,.0f} below ${SCREEN_EQUITY_LO:,.0f}"}
    if months >= SCREEN_MIN_MONTHS:
        return {**sig, "tier": "large", "reason": f"turnover proxy ok, equity ${eq:,.0f} above ${SCREEN_EQUITY_HI:,.0f}"}
    return {**sig, "tier": "unknown", "reason": f"turnover proxy ok but equity out of band and only {months} proxy month(s)"}


def compute_priority(summary: dict, tier1: Optional[dict], profile: str, seeds: set,
                     roles: frozenset = frozenset(), tier1_fetched_ms: Optional[int] = None,
                     force_band: bool = False, probe: Optional[dict] = None, now_ms: Optional[int] = None) -> tuple[float, list[str]]:
    """Queue ORDER with reasons. Explicitly not quality: longevity and evidence first, because those are
    the wallets whose consistency can actually be judged; recency and seed proximity break ties.
    The "public track record" bonus goes to the VAULT entity (the account that trades), never to a
    leader address, whose portfolio series may include vault P&L (Harry, 2026-12-06).
    Under the copyability order (2026-12-08) an individual wallet's score is base + tier band; see TIER_BAND."""
    score, why = 0.0, []
    if ROLE_VAULT in roles:
        score += BASE_TERMS["vault_entity"]; why.append("vault entity (pooled account with a public track record)")
    if ROLE_LEADER in roles and ROLE_VAULT not in roles:
        why.append("leads a vault: its own P&L series may include vault P&L, no track-record bonus")
    seeds_hit = summary.get("seed_counterparties", 0)
    if seeds_hit:
        score += BASE_TERMS["seed"]; why.append(f"counterparty of {seeds_hit} seed trade(s)")
    coins = summary.get("distinct_coins") or 0
    if coins:
        add = min(coins, BASE_TERMS["coins_max"]); score += add; why.append(f"seen on {coins} coin(s)")
    days = summary.get("distinct_days") or 0
    if days >= 2:
        score += BASE_TERMS["days"]; why.append(f"seen on {days} day(s)")
    if tier1 and not tier1.get("may_include_vault_pnl"):
        m = tier1.get("months_active") or 0
        if m:
            add = min(m / 6.0, BASE_TERMS["months_max"]); score += add; why.append(f"{m} active month(s) in the exchange P&L series (proxy)")
        if tier1.get("evidence_level") == "adequate":
            score += BASE_TERMS["adequate"]; why.append("adequate longevity evidence (proxy)")
        # Fix 2026-12-07: this check lived in the leader branch below, where `m` is never assigned, and
        # crashed the whole run for any leader whose proxy series showed a drawdown (10 of 23 did).
        if (tier1.get("drawdown_now_usd") or 0) > 0 and m >= 6:
            why.append("currently in a drawdown with a long record - review, don't skip")
    elif tier1 and tier1.get("may_include_vault_pnl"):
        why.append("longevity proxy not credited: may include vault P&L")
    if profile == "market-maker-like":
        score += BASE_TERMS["market_maker"]; why.append("market-maker-like activity: deprioritised, not excluded")
    # Copyability-first order, individual-wallet track only. Vault entities keep today's order inside their own
    # reserved budget. The band is added, never subtracted: no wallet sorts lower than it does today.
    banded = force_band or (tier1_fetched_ms is not None and tier1_fetched_ms >= ORDER_V2_SINCE_MS)
    if ROLE_VAULT not in roles and queue_order() == "copyability" and banded:
        sc = copyability_screen(tier1, probe, now_ms)
        band = TIER_BAND[sc["tier"]]
        score += band
        why.append(f"copyability screen: {sc['tier']} (band +{band:g}) - {sc['reason']}")
        why.append(QUEUE_ORDER_VERSION)
    return round(score, 2), why


def refresh_tier0(store: Store, settings: Settings, seeds: set, now_ms: int, addresses: Optional[list[str]] = None) -> int:
    """Re-derive profile + priority for candidates from their kept sightings. Touches no decision."""
    n = 0
    optin = store.optin_addresses()          # legacy wallets Harry opted into the banded order (durable across refreshes)
    probes = store.probes()
    # `addresses=None` means every candidate (explicit maintenance); an EMPTY list means nobody. Before 2026-12-08
    # an empty Tier-1 batch (e.g. --tier1-cap 0) fell through to "everyone" and silently rewrote every priority.
    cands = store.candidates() if addresses is None else [store.candidate(a) for a in addresses]
    for c in cands:
        if c is None:
            continue
        s = store.sighting_summary(c.address)
        s["seed_counterparties"] = sum(1 for x in store.sightings(c.address, limit=2000)
                                       if x.source == "ws_trades" and json.loads(x.detail).get("seed_counterparties"))
        t1 = store.tier1(c.address)
        profile = profile_label(s)
        prio, why = compute_priority(s, t1["metrics"] if t1 else None, profile, seeds, c.role_set,
                                     tier1_fetched_ms=t1["fetched_ms"] if t1 else None, force_band=c.address in optin,
                                     probe=probes.get(c.address), now_ms=now_ms)
        changes = {"profile": profile, "priority": prio, "priority_reasons": "; ".join(why)}
        if c.status == "new":
            changes["status"] = "tier1_pending"
        if "ws_trades" in s.get("sources", []) and ROLE_VAULT not in c.role_set and ROLE_WALLET not in c.role_set:
            c = add_role(store, c.address, ROLE_WALLET, now_ms, "own perp trades observed on the trades feed")
        _set(store, c, now_ms, **changes)
        n += 1
    return n


# ---- tier 1 ------------------------------------------------------------------------------------
def _record_vault_details(store: Store, c: Candidate, d: dict, now_ms: int) -> None:
    """vaultDetails is a second, richer observation of the same relationship: keep it with its own provenance."""
    leader = str(d.get("leader") or "").lower()
    if not leader:
        return
    rel = d.get("relationship") or {}
    data = rel.get("data") or {}
    children = data.get("childAddresses") or []
    rel_type = str(rel.get("type") or "normal")
    if children and rel_type == "normal":
        rel_type = "parent"
    store.put_vault_link(VaultLink(c.address, leader, rel_type, str(data.get("parentAddress") or "").lower(),
                                   json.dumps([str(x).lower() for x in children]), str(d.get("name") or ""), 0, 0.0,
                                   bool(d.get("isClosed")), len(d.get("followers") or []),
                                   float(d.get("leaderFraction") or -1), float(d.get("leaderCommission") or -1),
                                   source="vault_details", observed_ms=now_ms))
    add_role(store, leader, ROLE_LEADER, now_ms, f"leads vault {c.address[:10]} (vaultDetails)")


def tier1_one(store: Store, provider: HyperliquidProvider, limiter: MeteredLimiter, c: Candidate, now_ms: int) -> Candidate:
    before = limiter.total
    try:
        roles = c.role_set
        if ROLE_VAULT in roles:
            # The vault's OWN series: pooled-account performance. Labelled as such, never the leader's.
            d = provider.post({"type": "vaultDetails", "vaultAddress": c.address}) or {}
            _record_vault_details(store, c, d, now_ms)
            portfolio = d.get("portfolio") or provider.post({"type": "portfolio", "user": c.address}) or []
            eq = provider.current_equity(c.address)
            metrics = tier1_from_portfolio(portfolio, now_ms, account_value=eq.account_value, scope=SCOPE_VAULT)
            payload = {"vault_details_keys": sorted(d.keys()), "leader": d.get("leader"), "followers": len(d.get("followers") or [])}
        else:
            portfolio = provider.post({"type": "portfolio", "user": c.address}) or []
            eq = provider.current_equity(c.address)        # all-dex basis, same as the Impact denominator
            metrics = tier1_from_portfolio(portfolio, now_ms, account_value=eq.account_value, scope=SCOPE_PERSONAL,
                                           may_include_vault_pnl=ROLE_LEADER in roles)
            payload = {"portfolio_series": [k for k, _ in portfolio] if isinstance(portfolio, list) else list(portfolio)}
        weight = limiter.total - before
        store.put_tier1(c.address, payload, metrics, weight, now_ms)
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
PAGE = 2000
RECENT_MS = 90 * 86_400_000


def perp_activity_check(provider: HyperliquidProvider, limiter: MeteredLimiter, address: str, now_ms: int) -> dict:
    """Does this address have perp activity OF ITS OWN? Authoritative for whether a Tier-2 slot is spent.

    Scope verified 2026-12-06: one userFillsByTime page from t=0 returns fills across the main perp dex AND
    the HIP-3 dexes (coins like `xyz:NVDA`); spot (`@n`, `A/B`) and prediction markets (`#n`) are excluded by
    Fill.is_perp. A full first page with zero perp fills (an early spot-only history) triggers one page from
    the last 90 days; a main-dex clearinghouse read adds live positions. Every signal and the deciding one
    are returned so the decision can be audited."""
    before = limiter.total
    def perp_count(rows):
        return sum(1 for r in rows if not (str(r.get("coin", "")).startswith(("@", "#")) or "/" in str(r.get("coin", ""))))
    page1 = provider.post({"type": "userFillsByTime", "user": address, "startTime": 0}) or []
    out = {"page1_fills": len(page1), "page1_perp": perp_count(page1), "recent_perp": None, "live_positions": None}
    if out["page1_perp"] > 0:
        out["decided_by"] = "page1_perp"
    else:
        if len(page1) >= PAGE:
            recent = provider.post({"type": "userFillsByTime", "user": address, "startTime": now_ms - RECENT_MS}) or []
            out["recent_perp"] = perp_count(recent)
        st = provider.post({"type": "clearinghouseState", "user": address}) or {}
        out["live_positions"] = len(st.get("assetPositions") or [])
        if out["recent_perp"]:
            out["decided_by"] = "recent_perp"
        elif out["live_positions"]:
            out["decided_by"] = "live_positions"
        else:
            out["decided_by"] = "none"
    out["eligible"] = out["decided_by"] != "none"
    out["weight"] = round(limiter.total - before, 1)
    return out


def tier2_one(store: Store, provider: HyperliquidProvider, c: Candidate, now_ms: int,
              limiter: Optional[MeteredLimiter] = None) -> Candidate:
    limiter = limiter or (provider.limiter if isinstance(provider.limiter, MeteredLimiter) else MeteredLimiter())
    # ---- the guard runs BEFORE the slot is consumed, and its verdict is logged either way
    try:
        chk = perp_activity_check(provider, limiter, c.address, now_ms)
    except Exception as e:  # noqa: BLE001
        return _fail(store, c, now_ms, f"tier2 guard: {type(e).__name__}: {e}")
    if not chk["eligible"]:
        vaults = [v for v in store.vault_links(c.address) if v.leader_address == c.address]
        hint = (" trading observed only on vault(s) " + ", ".join(sorted({v.vault_address[:10] for v in vaults}))
                + ": evaluate the vault entity instead") if vaults else ""
        detail = f"slot NOT consumed: no own perp activity {json.dumps(chk)}.{hint}"
        _event(store, c, "guard", c.status, "no_perp_fills", detail, now_ms)
        return _set(store, c, now_ms, status="no_perp_fills", evidence_level="none", last_error="", attempts=0)
    _event(store, c, "guard", c.status, "evaluating", f"slot consumed: own perp activity {json.dumps(chk)}", now_ms)
    if ROLE_VAULT not in c.role_set:
        add_role(store, c.address, ROLE_WALLET, now_ms, f"own perp activity confirmed by the Tier-2 guard ({chk['decided_by']})")
        c = store.candidate(c.address)
    scope = SCOPE_VAULT if ROLE_VAULT in c.role_set else SCOPE_PERSONAL
    c = _set(store, c, now_ms, status="evaluating")
    try:
        ingest_wallet(provider, store, c.address, now_ms)
        rep = compute_reports(store, provider, SizingConfig(), "historical", wallets=[c.address], now_ms=now_ms)[0]
        rep["performance_scope"] = scope
        store.put_report_cache(c.address, rep, now_ms)
        cov = store.coverage(c.address, "fills")
        m = tier2_from_fills(store.fills(c.address), store.funding(c.address), now_ms,
                             history_from_ms=cov.earliest_ms if cov else None, completeness=cov.completeness if cov else None,
                             scope=scope)
        store.put_tier2(c.address, m, now_ms)
        return _set(store, c, now_ms, status="evaluated", evidence_level=m["evidence_level"], last_error="", attempts=0)
    except Exception as e:  # noqa: BLE001
        return _fail(store, c, now_ms, f"tier2: {type(e).__name__}: {e}\n{traceback.format_exc()[-400:]}")


# ---- the scheduled run -------------------------------------------------------------------------
def _write_tier2_ledger(store: Store, run_id: str, started: int, ended: int, out: dict, done: dict, caps: dict,
                        status: str, backlog_by_group: Optional[dict] = None, backlog_total: int = 0) -> None:
    """Upsert this run's Tier-2 ledger rows (total + per group) and a provisional pipeline row. Called after every
    consumed slot with status 'running' and once at the end with 'complete'; same run_id keys, so day_counts()
    always sees the current totals and a crashed run is visible as a 'running' row that never completed."""
    store.put_run(run_id + "-t2", "tier2", started, ended, out["tier2"], 0, 0.0, backlog_total,
                  any(h.startswith("tier2") for h in out["cap_hit"]), {"status": status})
    for g in TIER2_GROUPS:        # the per-group ledger the reserved caps are enforced from
        store.put_run(run_id + f"-t2-{g}", f"tier2_{g}", started, ended, done[g], 0, 0.0,
                      (backlog_by_group or {}).get(g, 0), f"tier2_{g}" in out["cap_hit"], {"cap": caps[g], "status": status})
    if status == "running":
        store.put_run(run_id, "pipeline", started, ended, out["tier1"] + out["tier2"], out["failures"], 0.0, 0, bool(out["cap_hit"]),
                      {**out, "status": "running", "tier2_by_group": dict(done), "tier2_caps": caps})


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


TIER2_GROUPS = ("wallets", "vaults")


def tier2_group(c: Candidate) -> str:
    """Which reserved Tier-2 budget a candidate draws from: vault entities vs everything else (personal
    wallets, vault leaders' own wallets, role-less addresses)."""
    return "vaults" if ROLE_VAULT in c.role_set else "wallets"


def tier2_caps(settings: Settings, tier2_cap: Optional[int] = None, wallets: Optional[int] = None,
               vaults: Optional[int] = None) -> dict:
    """Per-group caps. Explicit per-group values win; a legacy single --tier2-cap N is split 3:1
    (N=20 -> 15/5, N=4 -> 3/1, N=1 -> 1/0); otherwise the settings apply."""
    if wallets is not None or vaults is not None:
        return {"wallets": settings.tier2_daily_cap_wallets if wallets is None else wallets,
                "vaults": settings.tier2_daily_cap_vaults if vaults is None else vaults}
    if tier2_cap is not None:
        return {"wallets": tier2_cap - tier2_cap // 4, "vaults": tier2_cap // 4}
    return {"wallets": settings.tier2_daily_cap_wallets, "vaults": settings.tier2_daily_cap_vaults}


def run_pipeline(store: Store, settings: Settings, provider: Optional[HyperliquidProvider] = None,
                 tier1_cap: Optional[int] = None, tier2_cap: Optional[int] = None, now_ms: Optional[int] = None,
                 log: Callable[[str], None] = lambda m: None, tier2_cap_wallets: Optional[int] = None,
                 tier2_cap_vaults: Optional[int] = None) -> dict:
    """One bounded run. Caps are per UTC day across all runs (run_log is the ledger), configurable, and a
    cap being reached is logged with the backlog - never silent. Tier-2 slots are reserved per group
    (wallets / vaults) with no roll-over (Harry, 2026-12-08)."""
    now_ms = now_ms or int(time.time() * 1000)
    day0 = now_ms - now_ms % DAY_MS
    limiter = MeteredLimiter()
    provider = provider or CachedDexProvider(limiter=limiter)
    if getattr(provider, "limiter", None) is not limiter:
        limiter = provider.limiter if isinstance(provider.limiter, MeteredLimiter) else limiter
    t1_cap = settings.tier1_daily_cap if tier1_cap is None else tier1_cap
    caps = tier2_caps(settings, tier2_cap, tier2_cap_wallets, tier2_cap_vaults)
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

    # ---- window probe pass (2026-12-09): one page from t=0 for screened wallets about to compete for a slot.
    # Ordering input only; a failed request stores nothing and is retried next run. Bounded per run and metered.
    out["probed"] = 0
    probe_w0 = limiter.total
    probed_set = store.probes()
    todo = [c for c in store.candidates(status="queued", order="priority DESC, first_seen_ms ASC")
            if ROLE_VAULT not in c.role_set and c.priority >= PROBE_MIN_BAND and c.address not in probed_set][:PROBE_PER_RUN]
    probed_addrs = []
    for c in todo:
        try:
            pr = window_probe(provider, limiter, c.address, now_ms)
        except Exception as e:  # noqa: BLE001
            log(f"probe {c.address[:10]} failed: {type(e).__name__}: {e}"); continue
        store.put_probe(c.address, pr, now_ms); probed_addrs.append(c.address); out["probed"] += 1
    if probed_addrs:
        refresh_tier0(store, settings, seeds, now_ms, addresses=probed_addrs)       # apply demotions before selecting
        demoted = sum(1 for a in probed_addrs if "short_window" in (store.candidate(a).priority_reasons or ""))
        log(f"probe pass: {len(probed_addrs)} probed, {demoted} demoted (short window), {limiter.total - probe_w0:.0f} weight")
        store.put_run(run_id + "-probe", "probe", started, now_ms, len(probed_addrs), len(todo) - len(probed_addrs),
                      limiter.total - probe_w0, 0, False, {"demoted": demoted, "per_run": PROBE_PER_RUN})

    # Reserved budgets, enforced across the day's runs through the per-group run_log kinds. Queue order inside
    # each group is the existing priority order; a group at its cap is skipped (not a break) so the other group
    # keeps being served. Strict: a group's unused slots are never offered to the other group.
    room = {g: max(0, caps[g] - store.day_counts(f"tier2_{g}", day0)[0]) for g in TIER2_GROUPS}
    done = {g: 0 for g in TIER2_GROUPS}
    q = [c for c in store.candidates(status="queued", order="priority DESC, first_seen_ms ASC") if _due(c, now_ms)]
    for c in q:
        g = tier2_group(c)
        if room[g] <= 0:
            if f"tier2_{g}" not in out["cap_hit"]:
                out["cap_hit"].append(f"tier2_{g}")
            continue
        log(f"tier2 {c.address[:10]} [{g}] (priority {c.priority}: {c.priority_reasons})")
        # Reserve-before-evaluate (2026-12-08): the slot is counted and the ledger rows upserted BEFORE the check
        # runs, so a run that dies at any point during the evaluation (two did: 2026-12-06 UnboundLocalError,
        # 2026-12-07 database locked, both needing hand-written reconciliation rows) has already spent the slot in
        # today's ledger and the next hourly run cannot exceed the caps. The only release is the guard's
        # no_perp_fills outcome, which by the existing policy consumes nothing.
        out["tier2"] += 1; room[g] -= 1; done[g] += 1
        _write_tier2_ledger(store, run_id, started, now_ms, out, done, caps, status="running")
        c2 = tier2_one(store, provider, c, now_ms, limiter)
        if c2.status == "no_perp_fills":
            out["tier2_skipped_no_perp"] = out.get("tier2_skipped_no_perp", 0) + 1   # slot NOT consumed: release it
            out["tier2"] -= 1; room[g] += 1; done[g] -= 1
            _write_tier2_ledger(store, run_id, started, now_ms, out, done, caps, status="running")
            continue
        if c2.status == "failed":
            out["failures"] += 1
            _write_tier2_ledger(store, run_id, started, now_ms, out, done, caps, status="running")   # failures count stays current
    out["tier2_by_group"] = done
    out["tier2_caps"] = caps
    queued = store.candidates(status="queued")
    out["backlog"]["queued"] = len(queued)
    out["backlog_by_group"] = {g: sum(1 for c in queued if tier2_group(c) == g) for g in TIER2_GROUPS}
    out["api_weight"] = round(limiter.total, 1)
    out["runtime_s"] = round(time.time() - wall0, 1)
    ended = started + int(out["runtime_s"] * 1000)
    # one ledger row per tier so the daily caps can be enforced across runs
    store.put_run(run_id + "-t1", "tier1", started, ended, out["tier1"], 0, 0.0, out["backlog"]["tier1_pending"], "tier1" in out["cap_hit"], {})
    _write_tier2_ledger(store, run_id, started, ended, out, done, caps, status="complete",
                        backlog_by_group=out["backlog_by_group"], backlog_total=out["backlog"]["queued"])
    store.put_run(run_id, "pipeline", started, ended, out["tier1"] + out["tier2"], out["failures"], out["api_weight"],
                  sum(out["backlog"].values()), bool(out["cap_hit"]), {**out, "status": "complete"})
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


def reprioritise_legacy(store: Store, settings: Settings, now_ms: Optional[int] = None, apply: bool = False) -> dict:
    """One-time, logged, reversible opt-in of legacy QUEUED individual wallets into the banded order (Harry approved
    2026-12-08). Eligible: status 'queued', no vault role, not already opted in. Dry run by default: computes the new
    priority/reasons for every eligible row and reports counts and a per-tier diff without writing. With apply=True
    it writes ONLY candidates.priority and candidates.priority_reasons, keeps the old pair in priority_audit, records
    the address in priority_optin (so the daily Tier-0 refresh keeps the band), and writes one run_log row.
    Nothing else is touched: no status, decision, evidence, event, vault row, cap or API call."""
    now_ms = now_ms or int(time.time() * 1000)
    run_id = f"reprio-{uuid.uuid4().hex[:10]}"
    seeds = set(store.wallets())
    optin = store.optin_addresses()
    eligible = [c for c in store.candidates(status="queued") if ROLE_VAULT not in c.role_set and c.address not in optin]
    plan, by_tier, moved_up = [], {}, 0
    for c in eligible:
        s = store.sighting_summary(c.address)
        s["seed_counterparties"] = sum(1 for x in store.sightings(c.address, limit=2000)
                                       if x.source == "ws_trades" and json.loads(x.detail).get("seed_counterparties"))
        t1 = store.tier1(c.address)
        new_p, why = compute_priority(s, t1["metrics"] if t1 else None, profile_label(s), seeds, c.role_set,
                                      tier1_fetched_ms=t1["fetched_ms"] if t1 else None, force_band=True)
        tier = copyability_screen(t1["metrics"] if t1 else None)["tier"]
        by_tier[tier] = by_tier.get(tier, 0) + 1
        if new_p > c.priority:
            moved_up += 1
        plan.append((c.address, c.priority, c.priority_reasons, new_p, "; ".join(why), tier))
    out = {"run_id": run_id, "apply": apply, "eligible": len(eligible), "already_opted_in": len(optin), "by_tier": by_tier,
           "changed": sum(1 for p in plan if (p[3], p[4]) != (p[1], p[2])), "moved_up": moved_up,
           "unchanged_priority_value": sum(1 for p in plan if p[3] == p[1]),
           "sample": [{"address": a[:10], "old": o, "new": n, "tier": t} for a, o, _, n, _, t in plan[:5]],
           "fields_written": ["candidates.priority", "candidates.priority_reasons"] if apply else []}
    if apply:
        for a, old_p, old_r, new_p, new_r, _ in plan:
            store.set_priority_audited(run_id, a, old_p, old_r, new_p, new_r, now_ms)
        store.put_run(run_id, "reprioritise", now_ms, now_ms, len(plan), 0, 0.0, 0, False,
                      {"by_tier": by_tier, "order": queue_order(), "version": QUEUE_ORDER_VERSION,
                       "reversible_with": f"discover-reprioritise --revert {run_id}"})
        store.db.commit()
    return out


def revert_reprioritise(store: Store, run_id: str, now_ms: Optional[int] = None) -> dict:
    """Restores the exact old priority/reasons kept in priority_audit for `run_id` and removes the opt-in."""
    now_ms = now_ms or int(time.time() * 1000)
    rows = store.priority_audit(run_id)
    for a, old_p, old_r, _, _ in rows:
        store.revert_priority(run_id, a, old_p, old_r)
    store.put_run(run_id + "-revert", "reprioritise_revert", now_ms, now_ms, len(rows), 0, 0.0, 0, False, {"reverted": run_id})
    store.db.commit()
    return {"reverted": len(rows), "run_id": run_id}


def queue_now(store: Store, address: str, now_ms: Optional[int] = None) -> Candidate:
    """Operator: evaluate this one next (skips Tier 1 if not done; still counts against the Tier-2 cap)."""
    now_ms = now_ms or int(time.time() * 1000)
    c = store.candidate(address)
    if c is None:
        raise ValueError("unknown candidate")
    return _set(store, c, now_ms, status="queued", priority=max(c.priority, operator_priority()),
                priority_reasons="operator requested evaluation; " + c.priority_reasons, next_due_ms=0)
