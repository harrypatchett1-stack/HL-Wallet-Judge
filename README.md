# HL Wallet Judge

Ranks Hyperliquid wallets on separate dimensions, never blended into one score:

1. **Monthly Impact (%)**: monthly net P&L ÷ wallet equity (Modified Dietz denominator, *pending approval*)
2. **Consistency** of Impact across active months (repeatability labels, *pending approval*)
3. **Copyability** at the same % of equity as the source wallet, with your dated equity and a $10 minimum
4. **Market velocity** (*pending approval*)
5. **Early-entry edge** (*pending approval*)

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

# 4. Side-by-side table of all ingested wallets (no combined score)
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
  **Currently reported as `pending_approval`** (`EquityConfig.approved = False`).
- Months with no fills: Impact N/A. Months before the earliest retrievable fill (10k-fill cap): `no_data`.
- **Copy sizing** (default `same_pct_equity`): pct = source entry notional ÷ source account value at that
  time; copy = pct × your equity snapshot. Below $10 → not copyable, never rounded up. Source equity graded
  `ok` (point ≤1h old, no flows in between), `stale` (≤24h, or flows in between), `unavailable` (no size).

## Tests

```sh
python3 -m unittest discover -s tests
```
