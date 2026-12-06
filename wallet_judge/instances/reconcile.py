"""Compare Wallet Finder's intents with what an instance actually follows. Pure: returns
discrepancies, mutates nothing, corrects nothing. Autonomous prunes by Apex show up here as
`apex_removed` rather than being suppressed (docs/MANAGED_MODE.md)."""
from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Iterable, Sequence

from ..models import Assignment

NOT_YET_PUSHED = "not_yet_pushed"            # intended, not on the roster, never pushed
APEX_REMOVED = "apex_removed"                # pushed, but no longer on the roster
UNMANAGED_ON_APEX = "unmanaged_on_apex"      # on the roster with no intent in Wallet Finder
BLOCKLISTED = "blocklisted"                  # intended/pushed but Apex blocklists it
REMOVED_STILL_FOLLOWED = "removed_still_followed"   # we removed it, Apex still follows it


@dataclass(frozen=True)
class Discrepancy:
    instance_id: str
    wallet: str
    kind: str
    detail: str

    def as_dict(self) -> dict:
        return asdict(self)


def reconcile(instance_id: str, assignments: Sequence[Assignment], roster: Iterable[str],
              blocklist: Iterable[dict]) -> list[Discrepancy]:
    on_roster = {w.lower() for w in roster}
    blocked = {b["wallet"].lower(): b.get("reason") for b in blocklist if b.get("wallet")}
    out: list[Discrepancy] = []
    intents = {a.wallet.lower(): a for a in assignments if a.instance_id == instance_id}
    for w, a in sorted(intents.items()):
        if a.state == "intended" and w not in on_roster:
            out.append(Discrepancy(instance_id, w, NOT_YET_PUSHED, "intent recorded; not yet pushed to Apex"))
        elif a.state == "pushed" and w not in on_roster:
            why = blocked.get(w)
            out.append(Discrepancy(instance_id, w, APEX_REMOVED,
                                   "pushed, but the instance no longer follows it"
                                   + (f" (blocklist reason: {why})" if why else " (autonomous prune or operator action on Apex)")))
        elif a.state == "removed" and w in on_roster:
            out.append(Discrepancy(instance_id, w, REMOVED_STILL_FOLLOWED, "removed in Wallet Finder but still on the roster"))
        if a.state in ("intended", "pushed") and w in blocked:
            out.append(Discrepancy(instance_id, w, BLOCKLISTED, f"on the instance blocklist: {blocked[w]}"))
    for w in sorted(on_roster - set(intents)):
        out.append(Discrepancy(instance_id, w, UNMANAGED_ON_APEX, "followed by the instance with no intent in Wallet Finder"))
    return out


def summarise(discrepancies: Sequence[Discrepancy]) -> dict:
    counts: dict[str, int] = {}
    for d in discrepancies:
        counts[d.kind] = counts.get(d.kind, 0) + 1
    return {"total": len(discrepancies), "by_kind": counts}
