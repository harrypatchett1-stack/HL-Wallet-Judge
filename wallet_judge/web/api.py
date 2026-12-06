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
    return {
        "banner": {"source": "public Hyperliquid perp fills via userFillsByTime", "fills_from_ms": fills[0].time_ms,
                   "fills_to_ms": fills[-1].time_ms, "perp_fills": len(perp),
                   "completeness": cov.completeness if cov else "unknown", "coverage_notes": cov.notes if cov else [],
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
