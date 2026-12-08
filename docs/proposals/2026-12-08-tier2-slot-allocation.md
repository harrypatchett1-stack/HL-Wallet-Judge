# Proposal: reserve daily Tier-2 slots — 15 individual wallets / 5 vaults

Status: **APPROVED and implemented 2026-12-08** (Harry: strict 15/5, no roll-over, keep it measurable and review after a
few cycles). Implementation: `config.py` (`WJ_TIER2_DAILY_CAP_WALLETS=15`, `WJ_TIER2_DAILY_CAP_VAULTS=5`),
`pipeline.tier2_group / tier2_caps / run_pipeline`, per-group `run_log` kinds `tier2_wallets` / `tier2_vaults`,
CLI `--tier2-cap-wallets/--tier2-cap-vaults` (legacy `--tier2-cap N` splits 3:1). Tests: `tests/test_tier2_reservation.py`.
The text below is the proposal as reviewed.

## The problem it fixes

All 19 Tier-2 slots used so far went to vault entities. `compute_priority` gives a vault entity +2 for its public
track record, and vault entities also tend to score on months-active and evidence level, so with one shared queue
no individual wallet reaches a full check. Wallet Manager's individual-wallet section therefore has only the five
hand-added wallets in it. Bottleneck "No individual wallet has reached a full check through discovery": 0.

## What changes (and what does not)

- `compute_priority` is **unchanged**. Queue order within each group stays exactly as it is; this proposal only
  changes which *group* each daily slot is drawn from.
