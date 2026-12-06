# Managed mode: who owns an Apex instance's roster

Verified against the Apex 2.0 checkout on 2026-12-06 by reading the code. Every claim below cites
the file it came from. Nothing in Apex was modified to produce this document.

## The finding that shapes the design

**Apex cannot add a wallet to its roster autonomously.** `wallet_finder/roster_ops.py` invariant 1:

> ADDS ARE OPERATOR-GATED. … `apply_roster_change` REFUSES to add unless `actor == "operator"` and
> raises `RosterWriteError` if anything else tries. There is NO code path — none — that adds a
> wallet automatically.

So Wallet Finder already owns *additions* by construction. An earlier assessment in this project
claimed Apex "may revert your selections" by adding wallets behind Wallet Finder's back. **That was
wrong** and is corrected here.

The only autonomous roster writes are protective **removals**:

| Mechanism | Actor | Default | Knob | Cadence |
|---|---|---|---|---|
`auto_prune_dead` (`roster_ops.py`) | `auto_prune_dead` | `dry_run=True` | — | on demand |
`roster_pruner.run_roster_pruner` | `auto_prune_ineligible` | **ENABLED** | `ROSTER_PRUNE_ENABLED` (1) | `ROSTER_PRUNE_INTERVAL_S` (21600s = 6h) |
`auto_roster` (the only one that *could* add) | `operator` | **DISABLED** | needs `AUTO_ROSTER_ENABLED=1` **and** a signed, instance-bound authorisation file | weekly |
`portfolio.run_portfolio_judge` | — | enabled | `PORTFOLIO_JUDGE_ENABLED` (1) | weekly, **proposals only** |

Every roster write, autonomous or not, is hedged (`roster_ops.py` invariant 3): timestamped backup
*before* mutation, validation before writing, abort leaves the live file byte-for-byte untouched,
atomic `os.replace`, and the roster never shrinks below `MIN_ROSTER_SIZE` (`WF_MIN_ROSTER_SIZE`, 1).
Auto-pruning additionally never prunes on a failed clearinghouse read ("unknown ≠ dead"), never a
wallet with live capital at or above the dead floor, and never one still sourcing an open copied
position (surfaced as `deferred_sourcing`).

## Why managed mode does NOT disable pruning

Pruning only removes wallets that cannot generate signals (confirmed dead, or ineligible for
`ROSTER_PRUNE_INELIGIBLE_DAYS`, default 7). It can never add. Removing a dead wallet frees a scarce
WS subscription slot (~10/IP). Disabling it would reduce safety and gain nothing, because Wallet
Finder's selections can only be *removed* by it, never silently replaced.

**Wallet Finder therefore surfaces autonomous prunes as reconciliation drift rather than suppressing
them.** A pruned wallet shows as `apex_removed` against the recorded intent, with Apex's own reason.

The one mechanism that genuinely conflicts with Wallet Finder owning the roster is `auto_roster`,
because it can add. It is off by default and additionally requires a signed authorisation bound to
the instance's `{root, port}` (`operating_mode.auto_roster_authorisation()`, fail-safe false).

## Managed mode = a read-only precondition check, not a configuration change

Wallet Finder refuses to write to an instance unless all of these pass. Every check uses an existing
read-only endpoint; **no Apex configuration is changed.**

| # | Check | Source | Why |
|---|---|---|---|
1 | instance reachable, `/health` ok | `GET /health` | don't write blind |
2 | identity matches the registered record | `GET /api/status` → instance identity | guards against a URL pointing at a different instance |
3 | `auto_roster` not authorised | `GET /api/auto-roster` | the only mechanism that could add against intent |
4 | pruning state recorded | `GET /api/roster-prune?dry_run=true` (evaluates without acting) | so drift is explainable, not mysterious |
5 | `paper_trade == true` | `GET /api/status` → `paper_trade` | required while `WJ_ALLOW_LIVE_WRITES` is unset |

Check 5 is the live-money guard: Wallet Finder will not write to an instance reporting
`paper_trade: false` unless `WJ_ALLOW_LIVE_WRITES=1` is set in Wallet Finder's own environment.
That default is what keeps initial testing off live trading instances.

Note: Apex's own write auth (`_apply_request_authorized`) is **bypassed entirely when
`PAPER_TRADE` is true**, so a paper instance accepts writes with no token. Going live re-engages the
token requirement — a token must be configured per instance before `WJ_ALLOW_LIVE_WRITES` is useful.

## Unverified

- Whether `instance_protection.refuse()` gates the `/api/roster-follow` path. It is called explicitly
  in `set_trading_fraction` but was **not** found in the roster-follow handler, and whether
  `roster_ops` applies it internally was not traced. A refusal would surface as an error, so this is
  a reporting question, not a safety hole.
- Whether the blocklist is per-instance or global. See `docs/ISOLATION_TEST.md`.
