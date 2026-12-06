import os
import tempfile
import unittest

from wallet_judge.config import Settings
from wallet_judge.instances import assignments as asg
from wallet_judge.instances.apex_client import ApexClient
from wallet_judge.models import ApexInstance
from wallet_judge.store import Store
from tests.apex_fake import FakeApex

W1, W2 = "0x" + "1" * 40, "0x" + "2" * 40
PAPER_ONLY = Settings("x", "127.0.0.1", 8060, allow_live_writes=False, allow_multi_instance=False, apex_timeout_s=1)
LIVE_OK = Settings("x", "127.0.0.1", 8060, allow_live_writes=True, allow_multi_instance=False, apex_timeout_s=1)
MULTI = Settings("x", "127.0.0.1", 8060, allow_live_writes=False, allow_multi_instance=True, apex_timeout_s=1)


class Base(unittest.TestCase):
    def setUp(self):
        self.store = Store(os.path.join(tempfile.mkdtemp(), "t.sqlite"))
        self.store.put_instance(ApexInstance("a", "Apex A", "http://a:8053", None, True, 1,
                                             {"root": "/srv/apex-a", "port": "8053"}))
        self.store.put_instance(ApexInstance("b", "Apex B", "http://b:8054", None, True, 2,
                                             {"root": "/srv/apex-b", "port": "8054"}))

    def client(self, fake):
        return ApexClient("http://x", transport=fake.transport)

    def outcomes(self):
        return [(e.action, e.dry_run, e.confirmed, e.outcome) for e in reversed(self.store.assignment_events())]


class DryRunAndConfirmation(Base):
    def test_dry_run_is_the_default_and_sends_no_write(self):
        fake = FakeApex()
        asg.record_intent(self.store, W1, "a", PAPER_ONLY, now_ms=10)
        res = asg.push(self.store, self.client(fake), W1, "a", PAPER_ONLY, now_ms=11)   # no confirm
        self.assertTrue(res["dry_run"])
        self.assertEqual(res["would_call"]["body"], {"addr": W1, "action": "add"})
        self.assertEqual(fake.posts, [])                                   # NOTHING written to Apex
        self.assertEqual(self.store.assignments(wallet=W1)[0].state, "intended")
        self.assertEqual(self.outcomes(), [("intend", False, False, "recorded"), ("add", True, False, "dry_run")])

    def test_confirm_false_explicitly_is_still_a_dry_run(self):
        fake = FakeApex(); asg.record_intent(self.store, W1, "a", PAPER_ONLY, now_ms=10)
        asg.push(self.store, self.client(fake), W1, "a", PAPER_ONLY, confirm=False, now_ms=11)
        self.assertEqual(fake.posts, [])

    def test_confirmed_push_writes_once_and_records_pushed(self):
        fake = FakeApex(); asg.record_intent(self.store, W1, "a", PAPER_ONLY, now_ms=10)
        res = asg.push(self.store, self.client(fake), W1, "a", PAPER_ONLY, confirm=True, now_ms=11)
        self.assertFalse(res["dry_run"]); self.assertEqual(res["state"], "pushed")
        self.assertEqual(len(fake.posts), 1)
        self.assertEqual(fake.posts[0][1:], ("/api/roster-follow", {"addr": W1, "action": "add"}))
        self.assertIn(W1, fake.roster)
        self.assertEqual(self.store.assignments(wallet=W1)[0].state, "pushed")
        self.assertEqual(self.outcomes()[-1], ("add", False, True, "ok"))

    def test_push_requires_a_recorded_intent(self):
        with self.assertRaises(asg.AssignmentError):
            asg.push(self.store, self.client(FakeApex()), W1, "a", PAPER_ONLY, confirm=True)

    def test_removed_wallet_cannot_be_pushed_again_without_a_new_intent(self):
        fake = FakeApex(roster=[W1]); asg.record_intent(self.store, W1, "a", PAPER_ONLY, now_ms=10)
        asg.push(self.store, self.client(fake), W1, "a", PAPER_ONLY, confirm=True, now_ms=11)
        asg.remove(self.store, self.client(fake), W1, "a", PAPER_ONLY, confirm=True, now_ms=12)
        self.assertEqual(self.store.assignments(wallet=W1)[0].state, "removed")
        self.assertNotIn(W1, fake.roster)
        with self.assertRaises(asg.AssignmentError):
            asg.push(self.store, self.client(fake), W1, "a", PAPER_ONLY, confirm=True, now_ms=13)


