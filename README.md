# HL Wallet Judge

Ranks Hyperliquid wallets on separate dimensions, never blended into one score:

1. **Monthly Impact (%)**: monthly realised net P&L ÷ perp equity (Modified Dietz), with month-end unrealised P&L and exposure shown as a warning beside it
2. **Consistency** of Impact across calculable months (repeatability: a screening filter on historical results, not a prediction)
3. **Copyability** at the same % of equity as the source wallet, with your dated equity and a $10 minimum
4. **Market velocity**: how fast the traded assets move (4h candles, percentile vs all perps)
5. **Early-entry edge**: does a delayed copy entry still catch a move? (5m candles, ~17 days)

Data comes only from the Hyperliquid public Info API in v1. Providers sit behind
`wallet_judge/providers/base.py`, so a paid provider can be added without touching scoring.

## Requirements

Python 3.10+, standard library only. No install step.

## Usage

```sh
# 1. Pull wallet data into the local SQLite cache (re-run to fetch only new data)
python3 -m wallet_judge.cli ingest 0xWALLET1 0xWALLET2

# 2. Record your paper equity (dated snapshots; add a new one whenever it changes)
python3 -m wallet_judge.cli equity add 750
python3 -m wallet_judge.cli equity add 600 --at 2026-11-01T00:00
python3 -m wallet_judge.cli equity list

# 3. Inspect one wallet: monthly table + copyability
python3 -m wallet_judge.cli wallet 0xWALLET1                 # your equity at each trade's time
python3 -m wallet_judge.cli wallet 0xWALLET1 --mode today    # your latest equity for every trade
python3 -m wallet_judge.cli --json wallet 0xWALLET1

# 4. Backfill 4h candles for every perp (velocity; ~12 min first time, incremental after)
python3 -m wallet_judge.cli candles

# 5. Side-by-side table of all ingested wallets (no combined score)
python3 -m wallet_judge.cli compare
```

Live calls need a machine that can reach `api.hyperliquid.xyz` (your Mac).

## Definitions in force

- **Trade** = a round trip: a position taken from flat back to flat (a flip closes one and opens the next).
  Counted in the month it closes. A win = round-trip realised P&L − its fees > 0. Shown as context only.
- **Monthly Net P&L** = closed P&L − fees (incl. builder fees) + funding. Every fill and funding payment
  counts once, in the month it happened. Perps only; spot excluded.
- **Impact %** = Net P&L ÷ (V_start + Σ wᵢ·Fᵢ) × 100, perp account only. V_start must be an observed
  account value within 6h of month start; flows come from `userNonFundingLedgerUpdates`. Unavailable when
  equity can't be observed, a flow type is unknown, or flows exceed 50% of V_start; "approximate" above 10%.
  Account-value sampling frequency **is** verified (runs 1-3): `perpAllTime` weekly (168h median,
  gaps to 588h), `perpMonth` daily (~30 days held), `perpWeek`/`perpDay` ~2h (~7 days / ~25h held).
  Only the weekly series reaches older months, so months that fail the rules show dollars only.
- **Unrealised P&L (warning, not in Impact)**: month-end open positions × daily close at the boundary (current
  month: live mid) minus average entry. Warns when the unrealised loss ≥ 5% of the month's equity base, or
  ≥ that month's positive net P&L, or when it can't be computed (entry before data, no mark price).
- **Repeatability** (screening filter): over months with calculable Impact % and ≥1 fill. First match wins:
  insufficient (<6 months) → negative (median ≤ 0 and total ≤ 0) → one_month_driven (best month > 50% of
  positive months, or mean without best ≤ 0) → volatile (worst month loses more than the median positive month
  gains) → sustained (≥ 0.67 positive, median > 0, mean without best > 0) → mixed.
- **Fill collection is durable and coverage-tracked** (2026-12-08, from the Apex Wallet Judge design): each
  `userFillsByTime` page is written before the next is requested; the queried-and-answered time ranges are kept as
  merged intervals in `fill_coverage` (`coverage.covered`, `coverage.gaps`, `coverage.coverage_complete`); a pass
  resumes from the first hole; a wallet with no intervals is back-filled once from the exchange's oldest available
  fill; a full page inside one millisecond is recorded as a truncation event (`fill_coverage_events`), never skipped
  silently. `coverage_complete` is arithmetic (one interval from 0 to now), separate from the signals below.
- **Fill-history completeness** (per wallet, re-judged from the whole local cache on every `ingest`):
  `truncated` when some coin's earliest fill we hold already had a position open, so older fills exist that
  the API did not return; `complete` when the earliest fill is within 14 days of the account's first observed
  ledger or equity activity; `possibly_truncated` otherwise. There is no fill-count cap in force — live runs
  returned 14k–49k fills per wallet, so the documented ~10k limit is not used as a signal.
