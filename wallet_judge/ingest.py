"""Pull provider data into the store. Incremental for fills and funding."""
from __future__ import annotations

import sys
import time
from datetime import datetime, timezone

from .models import Coverage
from .scoring.impact import month_bounds, month_key, months_between
from .trades import coins_starting_mid_position, positions_at

DAY_MS = 86_400_000


def _iso(ms):
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d") if ms else "unknown"


def progress(msg: str) -> None:
    """A timestamped milestone line, flushed immediately.

    An ingest run takes minutes and its output is usually redirected to a file (the launchd log),
    where Python block-buffers stdout - so without an explicit flush nothing is visible until the
    run ends. Only public data goes here: wallet addresses and record counts.
    """
    print(f"{datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')} {msg}", file=sys.stderr, flush=True)
from .providers.base import DataProvider
from .store import Store


def ingest_wallet(provider: DataProvider, store: Store, wallet: str, now_ms: int | None = None) -> dict:
    wallet = wallet.lower()
    now_ms = now_ms or int(time.time() * 1000)
    store.add_wallet(wallet, now_ms=now_ms)

    progress(f"{wallet[:10]} start")
    # Durable, page-by-page collection with coverage intervals (2026-12-08). Each page is written before the next
    # is requested; the pass resumes from the first hole; a wallet with no intervals yet is back-filled from the
    # exchange's oldest available fill. Old `since = last fill` logic is replaced by coverage arithmetic.
    from .fillcov import collect_fills
    had_intervals = bool(store.fill_intervals(wallet))
    res = collect_fills(provider, store, wallet, now_ms, log=progress)
    all_fills = store.fills(wallet)
    progress(f"{wallet[:10]} fills: +{res['new_fills']} new, {len(all_fills)} held "
             f"({'resume' if had_intervals else 'back-fill from oldest available'}; {res['pages']} page(s); "
             f"coverage {'complete' if res['complete'] else 'incomplete'}, {len(res['gaps'])} gap(s), {res['status']})")
    # Truncation is re-judged from everything we hold, so an incremental run can clear a stale flag.
    mid = coins_starting_mid_position(all_fills)
    notes = []
    if mid:
        notes.append(f"history starts mid-position in {len(mid)} coin(s) "
                     f"({', '.join(mid[:8])}{'…' if len(mid) > 8 else ''}): earlier fills not returned")
    if res["status"] == "interrupted":
        notes.append(f"collection interrupted ({res['error']}); coverage kept, resumes next pass")
    if res.get("truncations_total"):
        notes.append(f"{res['truncations_total']} same-millisecond page truncation(s): fills beyond a full page inside one "
                     f"millisecond are unobtainable, so coverage cannot be complete")
    if not res["complete"]:
        notes.append(f"fill coverage incomplete: {len(res['gaps'])} gap(s) between queried ranges"
                     + (f", {res['truncations_total']} truncation(s)" if res.get("truncations_total") else ""))
    merged = Coverage(wallet, "fills", all_fills[0].time_ms if all_fills else None,
                      all_fills[-1].time_ms if all_fills else None, len(all_fills), bool(mid), notes,
                      covered=res["intervals"], gaps=res["gaps"], coverage_complete=res["complete"],
                      last_pass={"status": res["status"], "pages": res["pages"], "new_fills": res["new_fills"], "at_ms": now_ms,
                                 "truncation_events": len(store.fill_coverage_events(wallet)), "error": res["error"]})
    store.put_coverage(merged, now_ms)

    # Reconcile positions rebuilt from fills against the live account. A mismatch means fills are
    # missing (truncation, transfers, settlements) and month-end unrealised P&L can't be trusted.
    try:
        live = provider.open_positions(wallet)
        store.put_live_positions(wallet, live, now_ms)
        derived = {c: p.size for c, p in positions_at(all_fills, now_ms + 1).items()}
        bad = sorted(c for c in set(live) | set(derived)
                     if abs(live.get(c, 0.0) - derived.get(c, 0.0)) > 1e-6 * max(1.0, abs(live.get(c, 0.0))))
        merged.notes = [n for n in merged.notes if not n.startswith("positions reconciliation")]
        merged.notes.append(f"positions reconciliation: {len(bad)} mismatched of {len(set(live) | set(derived))}"
                            + (f" ({', '.join(bad[:15])}{'…' if len(bad) > 15 else ''})" if bad else ""))
        store.put_coverage(merged, now_ms)
        progress(f"{wallet[:10]} positions: {len(bad)} mismatched of {len(set(live) | set(derived))}")
    except NotImplementedError:
        pass
    except Exception as e:  # noqa: BLE001
        progress(f"{wallet[:10]} positions reconciliation FAILED: {e}")

    fsince = store.last_time("funding", wallet) or 0
    funding, fcov = provider.funding(wallet, start_ms=fsince)
    store.put_funding(funding)
    store.put_coverage(fcov, now_ms)

    ledger, lcov = provider.ledger(wallet)
    store.replace_ledger(wallet, ledger)
    store.put_coverage(lcov, now_ms)
    unclassified = sorted({e.kind for e in ledger if e.perp_flow is None})
    progress(f"{wallet[:10]} funding: {len(funding)} new, ledger: {len(ledger)} events"
             + (f", unclassified type(s): {', '.join(unclassified)}" if unclassified else ""))

    # Completeness: >10k fills disproves the documented cap but doesn't prove the history is complete.
    # complete            = earliest fill is at/after the wallet's first ledger activity, and no coin
    #                       starts mid-position
    # truncated           = some coin's earliest fill starts from a non-zero position
    # possibly_truncated  = anything else (we can't show the start of the account is covered)
    first_ledger = min((e.time_ms for e in ledger), default=None)
    first_equity = min((p.time_ms for p in store.equity(wallet) if p.series != "snapshot"), default=None)
    anchors = [t for t in (first_ledger, first_equity) if t is not None]
    account_start = min(anchors) if anchors else None
    slack = 14 * DAY_MS   # equity history is sampled weekly, so allow two samples of slack
    merged.notes = [n for n in merged.notes if not n.startswith("possibly truncated")]
    if merged.truncated:
        merged.completeness = "truncated"
    elif merged.earliest_ms is not None and account_start is not None and merged.earliest_ms <= account_start + slack:
        merged.completeness = "complete"
    else:
        merged.completeness = "possibly_truncated"
        merged.notes.append(
            f"possibly truncated: earliest fill {_iso(merged.earliest_ms)} is long after the account's first "
            f"observed activity {_iso(account_start)}" if account_start else
            "possibly truncated: no ledger or equity history to anchor the account's start")
    store.put_coverage(merged, now_ms)

    progress(f"{wallet[:10]} completeness: {merged.completeness}")
    # Equity stage = the same light pass the daily job runs for every tracked wallet (daily.capture_equity):
    # the exchange's series + our own all-dex snapshot, so month-start coverage builds up over time.
    from .daily import capture_equity
    eqr = capture_equity(provider, store, wallet, now_ms)
    eq_n = eqr["history_points"]
    progress(f"{wallet[:10]} equity: {eq_n} history point(s) + live snapshot{'' if eqr['snapshot'] else ' (snapshot failed)'}")

    try:
        marks = fetch_month_end_marks(provider, store, all_fills, now_ms)
    except Exception as e:  # noqa: BLE001
        progress(f"{wallet[:10]} marks stage FAILED: {e}")
        marks = 0
    else:
        progress(f"{wallet[:10]} marks: {marks} stored")
    # Early edge: collect 5m candles for coins this wallet traded recently. Hyperliquid keeps ~17 days,
    # so running ingest regularly is what builds a longer 5m history.
    recent = sorted({f.coin for f in all_fills if f.is_perp and f.time_ms >= now_ms - 18 * DAY_MS})
    if recent:
        ingest_candles(provider, store, "5m", 18, now_ms, coins=recent,
                       log=lambda m: progress(f"{wallet[:10]} 5m candles: {m}"))

    progress(f"{wallet[:10]} done")
    return {"month_end_marks": marks, "wallet": wallet, "new_fills": res["new_fills"], "total_fills": len(all_fills),
            "truncated": merged.truncated, "completeness": merged.completeness, "funding": len(funding), "ledger": len(ledger), "equity_points": eq_n}


