"""The web API as plain functions returning JSON-ready dicts. No FastAPI here, so every behaviour is
testable with the standard library and the launchd/ingest path never imports the web stack."""
from __future__ import annotations

import json
import os
import re
import time
from typing import Callable, Optional

from ..config import Settings
from ..instances import assignments as asg
from ..instances.apex_client import ApexClient, ApexError
from ..instances.managed import check_managed_mode
from ..instances.reconcile import reconcile, summarise
from ..models import ApexInstance
from ..store import Store

ClientFactory = Callable[[ApexInstance], ApexClient]
_ID = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")


def client_for(inst: ApexInstance, settings: Settings) -> ApexClient:
    """The token is read from the environment variable the instance names; it is never stored."""
    token = os.environ.get(inst.token_env) if inst.token_env else None
    return ApexClient(inst.base_url, token=token, timeout_s=settings.apex_timeout_s)


# ---- instances -------------------------------------------------------------------------------
def add_instance(store: Store, payload: dict, now_ms: Optional[int] = None) -> dict:
    iid = str(payload.get("id") or "").strip().lower()
    if not _ID.match(iid):
        raise ValueError("id must be 1-32 chars: lowercase letters, digits, - or _")
    url = str(payload.get("base_url") or "").strip().rstrip("/")
    if not re.match(r"^https?://[^\s/]+", url):
        raise ValueError("base_url must start with http:// or https://")
    ident = payload.get("expected_identity")
    if ident is not None and not isinstance(ident, dict):
        raise ValueError("expected_identity must be an object with root/port/title")
    existing = store.instance(iid)
    inst = ApexInstance(iid, str(payload.get("label") or iid), url, (payload.get("token_env") or None),
                        bool(payload.get("enabled", True)), existing.added_ms if existing else (now_ms or int(time.time() * 1000)),
                        ident)
    store.put_instance(inst)
    return instance_view(store, inst)


def instance_view(store: Store, inst: ApexInstance) -> dict:
    """Registry record plus the latest snapshots. Reads the store only - no network."""
    snap = lambda kind: store.instance_snapshot(inst.id, kind)  # noqa: E731
    st, roster, managed, recon, err = snap("status"), snap("roster"), snap("managed"), snap("reconciliation"), snap("error")
    status = (st[1] if st else {}) or {}
    keep = ("equity_usd", "realised_usd", "committed_usd", "open_positions", "paper_trade", "safety_mode", "epoch", "state")
    return {
        "id": inst.id, "label": inst.label, "base_url": inst.base_url, "enabled": inst.enabled,
        "token_configured": bool(inst.token_env and os.environ.get(inst.token_env)),
        "token_env": inst.token_env, "expected_identity": inst.expected_identity,
        "last_refresh_ms": max([x[0] for x in (st, roster, managed) if x] or [None]) if any((st, roster, managed)) else None,
        "status": {k: status.get(k) for k in keep if k in status},
        "roster": roster[1].get("wallets", []) if roster else None,
        "managed_mode": managed[1] if managed else None,
        "reconciliation": recon[1] if recon else None,
        "error": err[1] if err and (not st or err[0] >= st[0]) else None,
        "assignments": [a.__dict__ for a in store.assignments(instance_id=inst.id)],
    }


def instances_overview(store: Store) -> list[dict]:
    return [instance_view(store, i) for i in store.instances()]