- Months with no fills: Impact N/A. When the history is `truncated` or `possibly_truncated`, months before the
  earliest fill we hold are `no_data`, and the month that fill lands in is `partial`.
- **Copy sizing** (default `same_pct_equity`): pct = source entry notional ÷ source account value at that
  time; copy = pct × your equity snapshot. Below $10 → not copyable, never rounded up. Source equity graded
  `ok` (point ≤1h old, no flows in between), `stale` (≤24h, or flows in between), `unavailable` (no size).

- **Velocity**: 4h bar move = |ln(close/prev close)| (absolute, so sharp drops count). Asset velocity = mean of
  the 42 completed bars (7 days) before an entry, ranked as a percentile against every perp with data at that
  bar (min 10). Wallet = notional-weighted mean percentile over the last 12 months (and per month).
  High ≥ 70, Medium 40–70, Low < 40; Insufficient if < 80% of entries have data.
- **Early edge (v3)**: copy entry C0 = first 5m close at/after the wallet's entry (a 0–5 min delay *proxy*,
  not a model of real execution). Gross = d × (C60 − C0)/C0 in bps, C60 = 5m close 60 min after C0. Net est. =
  gross − 9 bps (two base-tier taker fees only; no slippage, funding or extra delay). Entries in the same
  coin/direction within 1h of a cluster's first entry are merged. Labels: `insufficient_data` (< 30 eligible,
  neutral) → `no_delayed_entry_edge` (hit rate < 55% or median gross ≤ 0) → `not_positive_after_fees` (median
  net ≤ 0) → `positive_delayed_entry_edge`. Run-up and delay cost are context only. Hyperliquid keeps ~17 days
  of 5m candles; `ingest` stores them each run so the window grows.

## Web app (M1: evaluate → select → assign)

A browser UI for reviewing evaluated wallets, selecting them, and assigning them to a named Apex Trader
instance. Each instance is an independent trader with its own roster, capital and settings; Wallet
Finder records your *intent* and pushes it through Apex's own `POST /api/roster-follow`, which governs
only new copies. Nothing moves money. See `docs/MANAGED_MODE.md` and `docs/ISOLATION_TEST.md`.

```sh
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt   # once; web app only
scripts/run_server.sh                                                # http://127.0.0.1:8060
```

Settings are environment variables (`WJ_DB`, `WJ_HOST`, `WJ_PORT`), so the same code deploys to a server.
Two guards default to refuse: `WJ_ALLOW_LIVE_WRITES=1` permits writes to an instance reporting
`paper_trade=false`; `WJ_ALLOW_MULTI_INSTANCE=1` permits one wallet on several instances (only once the
isolation test has passed). Every push is a dry run unless confirmed, and a confirmed push first passes
the read-only managed-mode check. Apex tokens are read from the environment variable an instance names
(`token_env`); they are never stored.

The CLI, `ingest` and the launchd job stay standard-library only and never import the web stack. The
daily ingest now also writes each wallet's report to `report_cache`, which is what the UI shows.

## Discovery (M2: find traders from activity, not a leaderboard)

Candidates enter from **public activity**: the Hyperliquid `trades` WebSocket feed (every trade carries its
two counterparties) on the top-30 perps by 24h volume plus every coin the seed wallets trade, and the public
vault list (leaders). Manual entry stays. **No leaderboard** is used, required, or fallen back on. The exact
coin set and timestamp of every stream run is recorded (`stream_runs`) so coverage is reproducible.

Every observation is kept as a sighting aggregated per address/coin/minute with its count and side/slot
information - a sighting is not a trade, and sighting frequency is never a quality score. A staged funnel then
spends a bounded API budget: **Tier 1** (one `portfolio` call + an all-dex equity read, ~22-42 weight) gives
longevity evidence from the exchange's weekly P&L series - **labelled a proxy, never mixed with fill-derived
numbers**; **Tier 2** is the existing full ingest and the approved scoring (~1,800 weight, ~1 min). Daily caps
(`WJ_TIER1_DAILY_CAP=5000`; Tier 2 **reserved per group**: `WJ_TIER2_DAILY_CAP_WALLETS` for individual wallets (code
default 15; the installed hourly job sets **35** via its plist `EnvironmentVariables` since 2026-12-09, approved to clear the
230 screened wallets in ~7 days) and
`WJ_TIER2_DAILY_CAP_VAULTS=1` for vault entities (was 5; 1 while vaults are blocked), strict - unused slots never move between groups) are enforced across
runs through `run_log` (`tier2_wallets` / `tier2_vaults` rows) and a cap being hit is logged with the backlog. Consistency metrics (active months, positive-month share, best-month share of gains, drawdown,
round trips) are **evidence and queue-priority inputs, not gates**; market-maker-like wallets are labelled and
deprioritised, never removed; the only automatic screens are for non-traders (`is_vault`, `empty_account`)
and are reversible. Your decisions (`shortlisted | watching | rejected`) live in a separate field the
pipeline never touches.

