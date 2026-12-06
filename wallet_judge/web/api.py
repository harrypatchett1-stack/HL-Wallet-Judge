"""The web API as plain functions returning JSON-ready dicts. No FastAPI here, so every behaviour is
testable with the standard library and the launchd/ingest path never imports the web stack."""
from __future__ import annotations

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