def fetch_month_end_marks(provider: DataProvider, store: Store, fills, now_ms: int) -> int:
    """Daily close at each month end for every coin the wallet held then, plus current mids."""
    if not fills:
        return 0
    have = store.marks()
    need: dict[str, list[int]] = {}
    for m in months_between(month_key(fills[0].time_ms), month_key(now_ms)):
        _, hi = month_bounds(m)
        if hi > now_ms:
            continue
        for coin in positions_at(fills, hi):
            if (coin, hi) not in have:
                need.setdefault(coin, []).append(hi)
    n = 0
    for coin, ends in need.items():
        try:  # one coin failing (e.g. an unsupported market) must not lose the others
            cs = provider.candles(coin, "1d", min(ends) - DAY_MS, max(ends))
        except Exception as e:  # noqa: BLE001
            print(f"  marks: {coin} candles failed: {e}", file=sys.stderr)
            continue
        by_close = {c.open_ms + DAY_MS: c.c for c in cs}     # daily candle closing at the boundary
        rows = [(coin, t, by_close[t], "1d_close") for t in ends if t in by_close]
        store.put_marks(rows)
        n += len(rows)
    try:
        rows = [(c, now_ms, px, "allMids") for c, px in provider.mids().items()]
        store.put_marks(rows)
        n += len(rows)
    except Exception as e:  # noqa: BLE001 - current marks are best-effort
        print(f"  marks: allMids failed: {e}", file=sys.stderr)
    return n


def ingest_candles(provider: DataProvider, store: Store, interval: str = "4h", days: int = 372,
                   now_ms: int | None = None, coins: list[str] | None = None, log=print) -> int:
    """Backfill/refresh candles for every perp (delisted included: they were 'available at that time').
    Incremental after the first run. Hyperliquid serves only the latest 5000 candles per coin+interval."""
    now_ms = now_ms or int(time.time() * 1000)
    coins = coins or sorted(provider.assets())
    total = 0
    for i, coin in enumerate(coins):
        last = store.last_candle_ms(coin, interval)
        start = last if last else now_ms - days * DAY_MS
        try:
            cs = provider.candles(coin, interval, start, now_ms)
        except Exception as e:  # noqa: BLE001 - one bad coin must not stop the backfill
            if log is not None:
                log(f"{coin}: candles failed: {e}")
            continue
        store.put_candles(cs)
        total += len(cs)
        if log is not None and (i + 1) % 25 == 0 and len(coins) > 25:
            log(f"{i + 1}/{len(coins)} coins, {total} candles")
    return total
