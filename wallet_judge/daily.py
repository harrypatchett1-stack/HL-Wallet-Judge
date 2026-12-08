"""The daily job, decoupled (Harry approved 2026-12-08).

Every tracked wallet gets a LIGHT equity pass every day: one `portfolio` read (the exchange's own 2-hourly / daily /
weekly account-value series, exchange timestamps, all perp dexes) plus one live all-dex snapshot - the inputs the
approved Impact % month-start rule needs. The expensive FULL refresh (fills, funding, ledger, marks, 5m candles,
the approved report) runs for each wallet roughly weekly, oldest-first, spread evenly across the week.

Separation is explicit: a light pass writes only `equity` points and the equity coverage row; it never touches
fills, reports, Tier-2 metrics or candidate state, so a wallet's "completed full check" remains exactly what it was
until its next full refresh. Nothing is estimated or backfilled: if the exchange returns no point for a time, there
is no point. Standard library only; no web imports.
"""
from __future__ import annotations

import math
import os
import time
import uuid
from typing import Callable, Optional

from .ingest import DAY_MS, ingest_wallet, progress
from .store import Store

LIGHT_KIND, FULL_KIND = "equity_light", "ingest_full"


# The exchange serves only a recent window of fills per wallet (single-pass reads returned ~13-15k rows at most,
# 2026-12-06/08). A wallet that produces more fills than that between two refreshes would lose the excess for ever,
# so high-output wallets are refreshed as often as their rate requires regardless of the weekly cadence.
FILLS_WINDOW_SAFE = 8_000


def plan_full_refresh(store: Store, now_ms: int, every_days: int = 7, per_day: Optional[int] = None,
                      wallets: Optional[list[str]] = None, fills_window_safe: int = FILLS_WINDOW_SAFE) -> dict:
    """Which tracked wallets get a FULL refresh today. Due = never fully ingested, or fills coverage fetched more
    than `every_days` ago, or (continuity) expected to have produced more than `fills_window_safe` fills since its
    last fetch at its observed rate. Oldest first; the weekly spread cap (default ceil(n / every_days)) applies to the
    age-based set only - continuity refreshes are never deferred. Deterministic given the store."""
    wallets = wallets if wallets is not None else store.wallets()
    rows = []
    for w in wallets:
        r = store.db.execute("SELECT fetched_ms, data FROM coverage WHERE wallet=? AND kind='fills'", (w,)).fetchone()
        fetched = r[0] if r and r[0] else 0
        rate = 0.0
        if r and r[1]:
            try:
                import json
                c = json.loads(r[1])
                span = ((c.get("latest_ms") or 0) - (c.get("earliest_ms") or 0)) / DAY_MS
                rate = (c.get("count") or 0) / span if span >= 1.0 else 0.0      # a rate needs at least a day of history
            except (ValueError, TypeError):
                rate = 0.0
        rows.append((fetched, w, rate))
    continuity = [w for t, w, rate in rows if t and rate * ((now_ms - t) / DAY_MS) > fills_window_safe
                  and now_ms - t < every_days * DAY_MS]
    due = sorted((t, w) for t, w, _ in rows if now_ms - t >= every_days * DAY_MS)
    cap = per_day if per_day is not None else max(1, math.ceil(len(wallets) / max(every_days, 1)))
    chosen = [w for _, w in due[:cap]]
    return {"tracked": len(wallets), "due": len(due) + len(continuity), "cap": cap,
            "full": continuity + [w for w in chosen if w not in continuity],
            "deferred": [w for _, w in due[cap:]], "every_days": every_days, "continuity": continuity}


def capture_equity(provider, store: Store, wallet: str, now_ms: int) -> dict:
    """The light pass for one wallet: the exchange's account-value series (exchange timestamps) + one live all-dex
    snapshot (our clock, basis recorded). Same code the full ingest uses for its equity stage."""
    wallet = wallet.lower()
    eq, ecov = provider.equity_history(wallet)
    store.put_equity(eq)
    snap_ok = True
    try:
        store.put_equity([provider.current_equity(wallet)])
    except Exception as e:  # noqa: BLE001 - the history above still stands
        snap_ok = False
        ecov.notes.append(f"live snapshot failed: {e}")
    store.put_coverage(ecov, now_ms)
    return {"wallet": wallet, "history_points": len(eq), "snapshot": snap_ok,
            "latest_ms": ecov.latest_ms, "earliest_ms": ecov.earliest_ms}


