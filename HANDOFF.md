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

## Live findings (runs 1–2)
- Hyperliquid `portfolio` perpAllTime is WEEKLY (168h gaps). perpMonth ≈ daily, perpWeek/perpDay ≈ 2h.
  So Impact % is calculable for only 1–2 historical months per wallet.
- Fill history is capped (not at 10k: got 14k–49k), so 4 of 5 wallets start months after their accounts.
- Rebuilt positions disagree with live positions on every wallet (e.g. 44/44). Suspected cause:
  startPosition unsigned for shorts. Fix pushed: `Fill.signed_start`. NOT YET CONFIRMED.

## Open items, in order
1. Run the diagnostic and confirm the position fix:
   `python3 -m wallet_judge.cli ingest <the 5 wallets>` then `python3 -m wallet_judge.cli diagnose`.
   Look at "startPosition sign check", "chain breaks", and "live vs derived mismatched".
   If still mismatched, inspect raw fills for one coin and fix positions_at/build_round_trips.
2. Harry's pending decision on equity coverage: (a) daily scheduled ingest from now (recommended: perpWeek
   2h points make month starts exact going forward; set up a launchd job running `ingest` daily),
   (b) also bridge past months from the nearest weekly point, labelled approximate, or (c) dollars only.
3. Unclassified ledger types seen live: self-`send`, vaultDeposit/Withdraw/Distribution/Create/
   LeaderCommission, borrowLend, rewardsClaim, activateDexAbstraction. Each blocks Impact % for its month.
   Classify only with Harry's approval.

## Test wallets (from Apex's state, read-only)
0xd46979f07f5d1e86ae2dcc5e6e0f3af5fe270471 (Apex follows), 0x73ca19b101b9226671e6487cc9ffcc50bf010b8e
(removed), 0xfe7ce058edc7cfcde9ef8262ba51f8d4796ab7ae, 0xc69ae428f6049e78d445f053d2c1df879c59b34c,
0x9b864dde6ed1c21608b1665a0ac0faa4f7e36e6e (finder proposals).

## Working style
Harry wants blunt, direct answers, no hedging. Propose any new scoring rule or threshold with a worked
example before implementing it. Ask only questions that block the work.
