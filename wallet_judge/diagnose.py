"""Data-quality report from the local store: what the live API actually returned."""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timezone
from statistics import median

from .store import Store

H = 3_600_000


def _iso(ms):
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d %H:%M") if ms else "—"


def diagnose(store: Store, wallet: str | None = None) -> None:
    wallets = [wallet] if wallet else store.wallets()
    for w in wallets:
        print(f"\n== {w}")
        cov = store.coverage(w, "fills")
        if cov:
            print(f"fills: {cov.count}, {_iso(cov.earliest_ms)} -> {_iso(cov.latest_ms)}, truncated={cov.truncated}, completeness={cov.completeness}")
            for n in cov.notes:
                print(f"  note: {n}")
        pts = store.equity(w)
        by_series: dict[str, list[int]] = {}
        for p in pts:
            by_series.setdefault(p.series, []).append(p.time_ms)
        for series, ts in sorted(by_series.items()):
            ts.sort()
            gaps = [(b - a) / H for a, b in zip(ts, ts[1:])]
            g = f"median gap {median(gaps):.1f}h, max gap {max(gaps):.1f}h" if gaps else "single point"
            print(f"equity series {series:12} {len(ts):5} points, {_iso(ts[0])} -> {_iso(ts[-1])}, {g}")
        all_ts = sorted(p.time_ms for p in pts)
        if len(all_ts) > 1:
            gaps = [(b - a) / H for a, b in zip(all_ts, all_ts[1:])]
            print(f"equity merged: {len(all_ts)} points, median gap {median(gaps):.1f}h, max gap {max(gaps):.1f}h")
        led = store.ledger(w)
        kinds = Counter((e.kind, "classified" if e.perp_flow is not None else "UNCLASSIFIED") for e in led)
        for (k, c), n in sorted(kinds.items()):
            print(f"ledger {k:22} {c:12} x{n}")
    rows = store.db.execute("SELECT interval, COUNT(DISTINCT coin), COUNT(*), MIN(open_ms), MAX(open_ms) "
                            "FROM candles GROUP BY interval").fetchall()
    for iv, coins, n, lo, hi in rows:
        print(f"candles {iv}: {coins} coins, {n} bars, {_iso(lo)} -> {_iso(hi)}")
    print(f"marks: {store.db.execute('SELECT COUNT(*) FROM marks').fetchone()[0]}")
