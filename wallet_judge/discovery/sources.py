"""Candidate sources other than the live stream: vault leaders and manual entry. Every entry is a
Sighting with full provenance; nothing is ranked by P&L here."""
from __future__ import annotations

import json
import re
import time
import urllib.request
from typing import Callable, Optional

from ..models import ROLE_LEADER, ROLE_VAULT, Candidate, CandidateEvent, Sighting, VaultLink
from ..store import Store

VAULTS_URL = "https://stats-data.hyperliquid.xyz/Mainnet/vaults"
ADDR = re.compile(r"^0x[0-9a-f]{40}$")
MINUTE = 60_000


def _fetch_vaults(url: str = VAULTS_URL, timeout: float = 60.0) -> list:
    with urllib.request.urlopen(urllib.request.Request(url), timeout=timeout) as r:
        return json.loads(r.read())


def ensure_candidate(store: Store, address: str, now_ms: int, actor: str = "pipeline") -> Candidate:
    """Create the candidate row if new (status `new`), else bump last_seen. Never touches the decision."""
    a = address.lower()
    c = store.candidate(a)
    if c is None:
        c = Candidate(a, now_ms, now_ms)
        store.put_candidate(c)
        store.add_candidate_event(CandidateEvent(now_ms, a, "status", "", "new", actor, "first sighting"))
    elif now_ms > c.last_seen_ms:
        c = Candidate(**{**c.__dict__, "last_seen_ms": now_ms})
        store.put_candidate(c)
    return c


def add_role(store: Store, address: str, role: str, now_ms: int, detail: str = "") -> Candidate:
    """Roles accumulate; nothing is ever removed or made exclusive."""
    c = ensure_candidate(store, address, now_ms)
    if role in c.role_set:
        return c
    roles = ",".join(sorted(c.role_set | {role}))
    new = Candidate(**{**c.__dict__, "roles": roles})
    store.put_candidate(new)
    store.add_candidate_event(CandidateEvent(now_ms, c.address, "role", c.roles, roles, "pipeline", detail))
    return new


def import_vault_leaders(store: Store, fetch: Optional[Callable[[], list]] = None, limit: Optional[int] = None,
                         now_ms: Optional[int] = None) -> dict:
    """The public vault list -> vault_links (vault <-> leader, with relationship and provenance), the VAULT
    ADDRESS as an evaluable `vault` entity (vaults trade: the fills live on the vault address), and the
    leader as a wallet carrying the `vault_leader` role. Nothing is inferred about the leader's own trading."""
    now_ms = now_ms or int(time.time() * 1000)
    rows = (fetch or _fetch_vaults)()
    rows = rows if isinstance(rows, list) else rows.get("vaults", [])
    rows.sort(key=lambda r: -float((r.get("summary") or r).get("tvl") or 0))
    if limit:
        rows = rows[:limit]
    sightings, leaders, vault_addrs, skipped, links = [], set(), set(), 0, 0
    for r in rows:
        s = r.get("summary") or r
        leader = str(s.get("leader") or "").lower()
        vault_addr = str(s.get("vaultAddress") or "").lower()
        if not ADDR.match(leader) or not ADDR.match(vault_addr):
            skipped += 1
            continue
        rel = s.get("relationship") or {}
        rel_type = str(rel.get("type") or "normal")
        rel_data = rel.get("data") or {}
        children = rel_data.get("childAddresses") or []
        if children and rel_type == "normal":
            rel_type = "parent"
        store.put_vault_link(VaultLink(vault_addr, leader, rel_type, str(rel_data.get("parentAddress") or "").lower(),
                                       json.dumps([str(c).lower() for c in children]), str(s.get("name") or ""),
                                       int(s.get("createTimeMillis") or 0), float(s.get("tvl") or 0), bool(s.get("isClosed")),
                                       source="vault_list", observed_ms=now_ms))
        links += 1
        detail = {"vault_address": vault_addr, "name": s.get("name"), "tvl": s.get("tvl"), "is_closed": s.get("isClosed"),
                  "created_ms": s.get("createTimeMillis"), "apr": r.get("apr"), "relationship": rel_type,
                  "pnl_points": len(r.get("pnls") or []) if isinstance(r.get("pnls"), list) else None}
        # provenance on BOTH sides: the leader was found via this vault; the vault is itself an entity
        sightings.append(Sighting(leader, "vault", vault_addr, now_ms - now_ms % MINUTE, 1, json.dumps(detail, default=str)))
        sightings.append(Sighting(vault_addr, "vault_address", leader, now_ms - now_ms % MINUTE, 1, json.dumps(detail, default=str)))
        leaders.add(leader); vault_addrs.add(vault_addr)
    store.upsert_sightings(sightings)
    for a in leaders:
        add_role(store, a, ROLE_LEADER, now_ms, "leads a vault (vault list)")
    for v in vault_addrs:
        add_role(store, v, ROLE_VAULT, now_ms, "is a vault (vault list)")
        _unscreen_legacy_vault(store, v, now_ms)
    return {"vaults": len(rows), "leaders": len(leaders), "vault_addresses": len(vault_addrs), "links": links, "skipped": skipped}


def _unscreen_legacy_vault(store: Store, address: str, now_ms: int) -> None:
    """Migration (2026-12-06): vault addresses used to be screened out as `is_vault`. They are now evaluable
    vault entities. Only the screen is lifted; decisions, sightings and events are untouched."""
    c = store.candidate(address)
    if c is not None and c.status == "screened_out" and c.screen_rule == "is_vault":
        store.put_candidate(Candidate(**{**c.__dict__, "status": "new", "screen_rule": ""}))
        store.add_candidate_event(CandidateEvent(now_ms, address, "screen", "is_vault", "", "pipeline",
                                                 "migration: vault addresses are evaluable vault entities"))


def migrate_legacy_vault_screens(store: Store, now_ms: Optional[int] = None) -> int:
    """Lift every legacy `is_vault` screen and give those addresses the vault role from existing provenance."""
    now_ms = now_ms or int(time.time() * 1000)
    n = 0
    for c in store.candidates(status="screened_out"):
        if c.screen_rule == "is_vault":
            add_role(store, c.address, ROLE_VAULT, now_ms, "migration from is_vault screen")
            _unscreen_legacy_vault(store, c.address, now_ms)
            n += 1
    return n


def add_manual(store: Store, address: str, note: str = "", now_ms: Optional[int] = None) -> Candidate:
    now_ms = now_ms or int(time.time() * 1000)
    a = address.strip().lower()
    if not ADDR.match(a):
        raise ValueError("address must be a 42-char 0x hex address")
    store.upsert_sightings([Sighting(a, "manual", "", now_ms - now_ms % MINUTE, 1, json.dumps({"note": note}))])
    c = ensure_candidate(store, a, now_ms, actor="operator")
    store.add_candidate_event(CandidateEvent(now_ms, a, "note", "", "manual", "operator", note))
    return c
