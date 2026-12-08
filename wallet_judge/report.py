"""Assemble per-wallet results from the store. Each measure stays separate."""
from __future__ import annotations

from .copying.sizing import MyEquitySnapshots, SizingConfig, SourceEquityLookup, evaluate_copyability, summarize
from .models import AssetMeta, Coverage
from .scoring.impact import EquityConfig, month_key, monthly_buckets
from .scoring.repeatability import repeatability_from_months
from .scoring.velocity import VelocityIndex, wallet_velocity
from .scoring.early_edge import early_edge
from .store import Store
from .trades import build_orders


def wallet_report(store: Store, wallet: str, my_equity: MyEquitySnapshots,
                  assets: dict[str, AssetMeta], cfg: SizingConfig, now_ms: int,
                  equity_cfg: EquityConfig = EquityConfig(), velocity_index: VelocityIndex | None = None) -> dict:
    fills = store.fills(wallet)
    cov = store.coverage(wallet, "fills") or Coverage(wallet, "fills", None, None, 0, False)
    months = monthly_buckets(fills, store.funding(wallet), cov, equity=store.equity(wallet),
                             ledger=store.ledger(wallet), last_month=month_key(now_ms), now_ms=now_ms,
                             cfg=equity_cfg, marks=store.marks(), latest_marks=store.latest_marks())
    current = month_key(now_ms)

    flags = []
    if cov.truncated:
        flags.append("TRUNCATED_HISTORY")
    elif cov.completeness == "possibly_truncated":
        flags.append("POSSIBLY_TRUNCATED_HISTORY")
    if not fills:
        flags.append("NO_FILLS")
    recon = next((n for n in cov.notes if n.startswith("positions reconciliation")), None)
    if recon and not recon.startswith("positions reconciliation: 0 "):
        flags.append("POSITIONS_DONT_RECONCILE")
    if months and months[-1].unrealised_warning:
        flags.append("UNREALISED_WARNING_LATEST_MONTH: " + months[-1].unrealised_warning)

    copy = None
    if my_equity.snaps:
        lookup = SourceEquityLookup(store.equity(wallet), store.ledger(wallet), cfg)
        evals = evaluate_copyability(build_orders(fills), lookup, my_equity, assets, cfg)
        copy = {"mode": my_equity.mode, "summary": summarize(evals), "entries": [e.to_dict() for e in evals]}
        s = copy["summary"]
        if s["entries"] and s["copyable_with_stale_equity"] / s["entries"] > 0.25:
            flags.append("SOURCE_EQUITY_OFTEN_STALE")

    with_pct = [b for b in months if b.impact_pct is not None]
    active = [b for b in months if b.fills > 0]
    status_counts: dict[str, int] = {}
    for b in months:
        status_counts[b.impact_status] = status_counts.get(b.impact_status, 0) + 1
    return {
        "wallet": wallet,
        "coverage": cov.__dict__,
        "flags": flags,
        "months": [b.to_dict() for b in months],
        "impact_summary": {
            # Descriptive only. No ranking score and no repeatability label until Harry approves them.
            "active_months": len(active),
            "months_with_impact_pct": len(with_pct),
            "months_by_impact_status": status_counts,
            "total_net_pnl_usd": sum(b.net_pnl for b in months),
        },
        "repeatability": repeatability_from_months([b.to_dict() for b in months]).to_dict(),
        "velocity": (wallet_velocity(build_orders(fills), velocity_index, month_key,
                                     since_ms=now_ms - 365 * 86_400_000).to_dict()
                     if velocity_index is not None else "NO_CANDLE_DATA: run the candles command"),
        "early_edge": early_edge(build_orders(fills), {c: cs for c, cs in store.candles("5m").items()
                                                      if c in {f.coin for f in fills}}).to_dict(),
        "copyability": copy,
    }


def compute_reports(store: Store, provider, cfg: SizingConfig, mode: str = "historical",
                    wallets: list[str] | None = None, now_ms: int | None = None,
                    equity_cfg: EquityConfig = EquityConfig()) -> list[dict]:
    """Every wallet's report, sharing the expensive setup once: live asset metadata (network), the 4h
    candle load and the velocity index. Measured 2026-12-06: ~17s shared + ~12s per wallet, so callers
    that serve a browser cache the result (store.put_report_cache) rather than call this per request."""
    import time as _time
    now_ms = now_ms or int(_time.time() * 1000)
    my_eq = MyEquitySnapshots(store.my_equity(), mode)
    assets = provider.assets() if my_eq.snaps else {}
    if assets:
        # Wallet Manager (approved 2026-12-07): keep the universe so copyability can be recomputed offline
        # when Harry's equity changes - no extra API call, the ingest already fetched it. Best effort: a failed
        # write here must never fail the wallet evaluation that called us (it did once, on a lock, 2026-12-08).
        try:
            store.put_asset_universe(assets, now_ms)
        except Exception as e:  # noqa: BLE001
            import sys
            print(f"asset universe not stored: {e}", file=sys.stderr)
    c4h = store.candles("4h")
    vindex = VelocityIndex(c4h) if c4h else None
    return [wallet_report(store, w, my_eq, assets, cfg, now_ms, equity_cfg=equity_cfg, velocity_index=vindex)
            for w in (wallets or store.wallets())]