def run_daily(provider, store: Store, now_ms: Optional[int] = None, every_days: int = 7, per_day: Optional[int] = None,
              force_full: Optional[list[str]] = None, report_fn: Optional[Callable] = None,
              log: Callable[[str], None] = progress) -> dict:
    """Light pass for every tracked wallet, then the planned full refreshes, then the approved report for the
    refreshed wallets only. Per-wallet failures are counted and logged, never fatal. Two run_log rows carry the
    measured cost (API weight when the provider's limiter meters it, runtime, peak RSS)."""
    now_ms = now_ms or int(time.time() * 1000)
    wall0 = time.time()
    run_id = f"daily-{uuid.uuid4().hex[:10]}"
    wallets = store.wallets()
    limiter = getattr(provider, "limiter", None)
    w0 = float(getattr(limiter, "total", 0.0) or 0.0)

    light = {"ok": 0, "failed": 0, "failures": {}, "history_points": 0, "snapshots": 0}
    log(f"light equity pass: {len(wallets)} wallet(s)")
    for w in wallets:
        try:
            r = capture_equity(provider, store, w, now_ms)
            light["ok"] += 1; light["history_points"] += r["history_points"]; light["snapshots"] += int(r["snapshot"])
        except Exception as e:  # noqa: BLE001
            light["failed"] += 1; light["failures"][w] = str(e)[:200]
            log(f"{w[:10]} equity FAILED: {e}")
    w_light = float(getattr(limiter, "total", 0.0) or 0.0) - w0
    t_light = time.time() - wall0
    log(f"light equity pass done: {light['ok']} ok, {light['failed']} failed, {light['history_points']} points, "
        f"{w_light:.0f} weight, {t_light:.0f}s")
    store.put_run(run_id + "-light", LIGHT_KIND, now_ms, now_ms + int(t_light * 1000), light["ok"], light["failed"], w_light,
                  0, False, {"snapshots": light["snapshots"], "history_points": light["history_points"], "failures": light["failures"]})

    plan = plan_full_refresh(store, now_ms, every_days, per_day, wallets)
    full_list = list(dict.fromkeys((force_full or []) + plan["full"]))
    full = {"ok": 0, "failed": 0, "failures": {}, "wallets": full_list}
    log(f"full refresh: {len(full_list)} of {plan['due']} due (cap {plan['cap']}, every {every_days} d); {len(plan['deferred'])} deferred to later days")
    w1 = float(getattr(limiter, "total", 0.0) or 0.0); t1 = time.time()
    for w in full_list:
        try:
            ingest_wallet(provider, store, w, now_ms)
            full["ok"] += 1
        except Exception as e:  # noqa: BLE001
            full["failed"] += 1; full["failures"][w] = str(e)[:200]
            log(f"{w[:10]} full refresh FAILED: {e}")
    reports = 0
    if report_fn is not None and full_list:
        try:
            reports = report_fn([w for w in full_list if w not in full["failures"]])
        except Exception as e:  # noqa: BLE001
            log(f"report cache FAILED: {e}")
    w_full = float(getattr(limiter, "total", 0.0) or 0.0) - w1
    t_full = time.time() - t1
    rss = _peak_rss_mb()
    store.put_run(run_id + "-full", FULL_KIND, now_ms, now_ms + int((time.time() - wall0) * 1000), full["ok"], full["failed"], w_full,
                  len(plan["deferred"]), False, {"planned": plan["full"], "forced": force_full or [], "deferred": plan["deferred"],
                                                 "due": plan["due"], "cap": plan["cap"], "every_days": every_days, "reports": reports,
                                                 "runtime_s": round(t_full, 1), "peak_rss_mb": rss, "failures": full["failures"]})
    out = {"run_id": run_id, "tracked": len(wallets), "light": {k: v for k, v in light.items() if k != "failures"} | {"api_weight": round(w_light, 1), "runtime_s": round(t_light, 1), "failures": light["failures"]},
           "full": {"ok": full["ok"], "failed": full["failed"], "wallets": full_list, "deferred": plan["deferred"], "due": plan["due"], "cap": plan["cap"],
                    "api_weight": round(w_full, 1), "runtime_s": round(t_full, 1), "reports": reports, "failures": full["failures"]},
           "peak_rss_mb": rss, "runtime_s": round(time.time() - wall0, 1)}
    log(f"daily done: light {light['ok']}/{len(wallets)}, full {full['ok']}/{len(full_list)}, reports {reports}, "
        f"weight {w_light + w_full:.0f}, {out['runtime_s']}s, peak RSS {rss} MB")
    return out


def _peak_rss_mb() -> Optional[float]:
    try:
        import resource
        r = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        return round(r / (1024 * 1024) if os.uname().sysname == "Darwin" else r / 1024, 1)   # bytes on macOS, KB on Linux
    except Exception:  # noqa: BLE001
        return None


# ---- cross-process coordination: one REST caller at a time --------------------------------------------------
def lock_path(name: str) -> str:
    base = os.environ.get("WJ_LOCK_DIR") or os.path.join(os.path.expanduser("~"), "Library", "Logs", "hl-wallet-judge")
    return os.path.join(base, f"{name}.lock")


def lock_held(path: str) -> Optional[dict]:
    """The lock's owner if its process is still alive, else None (a stale file from a crash is ignored)."""
    try:
        with open(path) as f:
            pid_s, ts_s = f.read().split()[:2]
        pid = int(pid_s)
    except (OSError, ValueError):
        return None
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return None
    except PermissionError:
        pass
    return {"pid": pid, "since_ms": int(float(ts_s)), "path": path}


def acquire_lock(path: str) -> bool:
    if lock_held(path):
        return False
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(f"{os.getpid()} {int(time.time() * 1000)}\n")
    return True


def release_lock(path: str) -> None:
    try:
        with open(path) as f:
            if int(f.read().split()[0]) != os.getpid():
                return
        os.remove(path)
    except (OSError, ValueError):
        pass
