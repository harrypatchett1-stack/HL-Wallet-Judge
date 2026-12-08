#!/usr/bin/env python3
"""Read-only assessment of the most recent scheduled daily run (and any discovery runs) - prints measurements only.

    python3 scripts/check_daily_run.py [--db wallet_judge.sqlite] [--since 2026-12-09T09:00]

Reports: the ingest log lines for the run, run_log rows (equity_light / ingest_full / pipeline / pipeline_deferred)
with items, failures, measured API weight, runtime and peak RSS; which wallets got full refreshes; fill-coverage
state per tracked wallet (complete / incomplete / not tracked, gaps, truncations); current-month equity coverage.
Nothing is written and no network call is made. Standard library only.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sqlite3
import sys

LOG = os.path.expanduser("~/Library/Logs/hl-wallet-judge/ingest.log")


def iso(ms):
    return dt.datetime.utcfromtimestamp(ms / 1000).strftime("%Y-%m-%d %H:%M:%S") if ms else "-"


def assess(db_path: str, since_ms: int, log_path: str = LOG) -> dict:
    db = sqlite3.connect(db_path, timeout=30)
    db.execute("PRAGMA query_only=1")
    out: dict = {"since": iso(since_ms), "runs": [], "log": [], "coverage": {}, "current_month": {}, "refreshed": []}
    for r in db.execute("SELECT kind, started_ms, ended_ms, items, failures, api_weight, backlog, detail FROM run_log "
                        "WHERE started_ms >= ? ORDER BY started_ms", (since_ms,)):
        d = json.loads(r[7] or "{}")
        out["runs"].append({"kind": r[0], "started": iso(r[1]), "status": d.get("status") or ("complete" if r[2] else "unknown"),
                            "runtime_s": d.get("runtime_s") or (round((r[2] - r[1]) / 1000, 1) if r[2] and r[1] else None),
                            "items": r[3], "failures": r[4], "api_weight": r[5], "backlog": r[6],
                            "peak_rss_mb": d.get("peak_rss_mb"), "planned": d.get("planned"), "deferred": d.get("deferred"),
                            "continuity": d.get("continuity"), "tier2_by_group": d.get("tier2_by_group"), "cap_hit": d.get("cap_hit"),
                            "fail_detail": d.get("failures")})
        if r[0] == "ingest_full":
            out["refreshed"] = d.get("planned") or []
    wallets = [w for (w,) in db.execute("SELECT wallet FROM wallets")]
    cov = {"complete": 0, "incomplete": 0, "not_tracked": 0, "gaps_total": 0, "truncations_total": 0, "interrupted": 0, "per_wallet": []}
    for w in wallets:
        r = db.execute("SELECT data, fetched_ms FROM coverage WHERE wallet=? AND kind='fills'", (w,)).fetchone()
        c = json.loads(r[0]) if r else {}
        cc = c.get("coverage_complete")
        state = "not_tracked" if cc is None else ("complete" if cc else "incomplete")
        cov[state] += 1
        gaps = len(c.get("gaps") or []); tr = db.execute("SELECT COUNT(*) FROM fill_coverage_events WHERE wallet=?", (w,)).fetchone()[0]
        lp = c.get("last_pass") or {}
        if lp.get("status") == "interrupted":
            cov["interrupted"] += 1
        cov["gaps_total"] += gaps if state == "incomplete" else 0; cov["truncations_total"] += tr
        iv = db.execute("SELECT MIN(start_ms), MAX(end_ms), COUNT(*) FROM fill_coverage WHERE wallet=?", (w,)).fetchone()
        cov["per_wallet"].append({"wallet": w[:10], "state": state, "intervals": iv[2],
                                  "from": ("oldest available (0)" if iv[0] == 0 else iso(iv[0])) if iv[0] is not None else "-",
                                  "to": iso(iv[1]) if iv[1] else "-", "gaps": gaps, "truncations": tr, "last_pass": lp.get("status"),
                                  "fetched": iso(r[1]) if r else "-", "completeness": c.get("completeness")})
    out["coverage"] = cov
    ok = blocked = 0; reasons: dict = {}
    for (data,) in db.execute("SELECT data FROM report_cache"):
        rep = json.loads(data); m = rep["months"][-1] if rep.get("months") else None
        if not m:
            continue
        if m.get("impact_status") in ("ok", "approximate", "no_trades"):
            ok += 1
        else:
            blocked += 1; k = (m.get("equity_reason") or m.get("impact_status") or "")[:50]; reasons[k] = reasons.get(k, 0) + 1
    out["current_month"] = {"usable": ok, "blocked": blocked, "reasons": reasons}
    if os.path.exists(log_path):
        since_s = dt.datetime.utcfromtimestamp(since_ms / 1000).strftime("%Y-%m-%dT%H:%M:%SZ")
        out["log"] = [l for l in open(log_path).read().splitlines()
                      if l[:20] >= since_s and any(k in l for k in ("ingest start", "ingest exit", "light equity pass", "full refresh", "daily done",
                                                                      "report cache", "FAILED", "interrupted", "coverage"))][:60]
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--db", default=os.environ.get("WJ_DB", "wallet_judge.sqlite"))
    ap.add_argument("--since", default=None, help="UTC ISO time; default today 09:00 UTC")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    if a.since:
        since = int(dt.datetime.fromisoformat(a.since).replace(tzinfo=dt.timezone.utc).timestamp() * 1000)
    else:
        now = dt.datetime.now(dt.timezone.utc); since = int(now.replace(hour=9, minute=0, second=0, microsecond=0).timestamp() * 1000)
    r = assess(a.db, since)
    if a.json:
        print(json.dumps(r, indent=1)); return 0
    print(f"since {r['since']} UTC")
    print("runs:" if r["runs"] else "runs: NONE recorded since then")
    for x in r["runs"]:
        print(f"  {x['kind']:18} {x['started']} [{x['status']}] items={x['items']} failures={x['failures']} weight={x['api_weight']} runtime_s={x['runtime_s']} rss={x['peak_rss_mb']}"
              + (f" planned={len(x['planned'])} deferred={len(x['deferred'] or [])} continuity={len(x['continuity'] or [])}" if x["kind"] == "ingest_full" else "")
              + (f" by_group={x['tier2_by_group']} cap_hit={x['cap_hit']}" if x["kind"] == "pipeline" else ""))
        if x["fail_detail"]:
            print("     failures:", json.dumps(x["fail_detail"])[:300])
    c = r["coverage"]
    print(f"fill coverage: complete {c['complete']} / incomplete {c['incomplete']} / not tracked {c['not_tracked']} "
          f"(gaps {c['gaps_total']}, truncations {c['truncations_total']}, interrupted passes {c['interrupted']})")
    for w in c["per_wallet"]:
        if w["state"] != "not_tracked":
            print(f"  {w['wallet']} {w['state']:10} intervals={w['intervals']} {w['from']} -> {w['to']} gaps={w['gaps']} trunc={w['truncations']} pass={w['last_pass']} lifetime={w['completeness']}")
    print(f"current month start equity: usable {r['current_month']['usable']} / blocked {r['current_month']['blocked']} {r['current_month']['reasons']}")
    print("log:"); [print("  " + l) for l in r["log"]]
    return 0


if __name__ == "__main__":
    sys.exit(main())
