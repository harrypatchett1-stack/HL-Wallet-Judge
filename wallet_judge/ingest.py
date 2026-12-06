"""Pull provider data into the store. Incremental for fills and funding."""
from __future__ import annotations

import time

from .models import Coverage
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

    return {"wallet": wallet, "new_fills": len(fills), "total_fills": len(all_fills),
            "truncated": merged.truncated, "funding": len(funding), "ledger": len(ledger), "equity_points": len(eq)}