def refresh_instance(store: Store, client: ApexClient, inst: ApexInstance, settings: Settings,
                     now_ms: Optional[int] = None) -> dict:
    """Snapshot status, roster and blocklist (reads only), run the managed-mode check and reconcile.
    Each stage is isolated so one failing endpoint still leaves the others fresh."""
    now_ms = now_ms or int(time.time() * 1000)
    errors = []
    try:
        store.put_instance_snapshot(inst.id, "status", client.status(), now_ms)
    except ApexError as e:
        errors.append(f"status: {e}")
    roster: list[str] = []
    try:
        roster = client.roster()
        store.put_instance_snapshot(inst.id, "roster", {"wallets": roster}, now_ms)
    except ApexError as e:
        errors.append(f"roster: {e}")
    blocklist: list[dict] = []
    try:
        blocklist = client.blocklist()
        store.put_instance_snapshot(inst.id, "blocklist", {"wallets": blocklist}, now_ms)
    except ApexError as e:
        errors.append(f"blocklist: {e}")
    store.put_instance_snapshot(inst.id, "managed", check_managed_mode(client, inst, settings).as_dict(), now_ms)
    if not any(e.startswith("roster") for e in errors):
        disc = reconcile(inst.id, store.assignments(instance_id=inst.id), roster, blocklist)
        store.put_instance_snapshot(inst.id, "reconciliation",
                                    {"discrepancies": [d.as_dict() for d in disc], "summary": summarise(disc)}, now_ms)
    if errors:
        store.put_instance_snapshot(inst.id, "error", {"errors": errors}, now_ms)
    else:
        store.db.execute("DELETE FROM instance_snapshots WHERE instance_id=? AND kind='error'", (inst.id,))
        store.db.commit()
    return instance_view(store, inst)


def refresh_all(store: Store, client_factory: ClientFactory, settings: Settings, now_ms: Optional[int] = None) -> list[dict]:
    return [refresh_instance(store, client_factory(i), i, settings, now_ms) for i in store.instances() if i.enabled]


# ---- wallets (from the precomputed report cache) ----------------------------------------------
def wallets_overview(store: Store) -> list[dict]:
    assigned: dict[str, list[str]] = {}
    for a in store.assignments():
        if a.state in asg.ACTIVE:
            assigned.setdefault(a.wallet, []).append(a.instance_id)
    out = []
    for w, (t, r) in sorted(store.report_cache_all().items()):
        s, rp = r.get("impact_summary", {}), r.get("repeatability", {})
        vel, ee, cp = r.get("velocity", {}), r.get("early_edge", {}), r.get("copyability") or {}
        out.append({
            "wallet": w, "computed_ms": t, "flags": r.get("flags", []),
            "active_months": s.get("active_months"), "months_with_impact_pct": s.get("months_with_impact_pct"),
            "total_net_pnl_usd": s.get("total_net_pnl_usd"),
            "repeatability": rp.get("label"), "velocity": vel.get("label") if isinstance(vel, dict) else None,
            "early_edge": ee.get("label"), "copyable_pct": (cp.get("summary") or {}).get("copyable_pct") if cp else None,
            "completeness": (r.get("coverage") or {}).get("completeness"),
            "assigned_to": assigned.get(w, []),
        })
    return out


def wallet_detail(store: Store, wallet: str) -> Optional[dict]:
    hit = store.report_cache(wallet.lower())
    if not hit:
        return None
    t, r = hit
    return {"computed_ms": t, "report": r, "assignments": [a.__dict__ for a in store.assignments(wallet=wallet.lower())]}


# ---- assignments -----------------------------------------------------------------------------
def assignments_overview(store: Store, instance_id: Optional[str] = None) -> list[dict]:
    recon: dict[str, dict] = {}
    for inst in store.instances():
        snap = store.instance_snapshot(inst.id, "reconciliation")
        for d in (snap[1].get("discrepancies", []) if snap else []):
            recon.setdefault((d["instance_id"], d["wallet"]), []).append(d["kind"])
    return [dict(a.__dict__, discrepancies=recon.get((a.instance_id, a.wallet), []))
            for a in store.assignments(instance_id=instance_id)]


def create_assignment(store: Store, payload: dict, settings: Settings, now_ms: Optional[int] = None) -> dict:
    a = asg.record_intent(store, str(payload.get("wallet") or ""), str(payload.get("instance_id") or ""), settings,
                          actor=str(payload.get("actor") or "operator"), reason=str(payload.get("reason") or ""), now_ms=now_ms)
    return a.__dict__


