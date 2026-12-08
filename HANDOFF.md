# Handoff: state of Wallet Judge (2026-12-06, after run 4)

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

## Hyperliquid API semantics (verified live, don't re-derive)
- `portfolio` account value = the sum over ALL perp dexes. Verified to the cent: 0xc69ae428 portfolio
  481,664.75 = main 481,664.75 + other dexes 0.00. `clearinghouseState` with no `dex` is the MAIN dex
  ONLY (0x73ca19b1: main 8,976 vs all-dex 48,352; 0xfe7ce058: main 9.9M vs all-dex 27.9M).
  Fills include HIP-3 coins (`xyz:SILVER`), so all-dex equity is the right denominator basis.
- Equity series: `perpAllTime` weekly (168h median, gaps up to 588h), `perpMonth` daily but only ~30
  days, `perpWeek`/`perpDay` ~2h but only ~7 days / ~25h. So only the weekly series covers old months.
- Ledger `send` carries `sourceDex`/`destinationDex`: `""` = the main perp dex, `"spot"` = the spot
  account, anything else = a HIP-3 dex name (`"xyz"`). This is what decides whether a `send` is a perp
  flow at all. Also present: `token`, `amount`, `usdcValue`, `fee`, `nativeTokenFee`, `nonce`.
- Every fill of one order carries the SAME millisecond and `tid` is a random id, not a sequence.
- 10k-fill cap does NOT apply: live paging returned 14k–49k fills per wallet. The constant encoding it
  was removed on 2026-12-06; truncation is judged from mid-position starts instead.

## Live findings (runs 1–4)
- Position mismatch SOLVED (run 3). The unsigned-short theory was wrong: `startPosition` is correctly
  signed (37,587 short-dir fills across 5 wallets, all negative; zero unsigned). `Fill.signed_start` is
  a no-op on live data, kept as a guard. Real cause was the same-millisecond ordering above;
  `trades.order_fills` chains same-ms fills by position. Live vs derived positions now match exactly on
  4 of 5 wallets; chain breaks 12,947 -> 0 on the Apex wallet. Round-trip counts roughly halve
  (521 -> 252) because the old order invented phantom "unobserved" trades; closed-trade counts and
  realised P&L were unchanged, so Impact % was never affected by that bug.
- 0xfe7ce058 shows 102/129 positions mismatched: not a bug. Its fill history reaches back only 2 days
  (30,838 fills) and 102 of its live coins have no fills at all in the API's response.
- 8 chain breaks remain on 0x73ca19b1 (xyz:MRVL, VVV, xyz:XYZ100, BTC): genuine holes in Hyperliquid's
  returned history — re-queried those windows and we hold every fill the API gives. End positions match
  live exactly, so cosmetic.
- Truncated history: 3 of 5 wallets (0xfe7ce058, 0xc69ae428, 0x9b864dde). Truncation is re-judged from
  the whole local store each ingest, so a stale flag self-heals.
- DEFECT FIXED, run 4 (commit 4a95ba2): `send` ignored its dex fields, so 113 USDC spot->spot transfers
  were counted as perp flows and 125 non-USDC spot->spot transfers blocked their months. A spot->spot
  transfer cannot move perp equity — which the code already encoded for `spotTransfer`, the same event
  under another type name, so it contradicted itself. Corroborated: the two largest such sends ($6.0M
  USDC, $1.21M HYPE) moved measured equity by −$708k and −$265k, the wrong magnitude for a flow.
  Effect: 0xd46979f0 2026-12 (Apex-followed) −37.67% approximate (denom $66,372, fictitious $20,000
  flow) -> **−34.35% reliable** (denom $72,794), i.e. Impact had been overstated in magnitude by 9.7%;
  0x9b864dde 2026-10 unavailable -> approximate (denom $2,036,690); 0xfe7ce058 2026-12 still
  unavailable, gross flows $33.2M -> $27.2M.
- DEFECT FIXED, run 4 (same commit): `current_equity` returned main-dex-only while `equity_history` is
  all-dex, and both feed V_start. No stored figure was affected — all 24 snapshot rows then in the DB
  were 136h from a month boundary, outside the 6h window — but the daily job would have walked into it.
  Confirmed live after the fix: snapshot 9,024.67 -> 47,981.05 for 0x73ca19b1.
- The equity-correlation method (compare account value either side of a ledger event) CANNOT be
  validated and must not be used to classify: control events (`deposit`/`withdraw`, whose treatment is
  not in question) only have equity points at ±96h windows, where trading P&L swamps any single flow.
  Classify from payload fields and code only.