class LiveMoneyGuard(Base):
    def test_live_instance_is_blocked_by_default(self):
        fake = FakeApex(paper_trade=False); asg.record_intent(self.store, W1, "a", PAPER_ONLY, now_ms=10)
        with self.assertRaises(asg.AssignmentError) as cm:
            asg.push(self.store, self.client(fake), W1, "a", PAPER_ONLY, confirm=True, now_ms=11)
        self.assertIn("WJ_ALLOW_LIVE_WRITES", str(cm.exception))
        self.assertEqual(fake.posts, [])
        self.assertEqual(self.outcomes()[-1], ("add", False, True, "blocked"))
        self.assertEqual(self.store.assignments(wallet=W1)[0].state, "intended")

    def test_live_instance_allowed_only_with_the_flag(self):
        fake = FakeApex(paper_trade=False); asg.record_intent(self.store, W1, "a", LIVE_OK, now_ms=10)
        asg.push(self.store, self.client(fake), W1, "a", LIVE_OK, confirm=True, now_ms=11)
        self.assertEqual(len(fake.posts), 1)

    def test_unknown_paper_state_fails_closed(self):
        fake = FakeApex(expose_paper=False); asg.record_intent(self.store, W1, "a", LIVE_OK, now_ms=10)
        with self.assertRaises(asg.AssignmentError):
            asg.push(self.store, self.client(fake), W1, "a", LIVE_OK, confirm=True, now_ms=11)
        self.assertEqual(fake.posts, [])

    def test_authorised_auto_roster_blocks_the_write(self):
        fake = FakeApex(auto_authorised=True); asg.record_intent(self.store, W1, "a", PAPER_ONLY, now_ms=10)
        with self.assertRaises(asg.AssignmentError) as cm:
            asg.push(self.store, self.client(fake), W1, "a", PAPER_ONLY, confirm=True, now_ms=11)
        self.assertIn("auto_roster", str(cm.exception)); self.assertEqual(fake.posts, [])

    def test_unreadable_auto_roster_is_reported_not_blocking(self):
        fake = FakeApex(auto_roster_readable=False); asg.record_intent(self.store, W1, "a", PAPER_ONLY, now_ms=10)
        res = asg.push(self.store, self.client(fake), W1, "a", PAPER_ONLY, confirm=True, now_ms=11)
        self.assertEqual(res["state"], "pushed")
        self.assertIn("unavailable", [c["result"] for c in res["managed_mode"]["checks"] if c["name"] == "auto_roster_off"])

    def test_identity_mismatch_blocks_but_absence_does_not(self):
        wrong = FakeApex(identity={"root": "/srv/apex-b", "port": "8054", "title": "B"})
        asg.record_intent(self.store, W1, "a", PAPER_ONLY, now_ms=10)
        with self.assertRaises(asg.AssignmentError) as cm:
            asg.push(self.store, self.client(wrong), W1, "a", PAPER_ONLY, confirm=True, now_ms=11)
        self.assertIn("identity", str(cm.exception)); self.assertEqual(wrong.posts, [])
        absent = FakeApex(expose_identity=False)
        res = asg.push(self.store, self.client(absent), W1, "a", PAPER_ONLY, confirm=True, now_ms=12)
        self.assertEqual(res["state"], "pushed")

    def test_unreachable_instance_blocks(self):
        fake = FakeApex(healthy=False); asg.record_intent(self.store, W1, "a", PAPER_ONLY, now_ms=10)
        with self.assertRaises(asg.AssignmentError):
            asg.push(self.store, self.client(fake), W1, "a", PAPER_ONLY, confirm=True, now_ms=11)
        self.assertEqual(fake.posts, [])