def push_assignment(store: Store, client_factory: ClientFactory, settings: Settings, payload: dict,
                    now_ms: Optional[int] = None) -> dict:
    inst = store.instance(str(payload.get("instance_id") or ""))
    if inst is None:
        raise asg.AssignmentError("unknown instance")
    return asg.push(store, client_factory(inst), str(payload.get("wallet") or ""), inst.id, settings,
                    confirm=bool(payload.get("confirm") is True), now_ms=now_ms)


def remove_assignment(store: Store, client_factory: ClientFactory, settings: Settings, payload: dict,
                      now_ms: Optional[int] = None) -> dict:
    inst = store.instance(str(payload.get("instance_id") or ""))
    if inst is None:
        raise asg.AssignmentError("unknown instance")
    return asg.remove(store, client_factory(inst), str(payload.get("wallet") or ""), inst.id, settings,
                      confirm=bool(payload.get("confirm") is True), now_ms=now_ms)


def events(store: Store, limit: int = 200, instance_id: Optional[str] = None) -> list[dict]:
    return [e.__dict__ for e in store.assignment_events(limit=limit, instance_id=instance_id)]


def guards(settings: Settings) -> dict:
    return {"allow_live_writes": settings.allow_live_writes, "allow_multi_instance": settings.allow_multi_instance,
            "isolation_test": "docs/ISOLATION_TEST.md", "managed_mode": "docs/MANAGED_MODE.md"}


# =====================================================================================================
# M2 discovery: candidates, evidence, trades, decisions, runs. Plain dicts; no FastAPI here.
# =====================================================================================================
from ..discovery import pipeline as _pl                      # noqa: E402
from ..discovery.sources import add_manual as _add_manual   # noqa: E402
from ..trades import build_round_trips, positions_at         # noqa: E402


def _why_entered(store: Store, address: str) -> list[dict]:
    """Provenance straight from sightings: per source, what was observed. Nothing summarised away."""
    rows = store.sightings(address, limit=5000)
    by: dict[str, dict] = {}
    for r in rows:
        d = by.setdefault(r.source, {"source": r.source, "buckets": 0, "count": 0, "coins": {}, "first_ms": r.minute_ms,
                                      "last_ms": r.minute_ms, "seed_counterparties": set(), "vaults": [], "notes": []})
        d["buckets"] += 1; d["count"] += r.count
        d["first_ms"], d["last_ms"] = min(d["first_ms"], r.minute_ms), max(d["last_ms"], r.minute_ms)
        try:
            det = json.loads(r.detail or "{}")
        except ValueError:
            det = {}
        if r.source == "ws_trades":
            d["coins"][r.coin] = d["coins"].get(r.coin, 0) + r.count
            d["seed_counterparties"].update(det.get("seed_counterparties") or [])
        elif r.source == "vault":
            d["vaults"].append({"vault": r.coin, "name": det.get("name"), "tvl": det.get("tvl"), "created_ms": det.get("created_ms"),
                                "is_closed": det.get("is_closed")})
        elif r.source == "manual":
            d["notes"].append(det.get("note", ""))
    out = []
    for d in by.values():
        d["seed_counterparties"] = sorted(d["seed_counterparties"])
        d["coins"] = dict(sorted(d["coins"].items(), key=lambda kv: -kv[1])[:12])
        out.append(d)
    return sorted(out, key=lambda d: d["source"])


def _links(store: Store, address: str) -> dict:
    """Relationships this address takes part in, split by the role it plays in each. Never inferred."""
    out = {"as_vault": [], "as_leader": []}
    for v in store.vault_links(address):
        d = {"vault": v.vault_address, "leader": v.leader_address, "relationship": v.relationship, "name": v.name,
             "tvl": v.tvl, "is_closed": v.is_closed, "followers": v.followers if v.followers >= 0 else None,
             "leader_fraction": v.leader_fraction if v.leader_fraction >= 0 else None, "source": v.source,
             "parent": v.parent_address or None, "children": json.loads(v.child_addresses or "[]")}
        (out["as_vault"] if v.vault_address == address else out["as_leader"]).append(d)
    return out


