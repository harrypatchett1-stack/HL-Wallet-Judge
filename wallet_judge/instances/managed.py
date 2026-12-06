"""Managed mode: the read-only precondition check Wallet Finder runs before writing to an instance.
See docs/MANAGED_MODE.md. No check changes any Apex configuration."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Optional

from ..config import Settings
from ..models import ApexInstance
from .apex_client import ApexClient, ApexError

OK, FAIL, UNAVAILABLE = "ok", "fail", "unavailable"


@dataclass(frozen=True)
class Check:
    name: str
    result: str      # ok | fail | unavailable
    detail: str


@dataclass
class ManagedModeReport:
    instance_id: str
    checks: list[Check] = field(default_factory=list)
    paper_trade: Optional[bool] = None
    identity: Optional[dict] = None

    @property
    def write_allowed(self) -> bool:
        """Reachable, nothing FAILED, and the paper/live guard satisfied. An `unavailable` identity or
        auto-roster read does not block (it is reported), an unknown paper state DOES (fail-closed)."""
        by = {c.name: c.result for c in self.checks}
        return by.get("reachable") == OK and by.get("paper_or_live_allowed") == OK \
            and all(r != FAIL for r in by.values())

    def reasons(self) -> list[str]:
        return [f"{c.name}: {c.detail}" for c in self.checks if c.result != OK]

    def as_dict(self) -> dict:
        return {"instance_id": self.instance_id, "write_allowed": self.write_allowed,
                "paper_trade": self.paper_trade, "identity": self.identity,
                "checks": [asdict(c) for c in self.checks]}


def _identity_from_status(st: dict) -> Optional[dict]:
    inst = st.get("instance")
    if isinstance(inst, dict) and inst:
        return {k: inst.get(k) for k in ("root", "port", "title")}
    keys = {k: st.get(k) for k in ("root", "port", "title") if k in st}
    return keys or None


def check_managed_mode(client: ApexClient, inst: ApexInstance, settings: Settings) -> ManagedModeReport:
    rep = ManagedModeReport(inst.id)

    try:
        client.health()
        rep.checks.append(Check("reachable", OK, "health ok"))
    except ApexError as e:
        rep.checks.append(Check("reachable", FAIL, str(e)))
        rep.checks.append(Check("paper_or_live_allowed", FAIL, "instance unreachable: paper state unknown"))
        return rep

    try:
        st = client.status()
    except ApexError as e:
        st = {}
        rep.checks.append(Check("status", UNAVAILABLE, str(e)))

    # 2. identity — only a mismatch blocks; absence is reported, not assumed
    rep.identity = _identity_from_status(st)
    if rep.identity is None:
        rep.checks.append(Check("identity", UNAVAILABLE, "/api/status does not expose the instance identity"))
    elif inst.expected_identity:
        mism = {k: (inst.expected_identity.get(k), rep.identity.get(k)) for k in ("root", "port")
                if inst.expected_identity.get(k) is not None and str(inst.expected_identity.get(k)) != str(rep.identity.get(k))}
        if mism:
            rep.checks.append(Check("identity", FAIL, f"instance identity differs from the registered one: {mism}"))
        else:
            rep.checks.append(Check("identity", OK, f"matches {rep.identity}"))
    else:
        rep.checks.append(Check("identity", OK, f"reported {rep.identity} (none registered to compare)"))

    # 3. auto_roster — the only Apex mechanism that could ADD a wallet against Wallet Finder's intent
    try:
        ar = client.auto_roster()
        auth = ar.get("authorised")
        if auth is None and isinstance(ar.get("authorisation"), dict):
            auth = ar["authorisation"].get("authorised")
        if auth is True:
            rep.checks.append(Check("auto_roster_off", FAIL, "auto_roster is AUTHORISED on this instance: it could add wallets itself"))
        elif auth is False:
            rep.checks.append(Check("auto_roster_off", OK, "auto_roster not authorised"))
        else:
            rep.checks.append(Check("auto_roster_off", UNAVAILABLE, "could not read auto_roster authorisation"))
    except ApexError as e:
        rep.checks.append(Check("auto_roster_off", UNAVAILABLE, str(e)))

    # 4. pruning — informational: so a later removal by Apex is explainable
    try:
        pr = client.roster_prune_preview()
        rep.checks.append(Check("pruning_state", OK, f"enabled={pr.get('enabled')} would_prune={pr.get('would_prune', pr.get('prune', []))}"))
    except ApexError as e:
        rep.checks.append(Check("pruning_state", UNAVAILABLE, str(e)))

    # 5. the live-money guard
    pt = st.get("paper_trade")
    rep.paper_trade = pt if isinstance(pt, bool) else None
    if rep.paper_trade is True:
        rep.checks.append(Check("paper_or_live_allowed", OK, "paper_trade=true"))
    elif rep.paper_trade is False and settings.allow_live_writes:
        rep.checks.append(Check("paper_or_live_allowed", OK, "paper_trade=false; live writes allowed by WJ_ALLOW_LIVE_WRITES"))
    elif rep.paper_trade is False:
        rep.checks.append(Check("paper_or_live_allowed", FAIL, "paper_trade=false and WJ_ALLOW_LIVE_WRITES is not set"))
    else:
        rep.checks.append(Check("paper_or_live_allowed", FAIL, "paper_trade not reported: refusing (fail-closed)"))
    return rep