## Historical monthly equity — ANALYSED, recommend (A) dollars only
Neither reconstruction survives its own numbers. Nothing was implemented.
- Option B, bridge from the nearest weekly point: measured drift against the daily series, NET of
  classified flows (the part a bridge cannot correct) — 24h: median 5.8%, p75 13.5%, p90 31.7%;
  48h: median 9.2%, p75 24.1%, p90 50.3%; 72h: median 17.8%, p75 34.8%, p90 100.0%. A weekly series
  means a typical bridge of ~42h and a worst case of 84h+ (294h where gaps run 588h).
- Measured Impact values are tens of percent (+30.94%, −34.35%), so at a typical bridge the denominator
  error is comparable to the signal. Worse, the error is a BIAS not noise: bridging from a point after
  month start uses a V_start inflated by the month's own gains, systematically deflating good months and
  exaggerating bad ones — which attacks cross-wallet comparability, the whole point of the metric.
  By the thresholds already in force a bridged month could never honestly beat "approximate" (>10%),
  and at p90 it exceeds the 50% "unavailable" limit.
- A third option tested and rejected — roll equity back through realised P&L + flows: the unmodelled
  unrealised-P&L change is median 15.5–33.1% of equity even on the two wallets with complete fills.
- Better source: not derivable from the public Info API. True historical account value needs a paid
  provider or an archive node behind providers/base.py. Meanwhile the daily job makes FUTURE month
  starts exact via the 2h perpWeek points, which is the real fix and is running.

## Ledger types: current state
Classified: deposit, withdraw, accountClassTransfer, internalTransfer, subAccountTransfer,
spotTransfer/spotGenesis/cStakingTransfer (0.0), liquidation (0.0), `send` spot->spot (0.0, run 4),
`send` with a perp-side leg between different addresses (±usdcValue).

Still UNCLASSIFIED — each blocks Impact % for its month. Classify only with Harry's approval:
- self-`send` (398 events, 4 wallets) — direction depends on which legs are perp-side. DOUBLE-COUNTING
  RISK PROVEN: 2 self-sends coincide with an `accountClassTransfer` within 60s and 1% of amount, and
  one pair CONTRADICTS in direction (self-send spot->perp +14,172.82 then accountClassTransfer
  perp->spot −14,171.82, 31s apart, 0xc69ae428 2026-01-27). Resolve that overlap before classifying.
  Blocks 2 months today: 0xd46979f0 2026-01 (1 event), 0xfe7ce058 2026-12 (18 events).
- vaultDeposit (33), vaultWithdraw (31), vaultDistribution (4), vaultCreate (1),
  vaultLeaderCommission (1) — turns entirely on whether vault equity sits INSIDE the `portfolio`
  figure. UNTESTABLE right now: all 5 wallets currently hold $0.00 vault equity. A $10 test deposit
  into a vault from one of Harry's own wallets would settle it (Harry's call; never move funds).
- borrowLend (9, `operation: supply`, USDC) — no evidence which account is debited.
- rewardsClaim (30, `token: ""`) — no evidence where the credit lands.
- activateDexAbstraction (1, $0.26 fee) — account unknown. Immaterial but blocks 0xc69ae428 2025-10.
These four groups block nothing today (those months have no equity point anyway) but are latent and
will start blocking as equity coverage grows.

## Wallet Manager (2026-12-08, built overnight on Harry's approved decisions)
- `wallet_judge/web/manager.py` + `/api/manager`, `/api/equity`; UI default view `#manager`. Sections:
  Recommended (sustained only, ranked by median Impact %), Promising (mixed/insufficient, closest first with the
  exact missing evidence and earliest qualifying month), Excluded (other labels + legacy unscoped records marked
  unusable), Rejected (collapsed, kept), Pooled vaults (separate, blocked pending the vault-flow rule), and the
  bottleneck table (live counts; "improves by" collection / fix / decision / none).
- Equity fit: existing sizing logic, `today` mode, 90-day window anchored to compute time, 30-entry small-sample
  warning, stale-source-equity share shown; needs `asset_universe`, which `compute_reports` now persists during
  the daily ingest. Until the first post-change ingest runs, every row shows "equity fit pending".
- Recommendation count at build time: **0** (all 26 reports are `insufficient`; max 3 measured months). Earliest
  any wallet can reach the bar: end of Feb 2027 (`0xd46979f0`), assuming monthly trading and equity coverage.
- Verified 2026-12-08: the scheduled 09:00 ingest (runs=3, exit 0, 2h07m for 26 wallets) wrote `asset_universe`
  (577 coins, 212 delisted, fetched 09:00:02 UTC). First Manager load afterwards computed 26 equity fits in 32s
  (24 `ok`, 2 `no_recent_trades`), cached in `copy_fit_cache`; cached loads ~1.1s. Equity-fit stale shares are
  high (50-100%) by the existing definition (source equity point >1h old or a ledger event in between) because the
  stored equity series is 2-hourly; shown, not hidden.