def candidate_row(store: Store, c, with_why: bool = True) -> dict:
    t1, t2, rc = store.tier1(c.address), store.tier2(c.address), store.report_cache(c.address)
    rep = rc[1] if rc else None
    row = {**c.__dict__, "roles": sorted(c.role_set), "links": _links(store, c.address),
           # tier2 first, then tier1; a tier2 row written before scopes existed falls through to tier1's
           "performance_scope": ((t2 and t2["metrics"].get("scope")) or (t1 and t1["metrics"].get("scope")) or None),
           "sighting_summary": store.sighting_summary(c.address),
           "tier1": t1["metrics"] if t1 else None, "tier1_fetched_ms": t1["fetched_ms"] if t1 else None,
           "tier2": t2["metrics"] if t2 else None, "tier2_computed_ms": t2["computed_ms"] if t2 else None,
           "approved": None, "report_computed_ms": rc[0] if rc else None}
    if rep:
        row["approved"] = {"repeatability": (rep.get("repeatability") or {}).get("label"),
                           "early_edge": (rep.get("early_edge") or {}).get("label"),
                           "velocity": (rep.get("velocity") or {}).get("label") if isinstance(rep.get("velocity"), dict) else None,
                           "months_with_impact_pct": (rep.get("impact_summary") or {}).get("months_with_impact_pct"),
                           "active_months": (rep.get("impact_summary") or {}).get("active_months"),
                           "total_net_pnl_usd": (rep.get("impact_summary") or {}).get("total_net_pnl_usd"),
                           "completeness": (rep.get("coverage") or {}).get("completeness"), "flags": rep.get("flags", [])}
    if with_why:
        row["why_entered"] = _why_entered(store, c.address)
    return row


def candidates_overview(store: Store, status: Optional[str] = None, decision: Optional[str] = None,
                        profile: Optional[str] = None, limit: int = 500) -> list[dict]:
    rows = []
    for c in store.candidates(status=status, decision=decision, limit=limit * 3):
        if profile is not None and c.profile != profile:
            continue
        rows.append(candidate_row(store, c, with_why=True))
        if len(rows) >= limit:
            break
    return rows


def candidate_counts(store: Store) -> dict:
    by_status = {r[0]: r[1] for r in store.db.execute("SELECT status, COUNT(*) FROM candidates GROUP BY status")}
    by_decision = {r[0]: r[1] for r in store.db.execute("SELECT decision, COUNT(*) FROM candidates GROUP BY decision")}
    by_evidence = {r[0]: r[1] for r in store.db.execute("SELECT evidence_level, COUNT(*) FROM candidates GROUP BY evidence_level")}
    new_24h = store.db.execute("SELECT COUNT(*) FROM candidates WHERE first_seen_ms >= ?", (int(time.time() * 1000) - 86_400_000,)).fetchone()[0]
    # split by entity role for the observation-period reporting (an address can hold several roles)
    by_role = {}
    for roles, n in store.db.execute("SELECT COALESCE(roles,''), COUNT(*) FROM candidates GROUP BY roles"):
        for r in (roles.split(",") if roles else ["(none yet)"]):
            by_role[r] = by_role.get(r, 0) + n
    by_role_status = {}
    for roles, status, n in store.db.execute("SELECT COALESCE(roles,''), status, COUNT(*) FROM candidates GROUP BY roles, status"):
        key = "vault" if "vault" in (roles or "").split(",") else ("vault_leader" if "vault_leader" in (roles or "").split(",") else "wallet")
        by_role_status.setdefault(key, {})[status] = by_role_status.setdefault(key, {}).get(status, 0) + n
    return {"by_status": by_status, "by_decision": by_decision, "by_evidence": by_evidence, "new_24h": new_24h,
            "total": sum(by_status.values()), "by_role": by_role, "by_entity_status": by_role_status}


