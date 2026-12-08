"""wallet-judge CLI.

  python -m wallet_judge.cli ingest 0xabc... 0xdef...
  python -m wallet_judge.cli equity add 750 [--at 2026-12-01T00:00]   # your paper equity snapshot
  python -m wallet_judge.cli equity list
  python -m wallet_judge.cli wallet 0xabc... [--mode historical|today]
  python -m wallet_judge.cli compare [--mode historical|today]
"""
from __future__ import annotations

import argparse
import json
import traceback
import sys
import time
from datetime import datetime, timezone

from .copying.sizing import SizingConfig
from .ingest import ingest_candles, ingest_wallet
from .providers.hyperliquid import HyperliquidProvider
from .report import compute_reports
from .store import Store


def _money(x):
    return "" if x is None else f"{x:,.2f}"


def _pct(x):
    return "N/A" if x is None else f"{x * 100:.1f}"


def print_wallet(r):
    print(f"\nWallet {r['wallet']}  flags: {', '.join(r['flags']) or 'none'}")
    hdr = (f"{'month':8} {'data':9} {'fills':>6} {'trades':>6} {'win%':>6} {'net P&L $':>14} "
           f"{'impact %':>9} {'impact status':18} {'unrealised $':>13} {'expo/eq':>7} notes")
    print(hdr)
    print("-" * len(hdr))
    for m in r["months"]:
        imp = "—" if m["impact_pct"] is None else f"{m['impact_pct']:+.2f}"
        notes = "; ".join(m["notes"] + ([m["equity_reason"]] if m["equity_reason"] else []))
        if m["unrealised_warning"]:
            notes = "!! " + m["unrealised_warning"] + ("; " + notes if notes else "")
        upnl = "—" if m["unrealised_pnl"] is None else _money(m["unrealised_pnl"])
        ex = "—" if m["exposure_to_equity"] is None else f"{m['exposure_to_equity']:.1f}x"
        print(f"{m['month']:8} {m['data_status']:9} {m['fills']:>6} {m['trades']:>6} {_pct(m['win_rate']):>6} "
              f"{_money(m['net_pnl']):>14} {imp:>9} {m['impact_status']:18} {upnl:>13} {ex:>7} {notes}")
    s = r["impact_summary"]
    print(f"active months {s['active_months']}, with Impact % {s['months_with_impact_pct']}, "
          f"total net P&L ${_money(s['total_net_pnl_usd'])}")
    rp = r["repeatability"]
    print(f"repeatability (screening filter): {rp['label'].upper()} from {rp['calculable_months']} calculable "
          f"month(s) ({rp['approximate_months']} approximate). {rp['reason']}")
    print(f"  {rp['disclaimer']}")
    v = r["velocity"]
    if isinstance(v, dict):
        wp = "N/A" if v["wallet_percentile"] is None else f"{v['wallet_percentile']:.0f}th pct"
        cov = "N/A" if v["coverage"] is None else f"{v['coverage']:.0%}"
        print(f"velocity (12m): {v['label'].upper()} ({wp}; {v['entries_with_data']}/{v['entries']} entries "
              f"with data, coverage {cov})")
        print(f"  definition: {v['definition']}")
    else:
        print(f"velocity: {v}")
    e = r["early_edge"]
    f = lambda x, u="": "N/A" if x is None else f"{x:+.1f}{u}"
    hr = "N/A" if e["hit_rate"] is None else f"{e['hit_rate']:.0%}"
    wd = "N/A" if e["window_days"] is None else f"{e['window_days']:.1f} days"
    print(f"early edge (separate metric): {e['label'].upper()}: {e['reason']}")
    print(f"  eligible {e['eligible_entries']}/{e['total_entries']} entries, hit rate {hr}, median gross "
          f"{f(e['median_gross_bps'], ' bps')}, median after est. fees {f(e['median_net_bps'], ' bps')}")
    print(f"  context: median run-up {f(e['median_runup_bps'], ' bps')}, median delay cost "
          f"{f(e['median_delay_cost_bps'], ' bps')}; 5m data window {wd}")
    print(f"  {e['delay_note']} {e['cost_note']}")
    print(f"  {e['limitation']}")
    c = r["copyability"]
    if c:
        cs = c["summary"]
        pct = "N/A" if cs["copyable_pct"] is None else f"{cs['copyable_pct'] * 100:.1f}%"
        print(f"copyability ({c['mode']} equity): {cs['copyable']}/{cs['entries']} entries copyable ({pct}); "
              f"{cs['copyable_with_stale_equity']} of those use stale source equity")
        for k, v in sorted(cs["not_copyable_by_reason"].items(), key=lambda kv: -kv[1]):
            print(f"  not copyable: {v:>6}  {k}")