- Live-data note: `0x010461c1` was accidentally re-queued from the browser on 2026-12-07 19:27 and reverted with an
  audited event on 2026-12-08 06:35 (Harry's approval); a duplicate $3,000 `my_equity` row (05:56 UTC, web form)
  is kept; same-amount saves are now no-ops.
- DONE 2026-12-08 (Harry approved): strict Tier-2 reservation 15 wallets / 5 vaults, no roll-over, per-group run_log
  kinds; raw ledger `delta` kept in `ledger.raw` (evidence only - vault flows remain unclassified, decision pending).
- DONE 2026-12-08 (Harry approved direction): copyability-first queue order, banded (pass 400 / young 300 /
  small,large 200), staged by `ORDER_V2_SINCE_MS` (only proxies fetched after it are banded; 0 banded rows at
  commit time, 3,791 legacy). No bulk re-prioritisation was run. Pre-registered prediction for the yield report:
  pass median span >= 60 d and clip >= $20; high_turnover < 7 d and < $5; judge after 30 checked wallets.
  Also fixed: an empty Tier-1 batch no longer re-prioritises the whole pool (refresh_tier0 addresses=[] = nobody).
- DONE 2026-12-08 15:0x UTC (Harry approved): one-time audited re-prioritisation `reprio-fbe9fda52d` of 3,791 queued
  individual wallets (incl. 41 vault-leader personal wallets): only candidates.priority / priority_reasons written;
  old pair kept in `priority_audit`; `priority_optin` keeps the band durable across the daily Tier-0 refresh.
  244 moved up (112 pass / 77 young / 36 small / 19 large), 3,547 unchanged numerically. Revert:
  `discover-reprioritise --revert reprio-fbe9fda52d`. Queue head is now 15 x pass (was 10 high_turnover + 4 pass + 1 large).
- DONE 2026-12-08 (Harry: time-critical provisional track): `web/provisional.py` - a PROVISIONAL, dollar-based,
  clearly labelled shortlist of individual wallets with a full check: explicit buckets (insufficient data <3
  completed months or <60 d history | poor so far: net <= 0 or positive-month share < 40% | candidate), ordered by
  named components (positive-month share, largest drop as share of gains, copyable share). The 6-measured-month bar
  and Recommended list are untouched. Live at build time: 4 candidates (all hand-added), 0 poor, 3 insufficient
  (the HF discovery wallets, 1-4 day histories). Also: "This month's start equity unusable" monitoring tile.
- Historical equity recovery (2026-12-08): no legitimate extra month-start readings exist. Apex's
  state/source_equity_history files are `portfolio` series merged across perp AND combined (spot+perp) periods;
  the 29 timestamps shared with our store disagree on value for 0x73ca19b1, scope cannot be separated per point,
  and they add no month-start points - NOT imported. Exchange endpoints offer no other historical account value.
- DONE 2026-12-08 (Harry approved): daily job decoupled - `wallet_judge/daily.py` + `ingest-daily` (light equity
  pass for all tracked wallets daily; full refresh per wallet every 7 days, ceil(n/7) per day oldest-first; locks
  under ~/Library/Logs/hl-wallet-judge/*.lock; measured weight/runtime/RSS in run_log). `scripts/daily_ingest.sh`
  now calls `ingest-daily`; the launchd schedule itself is unchanged. Vault Tier-2 cap default -> 1.
  discover-run defers while the ingest lock is held and never overlaps itself. First real measurement of the light
  pass will be tomorrow's 09:00 run (estimate: ~42 weight and 1-2 s per wallet; 29 wallets ~1.2k weight, ~1 min).
- DONE 2026-12-08: durable page-by-page fill collection with coverage intervals (`wallet_judge/fillcov.py`,
  `provider.fills_page`, tables `fill_coverage` / `fill_coverage_events`, Coverage fields covered/gaps/
  coverage_complete/last_pass; old coverage rows load with defaults). NOTE for the first week: every tracked
  wallet has no intervals yet, so its next weekly full refresh back-fills from the exchange's oldest available fill
  (page-persisted, resumable) - e.g. the 120k-fill vault is ~60 pages. New Tier-2 wallets start from 0 as before.
  The truncated / possibly_truncated / complete signals are unchanged; `coverage_complete` is additional.
- FIRST SCHEDULED DISCOVERY RUN (2026-12-08 21:20:52 -> 23:08:09 UTC, run-7ba715c65c, exit 0): 13 checks
  (12 wallets + 1 vault; day ledger exactly 15/1 with the earlier 3), 0 failures, 0 deferrals, 77,686 weight
  (~5,976 per check vs the 11.6k estimate), ~8.3 min per check, no stuck `evaluating`, no locks left, coverage
  complete for all 13 (page-persisted, from 0). YIELD vs the pre-registered prediction for `pass`: median
  history span 40.5 d (< the 60 d predicted); 5 of 12 pass wallets are window-capped high-frequency (< 7 d of
  history) despite turnover proxies of 13-48x/month - the turnover cutoff under-detects HF for high-equity /
  young wallets. 5 of 12 have >= 3 completed dollar months. Decision pending (not changed): tighten the proxy or
  add the one-request page-1 span probe; discovery is otherwise operating as designed.
- DONE 2026-12-09: window probe (one page from t=0 per screened wallet, before a slot is spent; `fill_probes`;
  `short_window` demotion to band 0; run_log kind `probe`). Decision pending for the 7-day backlog target: with the
  measured 5,976 weight / 8.3 min per check, the 230 screened wallets need ~33 checks/day (cap is 15); all 3,779
  queued individuals in 7 days would need ~540/day = 3.2M weight/day, above the exchange budget - not feasible.
- 2026-12-08 23:42 UTC (Harry approved): discovery job plist now carries WJ_TIER2_DAILY_CAP_WALLETS=35 (vault cap
  unchanged at 1; rate budget 960 weight/min unchanged; code default still 15). Job reloaded -> next run ~00:42 UTC.
  Target: the 230 screened queued individual wallets within ~7 days (~33/day). NOT the full 3,779 backlog.
  The dev server launch config (.claude/launch.json, gitignored) passes the same env so the Manager shows 35.
- The self-send rule (ee7437a) is already in this branch's history and live in the working tree; the only hold is on
  PUSHING. The 4 remaining "unclassifiable ledger event" months are vault events, not sends.

## Open items, in order
1. Self-send classification rule — needs Harry's decision, with the accountClassTransfer overlap
   resolved first. Worked example to be proposed before implementing.
2. Vault family — needs Harry's decision, or the $10 vault test deposit to make it testable.
3. borrowLend / rewardsClaim / activateDexAbstraction — need Harry's decision; no data supports a rule.
4. Sign off (A) dollars-only for past months, closing the equity-coverage question.
5. 24 stale `snapshot` equity rows are main-dex-only (written before the run-4 fix). Harmless today
   (136h from any month boundary) but mixed-basis. Delete them? Not done: no-rewrite rule.
6. DONE 2026-12-06: README sampling-frequency line corrected; dead `FILLS_RETRIEVABLE_CAP` removed.

## Infrastructure (run 4)
- Daily ingest: launchd agent `com.hlwalletjudge.ingest`, 09:00 local, runs `scripts/daily_ingest.sh`,
  which reads the wallet list FROM THE STORE (so `ingest <new wallet>` once is enough to include it).
  Log: ~/Library/Logs/hl-wallet-judge/ingest.log, trimmed at 2000 lines. Repo copy of the plist:
  `scripts/com.hlwalletjudge.ingest.plist`. Verified end to end: runs=1, last exit code 0, 5m16s.
  Load/unload: `launchctl bootstrap|bootout gui/$(id -u) <plist>`; run now:
  `launchctl kickstart -p gui/$(id -u)/com.hlwalletjudge.ingest`.
  NOTE: the job runs from the working tree, so uncommitted changes go live at the next 09:00.
- `ingest` now prints timestamped, flushed milestones to stderr (stdout block-buffers into a file, so
  nothing used to be visible until a run ended). Only wallet addresses and record counts are logged.
- `origin` is SSH: git@github.com:harrypatchett1-stack/HL-Wallet-Judge.git, key
  ~/.ssh/id_ed25519_github (no passphrase), so pushes need no token. CAVEAT: the `Host github.com`
  block in ~/.ssh/config is machine-wide with `IdentitiesOnly yes`, so any SSH connection to github.com
  from this Mac uses that key. ~/.ssh held only known_hosts before, so nothing was displaced; narrow it
  to a repo-specific host alias if Apex ever needs its own GitHub key.

## Test wallets (from Apex's state, read-only)
0xd46979f07f5d1e86ae2dcc5e6e0f3af5fe270471 (Apex follows), 0x73ca19b101b9226671e6487cc9ffcc50bf010b8e
(removed), 0xfe7ce058edc7cfcde9ef8262ba51f8d4796ab7ae, 0xc69ae428f6049e78d445f053d2c1df879c59b34c,
0x9b864dde6ed1c21608b1665a0ac0faa4f7e36e6e (finder proposals).

## Working style
Harry wants blunt, direct answers, no hedging. Propose any new scoring rule or threshold with a worked
example before implementing it. Ask only questions that block the work.