def fill_coverage_summary(cov, truncations: int = 0) -> dict:
    """Collection coverage for the Trades banner, from the stored Coverage fields only. Three states:
    complete (one queried range from HL's OLDEST CURRENTLY AVAILABLE fill to the last pass - not lifetime; lifetime is
    what the separate completeness signal judges), incomplete (gaps and/or known truncations), not_tracked (coverage
    rows written before interval tracking existed)."""
    if cov is None or getattr(cov, "coverage_complete", None) is None:
        return {"state": "not_tracked", "gaps": None, "truncations": None, "covered_from_ms": None, "covered_to_ms": None,
                "text": "Collection coverage: not yet tracked (recorded from this wallet's next full refresh)."}
    iv = cov.covered or []
    cf, ct = (iv[0][0], iv[-1][1]) if iv else (None, None)
    last = cov.last_pass or {}
    trunc = truncations if truncations else int(last.get("truncation_events") or 0)
    if cov.coverage_complete:
        return {"state": "complete", "gaps": 0, "truncations": 0, "covered_from_ms": cf, "covered_to_ms": ct,
                "text": "Collection coverage: complete from HL's oldest currently available fill to the last pass "
                        "(every queried range answered; lifetime completeness is judged separately below)."}
    n = len(cov.gaps or [])
    parts = [f"{n} unqueried gap(s)"] if n else []
    if trunc:
        parts.append(f"{trunc} known truncation(s): fills beyond a full page inside one millisecond are unobtainable")
    if last.get("status") == "interrupted":
        parts.append("last pass interrupted; resumes next refresh")
    return {"state": "incomplete", "gaps": n, "truncations": trunc, "covered_from_ms": cf, "covered_to_ms": ct,
            "text": "Collection coverage: incomplete - " + ("; ".join(parts) if parts else "queried ranges do not yet reach the present") + "."}


def trade_view(store: Store, address: str, fills_limit: int = 200, fills_offset: int = 0) -> Optional[dict]:
    """Round trips, open positions and raw fills - framed by what the public fills DO cover. Never implies
    the full account: the banner carries completeness, the covered window, and the live reconciliation."""
    a = address.lower()
    fills = store.fills(a)
    if not fills:
        return None
    perp = [f for f in fills if f.is_perp]
    cov = store.coverage(a, "fills")
    recon = next((n for n in (cov.notes if cov else []) if n.startswith("positions reconciliation")), None)
    rts = build_round_trips(perp)
    marks = store.latest_marks()
    pos = positions_at(perp, 2 ** 62)
    fc = fill_coverage_summary(cov, len(store.fill_coverage_events(a)))
    # the structured coverage line replaces the free-text coverage notes the collector writes, to avoid saying it twice
    notes = [n for n in (cov.notes if cov else []) if not n.startswith(("fill coverage incomplete", "collection interrupted"))
             and "same-millisecond page truncation" not in n]
    return {
        "banner": {"source": "public Hyperliquid perp fills via userFillsByTime", "fills_from_ms": fills[0].time_ms,
                   "fills_to_ms": fills[-1].time_ms, "perp_fills": len(perp),
                   "completeness": cov.completeness if cov else "unknown", "coverage_notes": notes,
                   "fill_coverage": fc,
                   "reconciliation": recon, "scope": "HIP-3 dexes included; spot and other venues excluded",
                   "pnl_caption": "realised P&L on observed perp fills - not account P&L"},
        "round_trips": [{"coin": r.coin, "direction": r.direction, "open_ms": r.open_ms, "close_ms": r.close_ms,
                         "closed_pnl": round(r.closed_pnl, 2), "fees": round(r.fees, 2), "net_pnl": round(r.net_pnl, 2),
                         "fills": r.fill_count, "status": r.close_status, "opened_before_data": r.opened_before_data}
                        for r in sorted(rts, key=lambda r: -(r.close_ms or r.open_ms))],
        "open_positions": [{"coin": c, "size": p.size, "avg_entry": p.avg_entry,
                            "mark": (marks.get(c) or (None, None))[1], "entry_known": p.avg_entry is not None}
                           for c, p in sorted(pos.items())],
        "fills_total": len(perp),
        "fills": [{"time_ms": f.time_ms, "coin": f.coin, "dir": f.dir, "side": f.side, "px": f.px, "sz": f.sz,
                   "start_position": f.start_position, "closed_pnl": f.closed_pnl, "fee": f.fee, "builder_fee": f.builder_fee,
                   "tid": f.tid, "liquidation": f.liquidation}
                  for f in list(reversed(perp))[fills_offset:fills_offset + fills_limit]],
    }


