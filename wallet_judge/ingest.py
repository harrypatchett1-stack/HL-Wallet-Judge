"""Pull provider data into the store. Incremental for fills and funding."""
from __future__ import annotations

import time

from .models import Coverage
from .scoring.impact import month_bounds, month_key, months_between
from .trades import positions_at

DAY_MS = 86_400_000
from .providers.base import DataProvider
from .store import Store


def ingest_wallet(provider: DataProvider, store: Store, wallet: str, now_ms: int | None = None) -> dict:
    wallet = wallet.lower()
    now_ms = now_ms or int(time.time() * 1000)
    store.add_wallet(wallet, now_ms=now_ms)

    prev = store.coverage(wallet, "fills")
    since = store.last_time("fills", wallet) or 0
    fills, cov = provider.fills(wallet, start_ms=since)
    store.put_fills(fills)
    all_fills = store.fills(wallet)
    # Truncation is sticky: once the cap was hit, history before the first cached fill is missing.
    truncated = cov.truncated if prev is None else (prev.truncated or (since == 0 and cov.truncated))
    merged = Coverage(wallet, "fills", all_fills[0].time_ms if all_fills else None,
                      all_fills[-1].time_ms if all_fills else None, len(all_fills), truncated,
                      (prev.notes if prev and prev.truncated else []) + cov.notes)
    store.put_coverage(merged, now_ms)

    fsince = store.last_time("funding", wallet) or 0
    funding, fcov = provider.funding(wallet, start_ms=fsince)
    store.put_funding(funding)
    store.put_coverage(fcov, now_ms)

    ledger, lcov = provider.ledger(wallet)
    store.replace_ledger(wallet, ledger)
    store.put_coverage(lcov, now_ms)

    eq, ecov = provider.equity_history(wallet)
    store.put_equity(eq)
    # Our own observation, so month-start coverage builds up over time for tracked wallets.
    try:
        store.put_equity([provider.current_equity(wallet)])
    except Exception as e:  # noqa: BLE001 - snapshot is best-effort; history above still stands
        ecov.notes.append(f"live snapshot failed: {e}")
    store.put_coverage(ecov, now_ms)

    marks = fetch_month_end_marks(provider, store, all_fills, now_ms)
    # Early edge: collect 5m candles for coins this wallet traded recently. Hyperliquid keeps ~17 days,
    # so running ingest regularly is what builds a longer 5m history.
    recent = sorted({f.coin for f in all_fills if f.is_perp and f.time_ms >= now_ms - 18 * DAY_MS})
    if recent:
        ingest_candles(provider, store, "5m", 18, now_ms, coins=recent, log=None)

    return {"month_end_marks": marks, "wallet": wallet, "new_fills": len(fills), "total_fills": len(all_fills),
            "truncated": merged.truncated, "funding": len(funding), "ledger": len(ledger), "equity_points": len(eq)}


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
    rows = []
    for coin, ends in need.items():
        cs = provider.candles(coin, "1d", min(ends) - DAY_MS, max(ends))
        by_close = {c.open_ms + DAY_MS: c.c for c in cs}     # daily candle closing at the boundary
        rows += [(coin, t, by_close[t], "1d_close") for t in ends if t in by_close]
    try:
        rows += [(c, now_ms, px, "allMids") for c, px in provider.mids().items()]
    except Exception:  # noqa: BLE001 - current marks are best-effort
        pass
    store.put_marks(rows)
    return len(rows)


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
        if log is not None and (i + 1) % 25 == 0:
            log(f"{i + 1}/{len(coins)} coins, {total} candles")
    return total
