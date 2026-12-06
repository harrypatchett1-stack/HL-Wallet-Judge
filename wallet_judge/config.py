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
    )
