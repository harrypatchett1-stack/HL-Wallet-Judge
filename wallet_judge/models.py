"""Provider-neutral records. Scoring code only ever sees these types."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional


@dataclass(frozen=True)
class Fill:
    wallet: str
    time_ms: int
    coin: str
    side: str            # "B" buy / "A" sell
    px: float
    sz: float
    dir: str             # e.g. "Open Long", "Close Short", "Long > Short", "Liquidated..."
    start_position: float
    closed_pnl: float
    fee: float           # exchange fee in USDC (negative = rebate)
    builder_fee: float
    oid: int
    tid: int
    liquidation: bool = False

    @property
    def is_perp(self) -> bool:
        # Spot fills use "@<index>" or "BASE/QUOTE" coin names.
        # "#<n>" = outcome/prediction markets, not perps.
        return not (self.coin.startswith("@") or self.coin.startswith("#") or "/" in self.coin)

    @property
    def signed_start(self) -> float:
        """startPosition with its sign checked against `dir`. If Hyperliquid reports an unsigned size
        for short positions, this restores the sign (a short can't have a positive starting size)."""
        s, d = self.start_position, self.dir
        if s == 0:
            return s
        if d in ("Open Short", "Close Short", "Short > Long") and s > 0:
            return -s
        if d in ("Open Long", "Close Long", "Long > Short") and s < 0:
            return -s
        return s

    @property
    def notional(self) -> float:
        return self.px * self.sz

    @property
    def signed_delta(self) -> float:
        return self.sz if self.side == "B" else -self.sz


@dataclass(frozen=True)
class FundingEvent:
    wallet: str
    time_ms: int
    coin: str
    usdc: float          # positive = received


@dataclass(frozen=True)
class LedgerEvent:
    """Non-trading balance change: deposit, withdraw, transfer, etc."""
    wallet: str
    time_ms: int
    kind: str
    usdc: Optional[float]
    perp_flow: Optional[float] = None   # signed USDC into (+) / out of (-) the perp account; None = unclassifiable
    raw: Optional[str] = None           # the event's `delta` payload as JSON, kept verbatim (evidence only, 2026-12-08)


# `portfolio` series are all-dex by construction: that endpoint reports the sum over every perp dex
# (verified live to the cent). A "snapshot" is only all-dex if whoever wrote it says so.
PORTFOLIO_SERIES = ("perpAllTime", "perpMonth", "perpWeek", "perpDay")
ALL_DEX = "all_dex"


@dataclass(frozen=True)
class EquityPoint:
    wallet: str
    time_ms: int
    account_value: float
    series: str          # which provider series it came from
    basis: Optional[str] = None   # "all_dex" = every perp dex; None = provenance unknown, do not assume


def is_all_dex(p: "EquityPoint") -> bool:
    """Is this point the same quantity as the Impact % denominator (all perp dexes)?

    Points written before the basis column existed carry None. For `portfolio` series that is still
    provably all-dex. For a snapshot it is not: snapshots written before the 2026-12-06 fix were
    main-dex-only (understating HIP-3 wallets ~5x), and nothing in the stored row distinguishes them
    from the all-dex ones written after it. Unknown-provenance snapshots are therefore refused rather
    than assumed - excluding a good row is harmless, including a bad one corrupts the denominator.
    """
    return p.basis == ALL_DEX or (p.basis is None and p.series in PORTFOLIO_SERIES)


@dataclass(frozen=True)
class AssetMeta:
    coin: str
    sz_decimals: int
    max_leverage: int
    delisted: bool


@dataclass
class Coverage:
    """What a provider could and could not return. Never assume completeness."""
    wallet: str
    kind: str                     # "fills", "funding", "ledger", "equity"
    earliest_ms: Optional[int]
    latest_ms: Optional[int]
    count: int
    truncated: bool                 # True = definitely missing older data
    notes: list[str] = field(default_factory=list)
    completeness: str = "unknown"   # complete | possibly_truncated | truncated | unknown
    # Coverage arithmetic (2026-12-08, fills only): the time ranges actually queried and answered, the holes between
    # them, and whether one range runs from the exchange's oldest available fill to the present. None = not tracked
    # yet (rows written before this field existed).
    covered: list = field(default_factory=list)
    gaps: list = field(default_factory=list)
    coverage_complete: Optional[bool] = None
    last_pass: Optional[dict] = None


@dataclass(frozen=True)
class Candle:
    coin: str
    interval: str
    open_ms: int
    close_ms: int
    o: float
    h: float
    l: float
    c: float
    v: float


# ---- Apex instances and wallet assignments (M1) ----------------------------------------------

@dataclass(frozen=True)
class ApexInstance:
    """One Apex Trader, treated as an independent trader with its own roster, capital and settings.
    The token is never stored: `token_env` names the environment variable that holds it."""
    id: str
    label: str
    base_url: str
    token_env: Optional[str] = None
    enabled: bool = True
    added_ms: int = 0
    expected_identity: Optional[dict] = None   # {root, port, title} the instance should report


@dataclass(frozen=True)
class Assignment:
    """Wallet Finder's INTENT that `instance_id` follows `wallet`. An intent is a record, never a
    transfer and never a guarantee: Apex may refuse the add, or later prune the wallet itself."""
    wallet: str
    instance_id: str
    state: str          # intended | pushed | removed
    intent_ms: int
    actor: str
    reason: str = ""


@dataclass(frozen=True)
class AssignmentEvent:
    time_ms: int
    wallet: str
    instance_id: str
    action: str         # intend | push | remove | reconcile
    dry_run: bool
    confirmed: bool
    outcome: str        # recorded | dry_run | ok | refused | error | blocked
    detail: str = ""


# ---- Discovery (M2): candidates found from activity, their provenance, and evidence ------------

@dataclass(frozen=True)
class Candidate:
    address: str
    first_seen_ms: int
    last_seen_ms: int
    status: str = "new"           # new | tier1_pending | tier1_done | queued | evaluating | evaluated | failed | screened_out
    evidence_level: str = "none"  # none | thin | adequate
    profile: str = ""             # "" | market-maker-like
    priority: float = 0.0
    priority_reasons: str = ""    # human-readable, shown as "why this one next"
    next_due_ms: int = 0
    attempts: int = 0
    last_error: str = ""
    screen_rule: str = ""         # the rule that screened it out, if any (reversible)
    decision: str = "undecided"   # undecided | shortlisted | watching | rejected  - operator only
    decision_note: str = ""
    decision_ms: int = 0
    # Roles are a SET, never an exclusive type: a wallet may lead a vault, a vault address may lead
    # another vault. "personal_wallet" is set only when the address's OWN perp activity is observed.
    roles: str = ""               # comma-separated subset of {personal_wallet, vault, vault_leader}

    @property
    def role_set(self) -> frozenset:
        return frozenset(r for r in self.roles.split(",") if r)


ROLE_WALLET, ROLE_VAULT, ROLE_LEADER = "personal_wallet", "vault", "vault_leader"


@dataclass(frozen=True)
class VaultLink:
    """One observed vault <-> leader relationship, with provenance. Never derived: every row is a fact read
    from the public vault list or vaultDetails at `observed_ms`."""
    vault_address: str
    leader_address: str
    relationship: str             # normal | child | parent
    parent_address: str = ""
    child_addresses: str = "[]"   # json list
    name: str = ""
    created_ms: int = 0
    tvl: float = 0.0
    is_closed: bool = False
    followers: int = -1           # -1 = not known from this source
    leader_fraction: float = -1.0
    leader_commission: float = -1.0
    source: str = "vault_list"    # vault_list | vault_details
    observed_ms: int = 0


@dataclass(frozen=True)
class Sighting:
    """One (address, source, coin, minute) observation bucket. Not a trade count - a wallet seen 113
    times in a minute is one row with count=113."""
    address: str
    source: str                   # ws_trades | vault | manual
    coin: str
    minute_ms: int
    count: int
    detail: str = "{}"            # json: sides, user-slot roles, seed counterparties, vault info, note


@dataclass(frozen=True)
class CandidateEvent:
    time_ms: int
    address: str
    kind: str                     # status | decision | screen | note
    from_value: str
    to_value: str
    actor: str                    # pipeline | operator
    detail: str = ""
