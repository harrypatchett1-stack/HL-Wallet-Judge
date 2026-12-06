"""Wallet Finder's assignment intents and the one write path to Apex.

An intent is a RECORD that `instance_id` should follow `wallet`. Pushing it is a separate, explicit
step: dry-run by default (nothing leaves Wallet Finder for a write), and a confirmed push first runs
the managed-mode check (docs/MANAGED_MODE.md). Refusals by Apex are recorded, never retried silently.
"""
from __future__ import annotations

import re
import time
from typing import Callable, Optional

from ..config import Settings
from ..models import ApexInstance, Assignment, AssignmentEvent
from ..store import Store
from .apex_client import ApexClient, ApexError
from .managed import check_managed_mode

ADDR = re.compile(r"^0x[0-9a-f]{40}$")
ACTIVE = ("intended", "pushed")
ISOLATION_MSG = ("multi-instance assignment is disabled until the isolation test passes - "
                 "see docs/ISOLATION_TEST.md (wallet already assigned to {other})")


class AssignmentError(Exception):
    pass


def normalise_wallet(w: str) -> str:
    w = (w or "").strip().lower()
    if not ADDR.match(w):
        raise AssignmentError(f"wallet must be a 42-char 0x hex address, got {w!r}")
    return w


def _event(store: Store, wallet: str, instance_id: str, action: str, dry_run: bool, confirmed: bool,
           outcome: str, detail: str, now_ms: int) -> None:
    store.add_assignment_event(AssignmentEvent(now_ms, wallet, instance_id, action, dry_run, confirmed, outcome, detail))


def record_intent(store: Store, wallet: str, instance_id: str, settings: Settings, actor: str = "operator",
                  reason: str = "", now_ms: Optional[int] = None) -> Assignment:
    now_ms = now_ms or int(time.time() * 1000)
    w = normalise_wallet(wallet)
    inst = store.instance(instance_id)
    if inst is None:
        raise AssignmentError(f"unknown instance {instance_id!r}")
    if not inst.enabled:
        raise AssignmentError(f"instance {instance_id!r} is disabled")
    if not settings.allow_multi_instance:
        others = [a.instance_id for a in store.assignments(wallet=w) if a.instance_id != instance_id and a.state in ACTIVE]
        if others:
            raise AssignmentError(ISOLATION_MSG.format(other=", ".join(others)))
    a = Assignment(w, instance_id, "intended", now_ms, actor, reason)
    store.put_assignment(a)
    _event(store, w, instance_id, "intend", False, False, "recorded", reason, now_ms)
    return a


def _apply(store: Store, client: ApexClient, inst: ApexInstance, a: Assignment, action: str, settings: Settings,
           confirm: bool, now_ms: int) -> dict:
    """Shared push/remove. Order matters: dry-run returns before any write; a confirmed call is blocked
    by managed mode before the client is asked to POST."""
    report = check_managed_mode(client, inst, settings)        # reads only
    would = {"method": "POST", "path": "/api/roster-follow", "body": {"addr": a.wallet, "action": action}}
    if not confirm:
        _event(store, a.wallet, a.instance_id, action, True, False, "dry_run",
               "write allowed" if report.write_allowed else "; ".join(report.reasons()), now_ms)
        return {"dry_run": True, "confirmed": False, "would_call": would, "managed_mode": report.as_dict()}
    if not report.write_allowed:
        why = "; ".join(report.reasons())
        _event(store, a.wallet, a.instance_id, action, False, True, "blocked", why, now_ms)
        raise AssignmentError(f"managed-mode check failed for {inst.id}: {why}")
    try:
        res = client.roster_follow(a.wallet, action)
    except ApexError as e:
        outcome = "refused" if e.status in (403, 409) else "error"
        _event(store, a.wallet, a.instance_id, action, False, True, outcome, str(e), now_ms)
        raise AssignmentError(f"Apex {outcome} the {action} for {a.wallet} on {inst.id}: {e}") from e
    new_state = "pushed" if action == "add" else "removed"
    store.put_assignment(Assignment(a.wallet, a.instance_id, new_state, now_ms, a.actor, a.reason))
    _event(store, a.wallet, a.instance_id, action, False, True, "ok", str(res)[:300], now_ms)
    return {"dry_run": False, "confirmed": True, "called": would, "apex": res, "state": new_state,
            "managed_mode": report.as_dict()}


def _load(store: Store, wallet: str, instance_id: str) -> tuple[ApexInstance, Assignment]:
    w = normalise_wallet(wallet)
    inst = store.instance(instance_id)
    if inst is None:
        raise AssignmentError(f"unknown instance {instance_id!r}")
    rows = store.assignments(instance_id=instance_id, wallet=w)
    if not rows:
        raise AssignmentError(f"no assignment of {w} to {instance_id}: record the intent first")
    return inst, rows[0]


def push(store: Store, client: ApexClient, wallet: str, instance_id: str, settings: Settings,
         confirm: bool = False, now_ms: Optional[int] = None) -> dict:
    """Ask the instance to FOLLOW the wallet. Dry-run unless confirm=True."""
    inst, a = _load(store, wallet, instance_id)
    if a.state == "removed":
        raise AssignmentError(f"{a.wallet} was removed from {instance_id}: record a new intent to re-add")
    return _apply(store, client, inst, a, "add", settings, confirm, now_ms or int(time.time() * 1000))


def remove(store: Store, client: ApexClient, wallet: str, instance_id: str, settings: Settings,
           confirm: bool = False, now_ms: Optional[int] = None) -> dict:
    """Ask the instance to UNFOLLOW the wallet (Apex blocklists it and prunes it). Dry-run unless confirm."""
    inst, a = _load(store, wallet, instance_id)
    return _apply(store, client, inst, a, "remove", settings, confirm, now_ms or int(time.time() * 1000))


ClientFactory = Callable[[ApexInstance], ApexClient]