def candidate_detail(store: Store, address: str) -> Optional[dict]:
    c = store.candidate(address)
    if c is None:
        return None
    row = candidate_row(store, c, with_why=True)
    rc = store.report_cache(c.address)
    row["report"] = rc[1] if rc else None
    row["events"] = [e.__dict__ for e in store.candidate_events(c.address, limit=100)]
    return row


def compare(store: Store, addresses: list[str]) -> list[dict]:
    out = []
    for a in addresses[:6]:
        c = store.candidate(a)
        if c:
            out.append(candidate_row(store, c, with_why=False))
    return out


def decide(store: Store, payload: dict) -> dict:
    c = _pl.set_decision(store, str(payload.get("address") or ""), str(payload.get("decision") or ""),
                         str(payload.get("note") or ""))
    return candidate_row(store, c, with_why=False)


def unscreen(store: Store, address: str) -> dict:
    return candidate_row(store, _pl.unscreen(store, address), with_why=False)


def queue_now(store: Store, address: str) -> dict:
    return candidate_row(store, _pl.queue_now(store, address), with_why=False)


def add_manual_candidate(store: Store, payload: dict) -> dict:
    return candidate_row(store, _add_manual(store, str(payload.get("address") or ""), str(payload.get("note") or "")))


def runs_overview(store: Store) -> dict:
    now_ms = int(time.time() * 1000); day0 = now_ms - now_ms % 86_400_000
    t1, _ = store.day_counts("tier1", day0); t2, _ = store.day_counts("tier2", day0)
    return {"today": {"tier1_done": t1, "tier2_done": t2}, "pipeline_runs": store.runs("pipeline", 20),
            "stream_runs": store.stream_runs(10)}


# =====================================================================================================
# Plain-English summary (presentation only). Derived strictly from stored fields; no new metrics.
# Bands are labels for presentation, always shown next to the actual value, never used in scoring.
# =====================================================================================================
POSITIVE_BANDS = ((0.67, "most"), (0.40, "about half"), (0.0, "few"))                       # >=67 | >=40 & <67 | <40
CONCENTRATION_BANDS = ((0.50, "depends heavily on one month"), (0.25, "one month stands out"), (0.0, "spread out"))


def positive_band(share):
    if share is None:
        return None
    for lo, label in POSITIVE_BANDS:
        if share >= lo:
            return label
    return "few"


def concentration_band(share):
    if share is None:
        return None
    for lo, label in CONCENTRATION_BANDS:
        if share >= lo:
            return label
    return "spread out"


_IDENTITY = {
    "vault": ("Pooled vault", "A pooled vault: many people's money traded as one account. Every figure here is the vault's result, not its manager's personal trading."),
    "vault_leader": ("Wallet that runs a vault", "An individual wallet that also manages a vault. Its own summary figures may include the vault's results, so they are not treated as this wallet's personal record."),
    "vault_and_leader": ("Pooled vault that also runs other vaults", "A pooled vault whose address also manages other vaults. Figures here are this vault's own results."),
    "wallet": ("Individual wallet", "An individual trading account on Hyperliquid."),
}
_COMPLETENESS = {
    "complete": "Trade history appears complete: the earliest trade we hold is within two weeks of the account's first activity.",
    "possibly_truncated": "Trade history may be incomplete: the earliest trade we hold is long after the account's first activity.",
    "truncated": "Trade history is incomplete: the exchange did not return the oldest trades, so results start partway through{since}.",
}


def _kind(roles) -> str:
    r = set(roles or [])
    if "vault" in r and "vault_leader" in r:
        return "vault_and_leader"
    if "vault" in r:
        return "vault"
    if "vault_leader" in r:
        return "vault_leader"
    return "wallet"


def _month_label(ms) -> str:
    return time.strftime("%B %Y", time.gmtime(ms / 1000)) if ms else ""