```sh
python3 -m wallet_judge.cli discover-stream --seconds 120     # bounded; omit --seconds to run until killed
python3 -m wallet_judge.cli discover-import-vaults --limit 50
python3 -m wallet_judge.cli discover-run --tier1-cap 25 --tier2-cap-wallets 3 --tier2-cap-vaults 0   # (--tier2-cap N splits 3:1)
python3 -m wallet_judge.cli discover-add 0xWALLET --note "why"
```

`scripts/com.hlwalletjudge.discover-{stream,run}.plist` are prepared but **not loaded**. Enable the hourly discovery
cycle with `cp scripts/com.hlwalletjudge.discover-run.plist ~/Library/LaunchAgents/ && launchctl bootstrap gui/$(id -u)
~/Library/LaunchAgents/com.hlwalletjudge.discover-run.plist`; it defers while the daily ingest holds its lock.

**Daily job (decoupled 2026-12-08).** `ingest-daily` (run by the 09:00 launchd job) gives every tracked wallet a light
equity pass each day - one `portfolio` read (the exchange's 2-hourly/daily/weekly account-value series, exchange
timestamps, all perp dexes) plus one live all-dex snapshot, ~42 weight per wallet - and a full fills/funding/ledger/
marks/candles/report refresh per wallet every `WJ_FULL_REFRESH_DAYS` (7), oldest-first, at most ceil(n/7) a day so
the week's work is spread. A light pass writes only equity points; a wallet's completed full check is unchanged
until its own refresh. Measured API weight, runtime and peak RSS go to `run_log` (`equity_light`, `ingest_full`).
Vault Tier-2 slots are 1/day (`WJ_TIER2_DAILY_CAP_VAULTS`) while vault flows are unclassified.

## Wallet Manager (primary page)

`#manager` is the default view. It answers: which wallets meet the approved bar (repeatability `sustained`, i.e.
at least 6 measured months - nothing is lowered to fill the list), why the others do not yet, whether each fits
your manually entered equity, and what blocks the rest. Pooled vaults are a separate section with a standing
disclaimer and stay blocked from recommendation until the vault-flow rule is decided. Ranking inside
"Recommended" is the approved median monthly Impact % (equal at one decimal = tie, shown as such; no blended score).

Equity fit re-runs the existing copy-sizing logic (same % of equity, $10 floor) in `today` mode over the last 90
days of opening trades, anchored to compute time, against the latest `my_equity` row (the web form appends a dated
row, never edits). It needs the perp asset list, which the daily ingest now persists (`asset_universe`); no API
call is made from the web app. Under 30 trades in the window is flagged as a small sample (warning, not a gate).
It does not account for simultaneous exposure or leverage - the page says so. Results are cached per
(wallet, equity, window) in `copy_fit_cache` and recomputed when fills or the asset list change.

**Queue order (2026-12-08, staged rollout).** Individual wallets are ordered copyability-first: a wallet whose Tier-1
proxy was fetched after the rollout instant gets a tier band on top of the unchanged base score - `pass` (+400:
equity $5k-$2M, >= 6 proxy months, turnover proxy <= 50x/month), `young` (+300), `small`/`large` (+200),
`high_turnover`/`unknown` (+0). The cutoffs are **unvalidated ordering heuristics** - a turnover proxy and an equity
band, not evidence of copyability - and they never exclude anyone, never touch vault ordering, caps, eligibility or
the 6-month bar. Missing, null, negative or malformed proxy values make a wallet `unknown` (no band), never `pass`.
**Window probe (2026-12-09).** Before a screened wallet (band >= 200) competes for a Tier-2 slot, the pipeline fetches
one `userFillsByTime` page from t=0 (~120 weight, bounded by `WJ_PROBE_PER_RUN=60` per run, stored in `fill_probes`);
if the exchange's oldest available perp fill is under 60 days old the wallet is demoted to `short_window` (band 0 -
still queued, never excluded). Replay on the first 14 discovery-checked wallets: 9/9 window-capped high-frequency
wallets flagged, 5/5 long-history wallets kept. Legacy rows (proxy fetched before the rollout) keep the old 0-12 scores until an explicitly approved re-prioritisation;
`WJ_QUEUE_ORDER=longevity` restores the old formula instantly. `discover-yield-report` (read-only) shows, per tier,
what full checks actually found - history span, fills/day, measured months, completeness, copyable share, typical
clip - and the next-up composition under the stored, longevity and copyability orders.

`docs/proposals/` records the Tier-2 slot reservation (implemented) and the vault ledger-flow analysis (raw payload
capture implemented; no classification rule). Each ledger event's raw `delta` is now kept in `ledger.raw`.

## Tests

```sh
python3 -m unittest discover -s tests
```
