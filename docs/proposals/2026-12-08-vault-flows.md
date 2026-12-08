# Analysis: vault ledger events and Impact % (no rule implemented)

Status: **analysis; no classification rule**. Harry (2026-12-07): do not implement a vault-flow rule and do not make a test
deposit. Vault recommendations in Wallet Manager stay blocked until a rule is approved.
**Option A (raw payload capture) APPROVED and implemented 2026-12-08** as evidence preservation only: `LedgerEvent.raw`,
additive `ledger.raw` column, filled by the existing ledger fetch in each scheduled ingest (no extra request, existing
rows untouched until that wallet's ledger is re-fetched as it already is every run). Tests: `tests/test_ledger_raw.py`.

## Why it matters

Impact % = monthly net P&L ÷ Modified-Dietz equity. Every ledger event in a month must be classified as a perp
flow (+/−/0) or the month is `equity_unavailable`. The vault family is unclassified by design
(`classify_perp_flow` returns `None`: "vault flows and anything new: not guessed"). Measured now (2026-12-07):

| Event type | Events held | Wallets | Where they sit | Amount stored? |
|---|---|---|---|---|
| `vaultDeposit` | 44,272 | 23 | mostly on **vault entities'** own ledgers (depositors' money arriving) | yes (`usdc`), mean $32,967, max $26.9M |
| `vaultWithdraw` | 34,702 | 23 | same | **no** — the stored `usdc` is NULL for every one: the payload field the parser reads (`usdc` / `usdcValue`) is absent for withdrawals |
| `vaultLeaderCommission` | 13,976 | 2 | 13,975 on one **leader** wallet (`0x2b804617…`, the Systemic leader) | yes, mean $65.73, total $918,278 |
| `vaultCreate` | 26 | 22 | one per vault at creation (the leader's seed deposit, $100–$250k) | yes |
| `vaultDistribution` | 7 | 3 | leader wallets | yes |

Impact on the current reports: **17 of 19 vaults** have months blocked by these events (29 months, 21 of them since
July 2026); the leader wallet above is blocked in every month it was active. Because a vault receives deposits and
withdrawals continuously, a vault can essentially **never** get a calculable month without a rule — this is a
structural, not a transient, blocker.

## Concrete examples (read from the store)

1. Vault entity `0x010461c1…703a` (a pooled vault, $554M of deposits over its life):
   `2023-05-04 23:39 vaultCreate $100.00` → `2023-05-05 00:15 vaultDeposit $2,966.67` → `00:19 vaultDeposit $5,597.41`
   → `01:41 vaultDeposit $4,354.72` … and 1,329 `vaultWithdraw` events with no amount stored.
   From the vault account's own point of view these are plainly external money in / out — exactly what `deposit` /
   `withdraw` are for an individual wallet. December 2026 alone has 4 such events blocking the month.

2. Leader wallet `0x2b804617…` (Systemic): 13,975 `vaultLeaderCommission` credits, e.g. `2026-12-07 08:39 $1.34`,
   `08:38 $0.80`, `08:07 $3.93`, `07:14 $2.08`. These are fee income paid by the vault to the leader, not trading
   P&L of the leader's own perp account. If they land in the leader's perp account they are an inflow (+); if they
   land in spot they are 0 for the perp account. The payload does not say which.

3. Depositor wallet `0xc69ae428…` (an individual wallet that uses vaults): `2023-12-09 vaultDeposit $2,000` →
   `2023-12-21 vaultWithdraw (amount unknown)` → `2024-01-08 vaultWithdraw` then `vaultDeposit $1,500` two minutes
   later → `2024-02-28 vaultWithdraw` then `vaultDeposit $20,000` 33 minutes later. Whether a deposit is an
   **outflow** from this wallet's measured equity depends on whether the exchange's `portfolio` account value
   includes the wallet's vault equity. HANDOFF already records this as untestable with the wallets we hold (all show
   $0.00 vault equity), and the equity-correlation method cannot settle it (control events only have equity points
   at ±96h, where trading P&L swamps any single flow). No equity points exist around the 2024-02-28 example either.

## How each type would affect equity and Impact, by account side

| Type | On the **vault's** ledger | On a **depositor's** ledger | On the **leader's** ledger |
|---|---|---|---|
| `vaultDeposit` | +amount (external money in). Unambiguous. | −amount if vault equity is *outside* the measured account value; 0 if *inside*. Unknown. | same as depositor (leaders also deposit) |
| `vaultWithdraw` | −amount. Unambiguous in direction, but the **amount is not captured** today. | +amount or 0, mirror of the above. | same |
| `vaultCreate` | +amount (seed). | — | −amount or 0, mirror of deposit. |
| `vaultLeaderCommission` | −amount if paid out of the vault's equity (likely, but unverified) | — | +amount if credited to perp, 0 if to spot. Unknown. |
| `vaultDistribution` | −amount (profit paid out) | +amount or 0 | +amount or 0 |

