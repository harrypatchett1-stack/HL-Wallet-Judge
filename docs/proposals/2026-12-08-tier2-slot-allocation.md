# Proposal: reserve daily Tier-2 slots — 15 individual wallets / 5 vaults

Status: **proposal only, not implemented** (Harry, 2026-12-07: "do not implement until I approve that specific
pipeline change"). This changes pipeline behaviour, so it is kept out of the Wallet Manager commit.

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