- The daily Tier-2 cap stays 20. It is split into two budgets: `WJ_TIER2_DAILY_CAP_WALLETS=15` and
  `WJ_TIER2_DAILY_CAP_VAULTS=5`. A candidate counts as a vault if `ROLE_VAULT` is in its roles; everything else
  (personal wallets, vault leaders' own wallets, role-less addresses) draws from the wallet budget.
- Unused budget does **not** roll over between groups (strict reservation, so the guarantee is simple to reason
  about). If Harry prefers roll-over, it is a one-line change noted below.
- Each budget is enforced across runs in the same day via the existing `run_log` ledger: two additional rows per
  run with kinds `tier2_wallets` and `tier2_vaults` (the existing `tier2` row is kept, so nothing that reads it
  changes).
- Operator "Evaluate next" (`queue_now`, priority 99) still jumps the queue **within its own group**.

## Exact diff (wallet_judge/config.py, wallet_judge/discovery/pipeline.py)

```diff
--- a/wallet_judge/config.py
+++ b/wallet_judge/config.py
@@ class Settings
     tier1_daily_cap: int = 5000
     tier2_daily_cap: int = 20
+    tier2_daily_cap_wallets: int = 15     # reserved for non-vault candidates
+    tier2_daily_cap_vaults: int = 5       # reserved for vault entities (ROLE_VAULT)
@@ def settings()
         tier2_daily_cap=int(os.environ.get("WJ_TIER2_DAILY_CAP", "20")),
+        tier2_daily_cap_wallets=int(os.environ.get("WJ_TIER2_DAILY_CAP_WALLETS", "15")),
+        tier2_daily_cap_vaults=int(os.environ.get("WJ_TIER2_DAILY_CAP_VAULTS", "5")),

--- a/wallet_judge/discovery/pipeline.py
+++ b/wallet_judge/discovery/pipeline.py
@@ def run_pipeline(...)
-    done_today, _ = store.day_counts("tier2", day0)
-    room = max(0, t2_cap - done_today)
-    q = [c for c in store.candidates(status="queued", order="priority DESC, first_seen_ms ASC") if _due(c, now_ms)]
-    for c in q:
-        if room <= 0:
-            out["cap_hit"].append("tier2"); break
+    # Reserved budgets (Harry, 2026-12-07): 15 slots for individual wallets, 5 for vault entities, enforced
+    # across runs through two extra run_log kinds. Priority order inside each group is unchanged.
+    caps = {"wallets": settings.tier2_daily_cap_wallets, "vaults": settings.tier2_daily_cap_vaults}
+    if tier2_cap is not None:                      # an explicit --tier2-cap keeps the 3:1 split
+        caps = {"wallets": tier2_cap - tier2_cap // 4, "vaults": tier2_cap // 4}
+    room = {g: max(0, caps[g] - store.day_counts(f"tier2_{g}", day0)[0]) for g in caps}
+    done = {g: 0 for g in caps}
+    q = [c for c in store.candidates(status="queued", order="priority DESC, first_seen_ms ASC") if _due(c, now_ms)]
+    for c in q:
+        g = "vaults" if ROLE_VAULT in c.role_set else "wallets"
+        if room[g] <= 0:
+            if f"tier2_{g}" not in out["cap_hit"]:
+                out["cap_hit"].append(f"tier2_{g}")
+            continue                               # keep scanning: the other group may still have room
         log(f"tier2 {c.address[:10]} (priority {c.priority}: {c.priority_reasons})")
         c2 = tier2_one(store, provider, c, now_ms, limiter)
         if c2.status == "no_perp_fills":
             out["tier2_skipped_no_perp"] = out.get("tier2_skipped_no_perp", 0) + 1   # slot NOT consumed
             continue
-        out["tier2"] += 1; room -= 1
+        out["tier2"] += 1; room[g] -= 1; done[g] += 1
         if c2.status == "failed":
             out["failures"] += 1
+    out["tier2_by_group"] = done
@@
     store.put_run(run_id + "-t2", "tier2", started, ended, out["tier2"], 0, 0.0, out["backlog"]["queued"], "tier2" in out["cap_hit"], {})
+    for g in caps:
+        store.put_run(run_id + f"-t2-{g}", f"tier2_{g}", started, ended, done[g], 0, 0.0, 0, f"tier2_{g}" in out["cap_hit"], {})
```

Roll-over variant (if wanted): after the loop, if one group's `room` is still > 0 and the other group's queue is
non-empty, run a second pass over the leftover candidates of the other group with the spare room. Not proposed by
default because it weakens the guarantee that 15 individual wallets are checked whenever 15 are queued.

## Tests to add (tests/test_pipeline.py)

```python
def test_tier2_slots_are_reserved_per_group(self):
    # 3 vaults with priority 9 and 3 wallets with priority 1 queued; caps wallets=2, vaults=1
    for i in range(3):
        self.store.put_candidate(Candidate(V[i], 1, 1, status="queued", roles="vault", priority=9))
        self.store.put_candidate(Candidate(W[i], 1, 1, status="queued", roles="personal_wallet", priority=1))
    s = replace(S, tier2_daily_cap_wallets=2, tier2_daily_cap_vaults=1)
    out = pl.run_pipeline(self.store, s, FakeProvider(fills_for=V + W), now_ms=NOW)
    self.assertEqual(out["tier2_by_group"], {"wallets": 2, "vaults": 1})       # low-priority wallets still get their 2 slots
    self.assertEqual(sorted(out["cap_hit"]), ["tier2_vaults", "tier2_wallets"])
    self.assertEqual({c.status for c in map(self.store.candidate, W)} & {"evaluated"}, {"evaluated"})

def test_group_budgets_are_enforced_across_runs_in_a_day(self):
    # first run uses 1 of 1 vault slot; second run the same day evaluates no vault even though one is queued
    ...
    self.assertEqual(out2["tier2_by_group"]["vaults"], 0); self.assertIn("tier2_vaults", out2["cap_hit"])

def test_no_perp_fills_does_not_consume_a_group_slot(self):
    ...

def test_priority_order_within_a_group_is_unchanged(self):
    # two wallets, priority 5 and 7, cap wallets=1 -> the priority-7 wallet is evaluated
    ...

def test_explicit_tier2_cap_keeps_the_three_to_one_split(self):
    # --tier2-cap 4 -> wallets 3, vaults 1; --tier2-cap 1 -> wallets 1, vaults 0
    ...
```

The existing `test_pipeline` tests that assert `cap_hit == ["tier2"]` would be updated to the new group names.

## Risks

- Vault Tier-2 checks are ~10x the modelled API cost (observed); 5 vault slots a day keeps that bounded.
- A wallet mis-labelled as a vault (roles are observed, not inferred) would draw from the wrong budget; roles are
  only set from the public vault list or the leader relationship, so this is unlikely and visible in the row.
- `--tier2-cap` on the CLI changes meaning slightly (split 3:1 instead of one pool). Recovery runs that used
  `--tier2-cap 1` would evaluate one wallet and zero vaults.

## Decision needed

Approve as written (strict reservation), approve with roll-over, or change the 15/5 split.

## Strict reservation vs roll-over — concrete slot usage (added 2026-12-08)

Both variants keep `compute_priority` untouched and keep the 20/day total. They differ only in what happens to
budget one group cannot use. Examples use today's real queue shape: 3,753 individual wallets queued, 71
vault-related addresses queued, caps wallets=15 / vaults=5. Pipeline runs are manual today (no job loaded).

| Day / situation | Strict reservation (proposed) | Roll-over |
|---|---|---|
| **Day 1 — plenty of both** (3,753 wallets, 71 vaults queued) | 15 wallets + 5 vaults = 20 | identical: 15 + 5 = 20 |
| **Vault queue exhausted** (say day 15: 0 vaults due, 3,500 wallets queued) | 15 wallets; 5 slots go **unused** | 15 wallets, then the 5 spare vault slots are offered to wallets → **20 wallets** |
| **Wallet queue exhausted** (hypothetical: 0 wallets due, 40 vaults queued) | 5 vaults; 15 slots unused | 5 vaults, then 15 spare → **20 vaults** |
| **Guard skips** (a queued wallet turns out to have no perp fills of its own) | not counted against any budget (unchanged today) | same |
| **Two runs in one day** (recovery-style): run 1 did 10 wallets + 5 vaults | run 2 may do 5 more wallets, 0 vaults | run 2 may do 5 more wallets, 0 vaults — roll-over only applies **within** a run to the budget the other group left unused *in that run*; it never re-opens a budget already spent earlier in the day |
| **Operator "Evaluate next" on a vault** when vault budget for the day is spent | waits until tomorrow (stays at priority 99 in its group) | same under roll-over unless the wallet group leaves slots unused in that run |
| **`--tier2-cap 1`** (recovery runs) | 1 wallet, 0 vaults | 1 wallet, 0 vaults; if no wallet is due, the 1 spare slot goes to a vault |

Exact behaviour change versus today (one shared queue by priority):
- Today the 20 highest-priority due candidates are checked regardless of type; with vault entities carrying the
  +2 track-record bonus plus longevity credit, that has produced 19 vaults / 0 individual wallets.
- Under **strict reservation**, at most 5 vaults are checked per day whatever their priority, and 15 individual
  wallets are checked whenever at least 15 are due. Idle budget is lost for the day. Guarantee is absolute and
  the run_log ledger is trivial to audit (two kinds, two caps).
- Under **roll-over**, the same guarantee holds *while both queues have work*; once one queue runs dry the
  other may take the whole 20. Day-to-day throughput is higher, but a day's result can again be 20 vaults if no
  individual wallet is due (unlikely with 3,753 queued, but the guarantee is conditional). It adds a second pass
  in `run_pipeline` and a third `cap_hit` state ("rolled over"), so slightly more to test.
- Cost: vault Tier-2 checks measured ~10x the modelled weight; roll-over into vaults could spend up to 4x the
  vault API weight of a strict day. Roll-over into wallets costs the same as any wallet day.

Recommendation unchanged: **strict reservation**, because the point of the change is the individual-wallet
guarantee and the unused-slot cost (a few vault checks a day forgone once vaults run dry) is small; roll-over can
be added later as a one-line second pass if idle slots become a real bottleneck.
