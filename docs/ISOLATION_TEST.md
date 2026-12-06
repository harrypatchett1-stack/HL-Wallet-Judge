# Second-instance isolation test

**Status: NOT YET RUN.** Until it passes, Wallet Finder refuses to assign a wallet to more than one
Apex instance (`AssignmentError: multi-instance assignment is disabled until the isolation test
passes — see docs/ISOLATION_TEST.md`). This is a hard guard in `wallet_judge/instances/assignments.py`,
not a UI hint.

## What is verified and what is not

Verified by reading Apex 2.0 (2026-12-06):
- An instance's identity is `{root: checkout path, port: APEX_PORT, title: APEX_TITLE}`
  (`operating_mode._instance_identity()`), and each checkout has its own `state/` directory.
- The live roster is `state/wallets_filtered.json` **under that checkout** (`wallet_finder/roster_path.py`),
  so two checkouts have two roster files.
- `GET /api/status` reports the roster path the instance is reading (`roster_read_path()`).

**Not verified** — because only one checkout exists on this machine:
- that assigning the same wallet to two instances leaves each roster independent in practice;
- that the blocklist (`wallet_blocklist`) is per-instance rather than shared. It is state-file based,
  which suggests per-checkout, but this has not been observed.

## Preconditions

- A second Apex checkout at a **different root**, started with a different `APEX_PORT` (e.g. 8054),
  `PAPER_TRADE=1`, its own `state/`. Both instances paper. No live instance involved.
- Both instances registered in Wallet Finder as A and B, with `paper_trade: true` confirmed by the
  managed-mode check (`docs/MANAGED_MODE.md`).
- A test wallet address W that is eligible (`GET /api/wallet-eligibility?wallet=W`) and currently on
  neither roster. Record both rosters' byte content and mtime first.

## Procedure

| # | Step | Pass criterion |
|---|---|---|
1 | Wallet Finder: assign W → A, dry-run | response is a dry-run, **no request leaves Wallet Finder for B**; A's roster file unchanged |
2 | Confirm the push to A | `POST A/api/roster-follow {addr: W, action: add}` succeeds; W ∈ A's roster within ~30s |
3 | Re-read B | W ∉ B's roster; **B's roster file byte-identical and mtime unchanged** |
4 | Compare `roster_read_path()` from both `/api/status` | two distinct absolute paths |
5 | (requires temporarily lifting the guard with `WJ_ALLOW_MULTI_INSTANCE=1`) assign W → B, confirm | W ∈ both rosters |
6 | Remove W from A (this blocklists W **on A**) | `GET A/api/blocklist` contains W |
7 | Read B | W still ∈ B's roster and **W ∉ `GET B/api/blocklist`** |
8 | Repeat step 1-2 with only A registered in Wallet Finder, recording transport | zero requests to B's base URL |

## Pass / fail

All eight must pass. On pass, `WJ_ALLOW_MULTI_INSTANCE=1` may be made the default and this document
updated with the date, the two instance identities, and the observed roster paths. On any failure the
guard stays and the failure is recorded here.

Step 7 is the decisive one: if the blocklist turns out to be shared, removing a wallet from one
instance would silently stop it on every instance, and multi-instance assignment must stay disabled.
