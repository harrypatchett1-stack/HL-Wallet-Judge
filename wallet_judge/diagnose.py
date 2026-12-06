"""Data-quality report from the local store: what the live API actually returned."""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timezone
from statistics import median

from .store import Store
from .trades import positions_at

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
        fills = [f for f in store.fills(w) if f.is_perp]
        sign = Counter()
        for f in fills:
            if f.start_position == 0:
                continue
            short_dir = f.dir in ("Open Short", "Close Short", "Short > Long")
            long_dir = f.dir in ("Open Long", "Close Long", "Long > Short")
            if short_dir:
                sign["short-dir, start<0" if f.start_position < 0 else "short-dir, start>0 (unsigned!)"] += 1
            elif long_dir:
                sign["long-dir, start>0" if f.start_position > 0 else "long-dir, start<0 (odd)"] += 1
            else:
                sign[f"other dir '{f.dir}'"] += 1
        print("startPosition sign check:", dict(sign))
        last_end, breaks, first_mid = {}, Counter(), []
        for f in sorted(fills, key=lambda x: (x.time_ms, x.tid)):
            s0 = f.signed_start
            if f.coin not in last_end:
                if s0 != 0:
                    first_mid.append(f.coin)
            elif abs(last_end[f.coin] - s0) > 1e-9 * max(1.0, abs(s0), f.sz):
                breaks[f.coin] += 1
            last_end[f.coin] = s0 + f.signed_delta
        print(f"coins whose first fill starts mid-position: {len(first_mid)} {first_mid[:10]}")
        print(f"position chain breaks (fill start != previous end): {sum(breaks.values())} across "
              f"{len(breaks)} coins {breaks.most_common(8)}")
        live = store.live_positions(w)
        derived = {c: p.size for c, p in positions_at(fills, 2**62).items()}
        both = sorted(set(live) | set(derived))
        mism = [(c, live.get(c, 0.0), derived.get(c, 0.0)) for c in both
                if abs(live.get(c, 0.0) - derived.get(c, 0.0)) > 1e-6 * max(1.0, abs(live.get(c, 0.0)))]
        print(f"live positions {len(live)}, derived {len(derived)}, mismatched {len(mism)}")
        for c, lv, dv in mism[:12]:
            print(f"  {c:14} live {lv:>16,.4f}  derived {dv:>16,.4f}")
        led = store.ledger(w)
        kinds = Counter((e.kind, "classified" if e.perp_flow is not None else "UNCLASSIFIED") for e in led)
        for (k, c), n in sorted(kinds.items()):
            print(f"ledger {k:22} {c:12} x{n}")
    rows = store.db.execute("SELECT interval, COUNT(DISTINCT coin), COUNT(*), MIN(open_ms), MAX(open_ms) "
                            "FROM candles GROUP BY interval").fetchall()
    for iv, coins, n, lo, hi in rows:
        print(f"candles {iv}: {coins} coins, {n} bars, {_iso(lo)} -> {_iso(hi)}")
    print(f"marks: {store.db.execute('SELECT COUNT(*) FROM marks').fetchone()[0]}")
