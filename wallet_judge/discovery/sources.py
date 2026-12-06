"""Candidate sources other than the live stream: vault leaders and manual entry. Every entry is a
Sighting with full provenance; nothing is ranked by P&L here."""
from __future__ import annotations

import json
import re
import time
import urllib.request
from typing import Callable, Optional

from ..models import Candidate, CandidateEvent, Sighting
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


def import_vault_leaders(store: Store, fetch: Optional[Callable[[], list]] = None, limit: Optional[int] = None,
                         now_ms: Optional[int] = None) -> dict:
    """Vault leaders are traders with a public vault track record. Records one sighting per vault (so a
    leader of three vaults has three provenance rows) and remembers the vault addresses themselves so
    they can be screened out as non-traders."""
    now_ms = now_ms or int(time.time() * 1000)
    rows = (fetch or _fetch_vaults)()
    rows = rows if isinstance(rows, list) else rows.get("vaults", [])
    rows.sort(key=lambda r: -float((r.get("summary") or r).get("tvl") or 0))
    if limit:
        rows = rows[:limit]
    sightings, leaders, vault_addrs, skipped = [], set(), set(), 0
    for r in rows:
        s = r.get("summary") or r
        leader = str(s.get("leader") or "").lower()
        vault_addr = str(s.get("vaultAddress") or "").lower()
        if not ADDR.match(leader):
            skipped += 1
            continue
        if ADDR.match(vault_addr):
            vault_addrs.add(vault_addr)
        detail = {"vault_address": vault_addr, "name": s.get("name"), "tvl": s.get("tvl"), "is_closed": s.get("isClosed"),
                  "created_ms": s.get("createTimeMillis"), "apr": r.get("apr"),
                  "pnl_points": len(r.get("pnls") or []) if isinstance(r.get("pnls"), list) else None}
        sightings.append(Sighting(leader, "vault", vault_addr, now_ms - now_ms % MINUTE, 1, json.dumps(detail, default=str)))
        leaders.add(leader)
    store.upsert_sightings(sightings)
    for a in leaders:
        ensure_candidate(store, a, now_ms)
    for v in vault_addrs:
        _mark_vault_address(store, v, now_ms)
    return {"vaults": len(rows), "leaders": len(leaders), "vault_addresses": len(vault_addrs), "skipped": skipped}


def _mark_vault_address(store: Store, address: str, now_ms: int) -> None:
    """A vault address is a pool, not a trader - but vaults DO trade, so they will show up in the live
    feed. Register it now as a candidate screened out by the named, reversible rule `is_vault`, so a
    later sighting bumps last_seen instead of admitting it as a fresh trader. The fact is kept as a
    sighting of source `vault_address`."""
    store.upsert_sightings([Sighting(address, "vault_address", "", now_ms - now_ms % MINUTE, 1, "{}")])
    c = ensure_candidate(store, address, now_ms)
    if c.status != "screened_out":
        store.put_candidate(Candidate(**{**c.__dict__, "status": "screened_out", "screen_rule": "is_vault"}))
        store.add_candidate_event(CandidateEvent(now_ms, address, "screen", c.status, "screened_out", "pipeline", "is_vault"))


def add_manual(store: Store, address: str, note: str = "", now_ms: Optional[int] = None) -> Candidate:
    now_ms = now_ms or int(time.time() * 1000)
    a = address.strip().lower()
    if not ADDR.match(a):
        raise ValueError("address must be a 42-char 0x hex address")
    store.upsert_sightings([Sighting(a, "manual", "", now_ms - now_ms % MINUTE, 1, json.dumps({"note": note}))])
    c = ensure_candidate(store, a, now_ms, actor="operator")
    store.add_candidate_event(CandidateEvent(now_ms, a, "note", "", "manual", "operator", note))
    return c