Getting the depositor side wrong is not noise: a $20,000 deposit mis-classified on a $70k account moves the
denominator ~30% and flips the month between "reliable", "approximate" and "unavailable" under the approved
thresholds. That is why the code refuses to guess.

## Options

**Option A — capture first, decide later (recommended, zero risk).**
Store the raw ledger `delta` payload (additive column on `ledger`, or an additive `ledger_raw` table) during the
existing daily ingest, which already fetches every event. Cost: none in API weight; a few MB of storage. It makes
the `vaultWithdraw` amount field visible, shows whether commission payloads name a destination account, and lets
every later rule be tested against real payloads instead of guesses. Nothing is classified; nothing changes in Impact.

**Option B — classify the vault-entity side only.**
On a vault address's own ledger: `vaultCreate`/`vaultDeposit` = +amount, `vaultWithdraw`/`vaultDistribution`/
`vaultLeaderCommission` = −amount. Depositor and leader ledgers stay unclassified. Unblocks the 17 vaults' months.
Risks: (i) withdrawals have no stored amount today, so B is impossible before A; (ii) the Modified-Dietz flow limit
(50% of starting equity) will mark many vault months `unavailable` or `approximate` anyway — vaults with heavy
deposit churn (e.g. 441 events in one month on `0xbc5bf88f…`) may still not get a reliable Impact %; (iii) whether
commissions are paid out of vault equity needs confirming from the raw payloads.

**Option C — classify the depositor/leader side under an assumption.**
Pick H1 ("vault equity is outside the account value": deposit −, withdraw +) or H2 ("inside": both 0). Rejected for
now: untestable with current data, and the error is a systematic bias in Impact % for exactly the wallets most
likely to be recommended.

**Option D — the $10 test deposit.** Declined by Harry. Recorded for completeness: it is the only way to settle H1
vs H2 directly.

## Recommendation

Approve **Option A** now (purely additive, no API cost, no classification). Revisit **Option B** once one or two
ingests have captured real `vaultWithdraw` and `vaultLeaderCommission` payloads, with a worked example per type
before any rule is written. Keep vaults blocked in Wallet Manager until then — the UI already says so on every
vault row.

## The `vaultWithdraw` data gap — stored evidence and the smallest safe fix (added 2026-12-08)

What the store holds (read-only query, 2026-12-08 06:00 UTC):

| kind | events | `usdc` NULL | `perp_flow` NULL (unclassified) |
|---|---|---|---|
| vaultDeposit | 44,272 | 0 | 44,272 |
| vaultWithdraw | 34,702 | **34,702 (100%)** | 34,702 |
| vaultLeaderCommission | 13,976 | 0 | 13,976 |
| vaultCreate | 26 | 0 | 26 |
| vaultDistribution | 7 | 0 | 7 |

Example from the vault entity `0x010461c1…703a` (deposits carry amounts, every withdrawal is blank):
`2026-07-06 05:31 vaultDeposit $30,248.22` · `2026-07-08 02:34 vaultDeposit $30,012.21` · `2026-07-13 01:59
vaultDeposit $30,396.77` … and all 1,329 of its `vaultWithdraw` rows have `usdc = NULL`.

Why: `providers/hyperliquid.py::ledger()` keeps only three things from each event's `delta` — `type`,
`usdc` (falling back to `usdcValue`) and the classified `perp_flow` — and the raw `delta` is discarded. Deposits
expose `usdc`; withdrawal payloads evidently do not use that field name. (Hyperliquid's public API documentation
describes `vaultWithdraw` deltas with fields such as `requestedUsd`, `commission`, `closingCost`, `basis` and
`netWithdrawnUsd` — this must be confirmed from a captured payload, not assumed; no API call was made for this note.)
The stored rows therefore cannot say how much left the vault, so even a vault-side rule (Option B above) cannot be
written today.

Smallest safe change (not implemented; proposal only):
1. `LedgerEvent` gains an optional `raw: Optional[str] = None` (the JSON of the event's `delta`, unchanged).
2. `ledger` table gains an additive column `raw TEXT` via the existing `_migrate()` pattern (`ALTER TABLE … ADD
   COLUMN`); `replace_ledger()` writes it.
3. `provider.ledger()` sets `raw=json.dumps(d)` for every event. No new request: the ledger is already fully
   re-fetched for every tracked wallet on every ingest (500/page), so the very next scheduled run fills `raw` for
   all ~95k events at zero extra API weight.
4. Nothing reads `raw` yet. `usdc`, `perp_flow`, Impact % and every report stay byte-for-byte the same.

Why it is safe: additive column, no existing value rewritten, no behaviour change, no classification. Storage: the
ledger table is ~95k rows; a delta payload is ~150–300 bytes, so roughly 20–30 MB. Risk: none identified beyond
disk use. Alternative considered and rejected: adding a second field-name fallback (e.g. `netWithdrawnUsd`) to the
parser — that guesses a semantic (net vs requested, before/after commission) that should be read from real payloads
first.

Decision needed: approve the raw-payload capture (steps 1–4). After one scheduled ingest the actual withdrawal
and commission payloads can be shown verbatim and Option B written with worked examples.