def summarize(row: dict, guard_detail: Optional[str] = None, queue_position: Optional[int] = None) -> dict:
    kind = _kind(row.get("roles"))
    title, identity_sentence = _IDENTITY[kind]
    t1, t2 = row.get("tier1"), row.get("tier2")
    legacy = bool(t2) and "scope" not in t2                    # a Tier-2 record from before scopes existed: never used as a basis
    basis_metrics, basis = None, None
    # A full check whose trade history holds no completed month (months_active == 0) has nothing to chart; the
    # estimate is shown instead and the evidence says so. Both sets of figures stay separate - never merged.
    trades_empty = bool(t2) and not legacy and not (t2.get("months_active") or 0)
    if t2 and not legacy and not trades_empty:
        basis_metrics, basis = t2, "trades"
    elif t1:
        basis_metrics, basis = t1, "estimate"
    elif t2 and not legacy:
        basis_metrics, basis = t2, "trades"
    m = basis_metrics or {}
    series = sorted(((k, round(float(v), 2)) for k, v in (m.get("monthly") or {}).items()))
    perf = {"basis": basis,
            "basis_label": {"trades": "Based on its public trades", "estimate": "Estimate from the exchange's weekly summary", None: "No performance data yet"}[basis],
            "series": series, "net_total": m.get("net_total"), "months_active": m.get("months_active"),
            "best_month": m.get("best_month"), "worst_month": m.get("worst_month"),
            "note": None if series else ("No completed months of results yet." if basis else "Nothing has been checked yet.")}

    share, months = m.get("positive_month_share"), m.get("months_active") or 0
    consistency = {"label": positive_band(share), "share": share, "months": months or None,
                   "positive": int(round(share * months)) if share is not None and months else None,
                   "reason": None if share is not None else (m.get("evidence_note") or "no completed months of results")}
    cshare = m.get("best_month_share")
    concentration = {"label": concentration_band(cshare), "share": cshare,
                     "reason": None if cshare is not None else (m.get("best_month_share_note") or ("not computed" if basis else "no data"))}
    dependability = {"max_drawdown_usd": m.get("max_drawdown_usd"), "drawdown_now_usd": m.get("drawdown_now_usd"),
                     "recent_3m_net": m.get("recent_3m_net"), "prior_net": m.get("prior_net")}

    points = []
    if basis == "trades":
        points.append("Figures come from this account's individual trades as recorded by the exchange.")
    elif basis == "estimate":
        points.append("Figures are a rough estimate from the exchange's weekly summary, not from its trades; whether open positions are included is unverified.")
    if trades_empty and basis == "estimate":
        since = f" (we hold trades from {_month_label(t2.get('history_from_ms'))})" if t2.get("history_from_ms") else ""
        points.append("A full check of its trades has been run, but the trade history we hold covers no completed month yet"
                      + since + ", so the chart shows the estimate instead.")
    if kind in ("vault", "vault_and_leader"):
        points.append("This is a pooled account: results belong to the vault, not to any one person.")
    if (t1 or {}).get("may_include_vault_pnl"):
        points.append("This wallet runs a vault; its summary figures may include the vault's results and are not treated as its personal record.")
    # completeness is a property of the TRADE history, so its wording and start month always come from the trades
    # record (or the approved report), never from the estimate - even when the estimate is what is charted
    trades_rec = t2 if (t2 and not legacy) else {}
    comp = trades_rec.get("completeness") or (row.get("approved") or {}).get("completeness")
    if comp in _COMPLETENESS:
        since = f" (from {_month_label(trades_rec.get('history_from_ms'))})" if trades_rec.get("history_from_ms") else ""
        points.append(_COMPLETENESS[comp].format(since=since))
    ev_level, ev_note = m.get("evidence_level"), m.get("evidence_note")
    if basis and ev_level:
        counts = f"{months} completed month(s)" + (f", {m.get('round_trips_total')} complete trade(s)" if m.get("round_trips_total") is not None else "")
        src = " in the estimate" if basis == "estimate" else ""
        points.append({"adequate": f"Enough completed months{src} to read a pattern: {counts}.", "thin": f"Thin evidence{src}: {counts}" + (f" — {ev_note}" if ev_note else "") + ".",
                       "none": "No completed months of results yet."}.get(ev_level, ev_note or ""))
    if legacy:
        points.append("An older full-check record from before the current rules exists for this address; it is not used here.")
    for f in (row.get("approved") or {}).get("flags", []) or []:
        if f.startswith("UNREALISED_WARNING"):
            # the stored warning fires for a large unrealised loss OR when unrealised P&L could not be computed: repeat it, don't interpret it
            points.append("Warning on open positions at the latest month end: " + f.split(": ", 1)[-1].split(";")[0] + ".")
        elif f == "POSITIONS_DONT_RECONCILE":
            points.append("The positions rebuilt from its trades do not match the live account, so some trades are missing.")
    evidence = {"headline": perf["basis_label"], "points": points, "legacy_unscoped": legacy,
                "may_include_vault_pnl": bool((t1 or {}).get("may_include_vault_pnl")), "completeness": comp}

    st, dec = row.get("status"), row.get("decision") or "undecided"
    hint = ""
    if guard_detail and "}" in guard_detail:
        hint = guard_detail[guard_detail.rfind("}") + 1:].strip(" .")
    heads = {"new": ("Waiting for a first quick check.", "The first check is an estimate from the exchange's weekly summary."),
             "tier1_pending": ("Waiting for a first quick check.", "The first check is an estimate from the exchange's weekly summary."),
             "tier1_done": ("In the queue for a full check of its public trades.", None),
             "queued": ("In the queue for a full check of its public trades.", None),
             "evaluating": ("A full check is running now.", None),
             "evaluated": ("Full check complete.", None),
             "no_perp_fills": ("Cannot be evaluated as a trader: no trades of its own were found.", hint or None),
             "failed": ("The last check failed and will be retried.", (row.get("last_error") or "")[:160] or None),
             "screened_out": (f"Set aside automatically (rule: {row.get('screen_rule') or 'unknown'}). This can be reversed.", None)}
    headline, detail = heads.get(st, (st or "", None))
    if st in ("tier1_done", "queued") and queue_position:
        detail = f"Queue position {queue_position:,} (queue order is about what to check next, not about quality)."
    decision_text = None if dec == "undecided" else f"Your decision: {dec}" + (f" — {row['decision_note']}" if row.get("decision_note") else "")
    next_step = {"headline": headline, "detail": detail, "decision": decision_text, "queue_position": queue_position}
    return {"identity": {"kind": kind, "title": title, "sentence": identity_sentence}, "performance": perf,
            "consistency": consistency, "concentration": concentration, "dependability": dependability,
            "evidence": evidence, "next_step": next_step}


