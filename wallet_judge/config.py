"""Settings from the environment. Nothing here reads the current user's name or home directory, so
the same code runs on this Mac and on a server with only the variables changed."""
from __future__ import annotations

import os
from dataclasses import dataclass


def _flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "on")


@dataclass(frozen=True)
class Settings:
    db_path: str
    host: str
    port: int
    # Live-money guard: Wallet Finder refuses to write to an Apex instance that reports
    # paper_trade=false unless this is set. Default off, so initial testing can't touch live trading.
    allow_live_writes: bool
    # Isolation guard: one instance per wallet until docs/ISOLATION_TEST.md has passed.
    allow_multi_instance: bool
    apex_timeout_s: float
    # Discovery caps (per UTC day, across runs). Configurable; a cap being hit is always logged.
    tier1_daily_cap: int = 5000
    tier2_daily_cap: int = 20
    # Tier-2 slots are RESERVED per group (Harry, 2026-12-08): 15 for individual wallets (anything without the
    # vault role), 5 for vault entities. Strict - unused slots never move between groups, so the guarantee that
    # individual wallets get checked holds even while vault entities outrank them in the queue.
    tier2_daily_cap_wallets: int = 15
    # Vault slots reduced to 1/day (Harry, 2026-12-08) while vault flows are unclassified and vaults are blocked
    # from recommendation; raise WJ_TIER2_DAILY_CAP_VAULTS once vault accounting is resolved.
    tier2_daily_cap_vaults: int = 1
    # Daily job (decoupled 2026-12-08): light equity pass for every tracked wallet every day; a FULL refresh
    # (fills, funding, ledger, marks, candles, report) per wallet every `full_refresh_days`, spread across the week.
    full_refresh_days: int = 7


def settings() -> Settings:
    return Settings(
        db_path=os.environ.get("WJ_DB", "wallet_judge.sqlite"),
        host=os.environ.get("WJ_HOST", "127.0.0.1"),
        port=int(os.environ.get("WJ_PORT", "8060")),
        allow_live_writes=_flag("WJ_ALLOW_LIVE_WRITES"),
        allow_multi_instance=_flag("WJ_ALLOW_MULTI_INSTANCE"),
        apex_timeout_s=float(os.environ.get("WJ_APEX_TIMEOUT_S", "10")),
        tier1_daily_cap=int(os.environ.get("WJ_TIER1_DAILY_CAP", "5000")),
        tier2_daily_cap=int(os.environ.get("WJ_TIER2_DAILY_CAP", "20")),
        tier2_daily_cap_wallets=int(os.environ.get("WJ_TIER2_DAILY_CAP_WALLETS", "15")),
        tier2_daily_cap_vaults=int(os.environ.get("WJ_TIER2_DAILY_CAP_VAULTS", "1")),
        full_refresh_days=int(os.environ.get("WJ_FULL_REFRESH_DAYS", "7")),
    )