class RefusedWrites(Base):
    def test_409_refusal_is_recorded_and_state_unchanged(self):
        fake = FakeApex(follow_status=409, follow_body={"ok": False, "error": "add refused: MIN_ROSTER_SIZE"})
        asg.record_intent(self.store, W1, "a", PAPER_ONLY, now_ms=10)
        with self.assertRaises(asg.AssignmentError) as cm:
            asg.push(self.store, self.client(fake), W1, "a", PAPER_ONLY, confirm=True, now_ms=11)
        self.assertIn("MIN_ROSTER_SIZE", str(cm.exception))          # Apex's reason surfaced verbatim
        self.assertEqual(len(fake.posts), 1)                          # exactly one attempt, no retry
        self.assertEqual(self.store.assignments(wallet=W1)[0].state, "intended")
        self.assertEqual(self.outcomes()[-1], ("add", False, True, "refused"))

    def test_403_is_refused_and_500_is_error(self):
        for status, outcome in ((403, "refused"), (500, "error")):
            store = Store(os.path.join(tempfile.mkdtemp(), "t.sqlite"))
            store.put_instance(ApexInstance("a", "A", "http://a", None, True, 1))
            fake = FakeApex(follow_status=status)
            asg.record_intent(store, W1, "a", PAPER_ONLY, now_ms=10)
            with self.assertRaises(asg.AssignmentError):
                asg.push(store, self.client(fake), W1, "a", PAPER_ONLY, confirm=True, now_ms=11)
            self.assertEqual(store.assignment_events()[0].outcome, outcome)


class PerInstanceIsolation(Base):
    def test_pushing_to_a_sends_nothing_to_b(self):
        a, b = FakeApex(), FakeApex(identity={"root": "/srv/apex-b", "port": "8054"})
        asg.record_intent(self.store, W1, "a", PAPER_ONLY, now_ms=10)
        asg.push(self.store, self.client(a), W1, "a", PAPER_ONLY, confirm=True, now_ms=11)
        self.assertEqual(len(a.posts), 1)
        self.assertEqual(b.calls, [])                                  # not even a read

    def test_one_instance_per_wallet_until_the_isolation_test_passes(self):
        asg.record_intent(self.store, W1, "a", PAPER_ONLY, now_ms=10)
        with self.assertRaises(asg.AssignmentError) as cm:
            asg.record_intent(self.store, W1, "b", PAPER_ONLY, now_ms=11)
        self.assertIn("ISOLATION_TEST", str(cm.exception)); self.assertIn("a", str(cm.exception))
        self.assertEqual([x.instance_id for x in self.store.assignments(wallet=W1)], ["a"])

    def test_guard_lifts_only_with_the_flag(self):
        asg.record_intent(self.store, W1, "a", MULTI, now_ms=10)
        asg.record_intent(self.store, W1, "b", MULTI, now_ms=11)
        self.assertEqual(sorted(x.instance_id for x in self.store.assignments(wallet=W1)), ["a", "b"])

    def test_a_removed_assignment_does_not_block_another_instance(self):
        fake = FakeApex(roster=[W1]); asg.record_intent(self.store, W1, "a", PAPER_ONLY, now_ms=10)
        asg.push(self.store, self.client(fake), W1, "a", PAPER_ONLY, confirm=True, now_ms=11)
        asg.remove(self.store, self.client(fake), W1, "a", PAPER_ONLY, confirm=True, now_ms=12)
        asg.record_intent(self.store, W1, "b", PAPER_ONLY, now_ms=13)   # allowed: no ACTIVE assignment elsewhere

    def test_different_wallets_on_different_instances_is_fine(self):
        asg.record_intent(self.store, W1, "a", PAPER_ONLY, now_ms=10)
        asg.record_intent(self.store, W2, "b", PAPER_ONLY, now_ms=11)


class Validation(Base):
    def test_wallet_must_be_an_address(self):
        for bad in ("", "0x123", "not-an-address", "0x" + "g" * 40):
            with self.assertRaises(asg.AssignmentError):
                asg.record_intent(self.store, bad, "a", PAPER_ONLY)

    def test_unknown_or_disabled_instance(self):
        with self.assertRaises(asg.AssignmentError):
            asg.record_intent(self.store, W1, "zzz", PAPER_ONLY)
        self.store.put_instance(ApexInstance("off", "Off", "http://off", None, False, 3))
        with self.assertRaises(asg.AssignmentError):
            asg.record_intent(self.store, W1, "off", PAPER_ONLY)