def _queue_positions(store: Store) -> dict:
    return {c.address: i + 1 for i, c in enumerate(store.candidates(status="queued", order="priority DESC, first_seen_ms ASC"))}


def _latest_guard(store: Store, address: str) -> Optional[str]:
    for e in store.candidate_events(address, limit=50):
        if e.kind == "guard":
            return e.detail
    return None


def with_summary(store: Store, row: dict, positions: Optional[dict] = None) -> dict:
    positions = positions if positions is not None else _queue_positions(store)
    guard = _latest_guard(store, row["address"]) if row.get("status") == "no_perp_fills" else None
    row["summary"] = summarize(row, guard, positions.get(row["address"]))
    return row


def candidates_overview_v2(store: Store, status: Optional[str] = None, decision: Optional[str] = None,
                           limit: int = 500) -> list[dict]:
    positions = _queue_positions(store)
    return [with_summary(store, r, positions) for r in candidates_overview(store, status, decision, None, limit)]


def candidate_detail_v2(store: Store, address: str) -> Optional[dict]:
    d = candidate_detail(store, address)
    return with_summary(store, d) if d else None


def compare_v2(store: Store, addresses: list[str]) -> list[dict]:
    positions = _queue_positions(store)
    return [with_summary(store, r, positions) for r in compare(store, addresses)]
