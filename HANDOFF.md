# Handoff: state of Wallet Judge (2026-12-06)

Read README.md first for the approved definitions. This file is the working state.

## Fixed decisions (Harry approved; do not change without asking him)
- Impact % = realised monthly net P&L (closedPnl − fees + funding) ÷ Modified Dietz perp equity × 100.
  V_start must be an observed account value within 6h of month start. Never estimate equity.
- Trade = round trip. Win rate/trade count are context only. No combined ranking score.
- Repeatability = screening filter, ≥6 calculable months. Velocity: 4h, percentile bands 70/40.
- Early edge v3: 5m candles, delayed-copy proxy, Positive needs ≥30 entries, hit ≥55%, median gross > 0
  AND median after 9 bps fees > 0.
- Unrealised-loss warning: ≥5% of month equity or ≥ month's realised profit. Warning only.
- Copy sizing: same % of source equity on notional; Harry's paper equity = $3,000 (manual snapshots);
  < $10 = not copyable, never rounded up.
- Do not touch ~/Documents/apex 2.0 (Apex bot). Read-only at most.

## Live findings (runs 1–3)
- Hyperliquid `portfolio` perpAllTime is WEEKLY (168h gaps). perpMonth ≈ daily, perpWeek/perpDay ≈ 2h.
  So Impact % is calculable for only 1–2 historical months per wallet.
- Fill history is capped (not at 10k: got 14k–49k), so 4 of 5 wallets start months after their accounts.
- Position mismatch SOLVED (run 3, 2026-12-06). The unsigned-short theory was wrong: `startPosition`
  is correctly signed (26,313 short-dir fills, all negative; zero unsigned). `Fill.signed_start` is a
  no-op on live data, kept as a guard. Real cause: every fill of one order carries the SAME millisecond
  and `tid` is a random id, not a sequence, so sorting by (time, tid) scrambled them and broke the
  startPosition->end chain. `trades.order_fills` now orders same-ms fills by chaining position.
  Result: live vs derived positions match exactly on 4 of 5 wallets (0 mismatched); chain breaks
  12,947 -> 0 on the Apex wallet. Round-trip counts roughly halve (521 -> 252) because the old order
  invented phantom "unobserved" trades; closed-trade counts and realised P&L are unchanged, so
  Impact % was never affected — trade counts, open positions, month-end unrealised P&L and the
  truncation flag were.
- 0xfe7ce058 still shows 102/129 mismatched: not a bug. Its fill history only reaches back 2 days
  (30,838 fills, 2026-12-04 ->) and 102 of its live coins have no fills at all in the API's response.
- 8 chain breaks remain on 0x73ca19b1 (xyz:MRVL, VVV, xyz:XYZ100, BTC): genuine holes in Hyperliquid's
  returned history — re-queried those windows and we hold every fill the API gives. End positions still
  match live exactly, so this is cosmetic.
- Truncation is now re-judged from the whole local store each ingest, so a stale flag self-heals.

## Open items, in order
1. DONE (2026-12-06) — see the fill-ordering finding above. Committed and pushed as f22abdb
   (trades.py order_fills/coins_starting_mid_position, store.py, ingest.py, diagnose.py,
   providers/hyperliquid.py, tests/test_core.py; 47 tests pass). `origin` now uses SSH
   (~/.ssh/id_ed25519_github), so pushes need no token.
2. README still says months before the earliest retrievable fill are `no_data` because of a "10k-fill
   cap". That rule was dropped in commit 7e7bb4e; the line needs rewording to the
   complete/possibly_truncated/truncated wording. Not changed without Harry's say-so.
3. Equity coverage: Harry chose (a), daily scheduled ingest. DONE 2026-12-06 —
   `scripts/daily_ingest.sh` (ingests every wallet in the store, logs to
   ~/Library/Logs/hl-wallet-judge/ingest.log, trims at 2000 lines) run by launchd agent
   `com.hlwalletjudge.ingest` daily at 09:00 local. The repo copy of the plist is
   `scripts/com.hlwalletjudge.ingest.plist`; the live one is ~/Library/LaunchAgents/.
   Load/unload: `launchctl bootstrap|bootout gui/$(id -u) <plist>`; run now:
   `launchctl kickstart -p gui/$(id -u)/com.hlwalletjudge.ingest`. Impact % coverage therefore grows
   from 2026-12-06 onward; it does NOT fix past months.
   STILL OPEN: whether to also bridge past months from the nearest weekly point, labelled
   approximate (old option b), or leave those months as dollars only (old option c).
4. Unclassified ledger types seen live: self-`send`, vaultDeposit/Withdraw/Distribution/Create/
   LeaderCommission, borrowLend, rewardsClaim, activateDexAbstraction. Each blocks Impact % for its month.
   Classify only with Harry's approval.

## Test wallets (from Apex's state, read-only)
0xd46979f07f5d1e86ae2dcc5e6e0f3af5fe270471 (Apex follows), 0x73ca19b101b9226671e6487cc9ffcc50bf010b8e
(removed), 0xfe7ce058edc7cfcde9ef8262ba51f8d4796ab7ae, 0xc69ae428f6049e78d445f053d2c1df879c59b34c,
0x9b864dde6ed1c21608b1665a0ac0faa4f7e36e6e (finder proposals).

## Working style
Harry wants blunt, direct answers, no hedging. Propose any new scoring rule or threshold with a worked
example before implementing it. Ask only questions that block the work.
