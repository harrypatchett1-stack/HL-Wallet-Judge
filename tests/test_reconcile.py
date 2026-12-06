import unittest

from wallet_judge.instances.reconcile import (APEX_REMOVED, BLOCKLISTED, NOT_YET_PUSHED, REMOVED_STILL_FOLLOWED,
                                              UNMANAGED_ON_APEX, reconcile, summarise)
from wallet_judge.models import Assignment

A = lambda w, st, inst="a": Assignment(w, inst, st, 1, "operator")  # noqa: E731
W = [f"0x{i:040x}" for i in range(1, 7)]


class Reconcile(unittest.TestCase):
    def kinds(self, out):
        return sorted((d.wallet, d.kind) for d in out)

    def test_in_sync_is_empty(self):
        self.assertEqual(reconcile("a", [A(W[0], "pushed")], [W[0]], []), [])

    def test_each_discrepancy_kind(self):
        assignments = [A(W[0], "intended"),          # never pushed, not followed
                       A(W[1], "pushed"),            # pushed, Apex no longer follows it
                       A(W[2], "pushed"),            # pushed and blocklisted (still on roster)
                       A(W[3], "removed")]           # removed here, Apex still follows it
        roster = [W[2], W[3], W[4]]                  # W[4]: followed with no intent at all
        blocklist = [{"wallet": W[2], "reason": "dead"}, {"wallet": W[1], "reason": "ineligible 7d"}]
        out = reconcile("a", assignments, roster, blocklist)
        self.assertEqual(self.kinds(out), sorted([
            (W[0], NOT_YET_PUSHED), (W[1], APEX_REMOVED), (W[1], BLOCKLISTED),
            (W[2], BLOCKLISTED), (W[3], REMOVED_STILL_FOLLOWED), (W[4], UNMANAGED_ON_APEX)]))
        removed = next(d for d in out if d.kind == APEX_REMOVED)
        self.assertIn("ineligible 7d", removed.detail)          # Apex's own reason is carried through
        self.assertEqual(summarise(out)["total"], 6)

    def test_other_instances_assignments_are_ignored(self):
        out = reconcile("a", [A(W[0], "pushed", inst="b")], [], [])
        self.assertEqual(out, [])

    def test_pure_no_mutation(self):
        assignments = [A(W[0], "pushed")]; roster = [W[1]]; bl = []
        reconcile("a", assignments, roster, bl)
        self.assertEqual(assignments[0].state, "pushed"); self.assertEqual(roster, [W[1]]); self.assertEqual(bl, [])

    def test_case_insensitive_addresses(self):
        self.assertEqual(reconcile("a", [A(W[0], "pushed")], [W[0].upper()], []), [])