def main(argv=None):
    p = argparse.ArgumentParser(prog="wallet-judge")
    p.add_argument("--db", default="wallet_judge.sqlite")
    p.add_argument("--json", action="store_true")
    p.add_argument("--min-trade", type=float, default=10.0)
    p.add_argument("--mode", choices=["historical", "today"], default="historical",
                   help="historical: your snapshot at each trade's time; today: your latest snapshot for all")
    sub = p.add_subparsers(dest="cmd", required=True)
    eq = sub.add_parser("equity")
    eq.add_argument("action", choices=["add", "list"])
    eq.add_argument("value", nargs="?", type=float)
    eq.add_argument("--at", help="UTC time of the snapshot, ISO format (default now)")
    sub.add_parser("ingest").add_argument("wallets", nargs="+")
    sub.add_parser("wallet").add_argument("wallet")
    sub.add_parser("diagnose", help="data-quality stats: equity sampling, ledger types, coverage").add_argument(
        "wallet", nargs="?")
    cp = sub.add_parser("candles", help="backfill/refresh 4h candles for all perps (velocity)")
    cp.add_argument("--days", type=int, default=372)
    sub.add_parser("compare")
    # ---- discovery (M2): source candidates from activity, screen cheaply, evaluate within daily caps
    ds = sub.add_parser("discover-stream", help="subscribe to the public trades feed and record sightings")
    ds.add_argument("--seconds", type=float, default=None, help="stop after this long (default: run until killed)")
    ds.add_argument("--coins", default=None, help="comma list to override the top-30 + seed-coins selection")
    sub.add_parser("discover-import-vaults", help="import vault leaders as candidates").add_argument("--limit", type=int, default=None)
    dr = sub.add_parser("discover-run", help="one bounded Tier 0/1/2 pass within the daily caps")
    dr.add_argument("--tier1-cap", type=int, default=None)
    dr.add_argument("--tier2-cap", type=int, default=None, help="legacy total; split 3:1 wallets:vaults")
    dr.add_argument("--tier2-cap-wallets", type=int, default=None); dr.add_argument("--tier2-cap-vaults", type=int, default=None)
    dr.add_argument("--ignore-locks", action="store_true", help="run even if the daily ingest / another discover-run holds its lock")
    sub.add_parser("discover-yield-report", help="read-only: does the copyability screen predict what full checks find?")
    rp = sub.add_parser("discover-reprioritise", help="opt legacy queued individual wallets into the banded order (dry run unless --apply)")
    rp.add_argument("--apply", action="store_true"); rp.add_argument("--revert", default=None, metavar="RUN_ID")
    idp = sub.add_parser("ingest-daily", help="light equity pass for every tracked wallet + weekly-spread full refreshes (the scheduled daily job)")
    idp.add_argument("--full-every-days", type=int, default=None); idp.add_argument("--full-per-day", type=int, default=None)
    idp.add_argument("--force-full", nargs="*", default=None, help="wallets to fully refresh today regardless of age")
    da = sub.add_parser("discover-add", help="add a wallet manually as a candidate")
    da.add_argument("address"); da.add_argument("--note", default="")
    a = p.parse_args(argv)

    now_ms = int(time.time() * 1000)
    provider = HyperliquidProvider()
    store = Store(a.db)
    cfg = SizingConfig(min_trade_usd=a.min_trade)

    if a.cmd == "ingest":
        failed = 0
        for w in a.wallets:
            try:
                res = ingest_wallet(provider, store, w, now_ms)
                print(json.dumps(res), flush=True)   # the run is long; don't sit in the buffer
            except Exception:  # noqa: BLE001 - keep going; report at the end
                failed += 1
                print(f"INGEST FAILED for {w}:", file=sys.stderr)
                traceback.print_exc()
        # Precompute every wallet's report for the browser (wallet_judge.web serves the cache; a report
        # costs ~12s, far too slow per request). Failure here must not fail the ingest.
        try:
            from .ingest import progress
            progress("report cache: computing")
            for r in compute_reports(store, provider, cfg, a.mode, now_ms=now_ms):
                store.put_report_cache(r["wallet"], r, now_ms)
            progress(f"report cache: {len(store.wallets())} wallet(s) stored")
        except Exception as e:  # noqa: BLE001
            print(f"report cache FAILED: {e}", file=sys.stderr)
        return 1 if failed else 0

    if a.cmd == "ingest-daily":
        from .config import settings as _settings
        from .daily import acquire_lock, lock_path, release_lock, run_daily
        from .discovery.pipeline import CachedDexProvider, MeteredLimiter
        from .ingest import progress
        cfg_d = _settings()
        lp = lock_path("ingest")
        if not acquire_lock(lp):
            progress(f"ingest-daily: another daily job holds {lp}; exiting"); return 2
        try:
            metered = CachedDexProvider(limiter=MeteredLimiter())        # measured API weight, one dex-list fetch per run

            def report_fn(wallets):
                reps = compute_reports(store, metered, cfg, a.mode, wallets=wallets, now_ms=now_ms)
                for r in reps:
                    store.put_report_cache(r["wallet"], r, now_ms)
                progress(f"report cache: {len(reps)} wallet(s) stored")
                return len(reps)
            res = run_daily(metered, store, now_ms, every_days=a.full_every_days or cfg_d.full_refresh_days,
                            per_day=a.full_per_day, force_full=a.force_full, report_fn=report_fn)
            print(json.dumps(res, default=str), flush=True)
            return 1 if (res["light"]["failed"] and res["light"]["ok"] == 0) else 0
        finally:
            release_lock(lp)

    if a.cmd and a.cmd.startswith("discover"):
        from .config import settings as _settings
        from .discovery import pipeline as _pl, sources as _src, stream as _stream
        from .ingest import progress
        cfg_d = _settings()
        if a.cmd == "discover-add":
            c = _src.add_manual(store, a.address, a.note, now_ms)
            print(json.dumps(c.__dict__)); return 0
        if a.cmd == "discover-reprioritise":
            if a.revert:
                print(json.dumps(_pl.revert_reprioritise(store, a.revert, now_ms))); return 0
            print(json.dumps(_pl.reprioritise_legacy(store, cfg_d, now_ms, apply=a.apply), default=str)); return 0
        if a.cmd == "discover-yield-report":
            from .discovery.yield_report import yield_report
            print(json.dumps(yield_report(store), indent=2, default=str)); return 0
        if a.cmd == "discover-import-vaults":
            print(json.dumps(_src.import_vault_leaders(store, limit=a.limit, now_ms=now_ms))); return 0
        if a.cmd == "discover-run":
            from .daily import acquire_lock, lock_held, lock_path, release_lock
            held = lock_held(lock_path("ingest"))
            if held and not a.ignore_locks:
                # One REST caller at a time: each process has its own 960/min limiter, so two together could exceed the
                # exchange's 1,200/min. The hourly schedule simply retries next hour; the caps are per day, not per run.
                progress(f"discover-run deferred: daily ingest running (pid {held['pid']})")
                store.put_run(f"deferred-{now_ms}", "pipeline_deferred", now_ms, now_ms, 0, 0, 0.0, 0, False, {"reason": "ingest lock held", "pid": held["pid"]})
                print(json.dumps({"deferred": True, "reason": "ingest lock held", "pid": held["pid"]})); return 0
            rl = lock_path("discover-run")
            if not acquire_lock(rl) and not a.ignore_locks:
                progress("discover-run deferred: a previous discover-run is still running"); print(json.dumps({"deferred": True, "reason": "discover-run lock held"})); return 0
            try:
                res = _pl.run_pipeline(store, cfg_d, tier1_cap=a.tier1_cap, tier2_cap=a.tier2_cap, now_ms=now_ms, log=progress,
                                       tier2_cap_wallets=a.tier2_cap_wallets, tier2_cap_vaults=a.tier2_cap_vaults)
            finally:
                release_lock(rl)
            print(json.dumps(res, default=str)); return 0
        if a.cmd == "discover-stream":
            seeds = store.wallets()
            seed_coins = {f.coin for w in seeds for f in store.fills(w) if f.is_perp}
            if a.coins:
                coins, srcs, skipped = sorted(set(a.coins.split(","))), {c: ["override"] for c in a.coins.split(",")}, []
            else:
                coins, srcs, skipped = _stream.select_coins(provider.post, seed_coins)
            progress(f"stream: {len(coins)} coins ({sum(1 for v in srcs.values() if 'top30' in v)} top30, "
                     f"{sum(1 for v in srcs.values() if 'seed' in v)} seed); skipped {skipped}")
            from .discovery.ws import WebSocket
            import signal
            run = _stream.StreamRun(store, coins, srcs, seeds, skipped, ws_factory=lambda: WebSocket("api.hyperliquid.xyz"),
                                    log=progress)
            # launchd stops a job with SIGTERM: turn it into a normal exit so the run loop's `finally`
            # flushes the buffered sightings and stamps the run as ended instead of dropping up to 30s.
            def _term(signum, frame):
                progress(f"stream: signal {signum}, flushing and stopping")
                raise SystemExit(0)
            signal.signal(signal.SIGTERM, _term)
            signal.signal(signal.SIGINT, _term)
            res = run.run(seconds=a.seconds)
            print(json.dumps(res, default=str)); return 0

    if a.cmd == "diagnose":
        from .diagnose import diagnose
        diagnose(store, a.wallet.lower() if a.wallet else None)
        return 0

    if a.cmd == "candles":
        n = ingest_candles(provider, store, "4h", a.days, now_ms, log=lambda m: print(m, file=sys.stderr))
        print(f"stored {n} candles")
        return 0

    if a.cmd == "equity":
        if a.action == "add":
            if a.value is None or a.value <= 0:
                p.error("equity add needs a positive value")
            t = now_ms if not a.at else int(datetime.fromisoformat(a.at).replace(tzinfo=timezone.utc).timestamp() * 1000)
            store.add_my_equity(t, a.value)
        for e in store.my_equity():
            print(datetime.fromtimestamp(e.time_ms / 1000, tz=timezone.utc).isoformat(), f"{e.account_value:,.2f}")
        return 0

    if not store.my_equity():
        print("No equity snapshots: copyability skipped. Add one with: equity add <usd>", file=sys.stderr)
    wallets = [a.wallet.lower()] if a.cmd == "wallet" else None
    reports = compute_reports(store, provider, cfg, a.mode, wallets=wallets, now_ms=now_ms)

    if a.json:
        json.dump(reports if a.cmd == "compare" else reports[0], sys.stdout, indent=2, default=str)
        print()
        return 0
    if a.cmd == "wallet":
        print_wallet(reports[0])
        return 0
    # "rank" is a side-by-side table only. No combined score and no sort by a blended metric
    # until Harry approves one. Listed in the order wallets were added.
    print(f"{'wallet':44} {'active mo':>9} {'mo w/ %':>7} {'net P&L $':>16} {'repeatability':>18} {'velocity':>12} {'early edge':>28} {'copyable':>9}  flags")
    for r in reports:
        s, c = r["impact_summary"], r["copyability"]
        vl = r["velocity"]["label"] if isinstance(r["velocity"], dict) else "no data"
        cp = "—" if not c or c["summary"]["copyable_pct"] is None else f"{c['summary']['copyable_pct'] * 100:.0f}%"
        print(f"{r['wallet']:44} {s['active_months']:>9} {s['months_with_impact_pct']:>7} "
              f"{_money(s['total_net_pnl_usd']):>16} {r['repeatability']['label']:>18} {vl:>12} {r['early_edge']['label']:>28} {cp:>9}  {','.join(r['flags'])}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
