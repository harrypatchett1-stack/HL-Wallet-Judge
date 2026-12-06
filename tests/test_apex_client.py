import unittest

from wallet_judge.instances.apex_client import ApexClient, ApexError
from tests.apex_fake import FakeApex

W = "0x" + "a" * 40


class ApexClientTests(unittest.TestCase):
    def client(self, fake, token=None):
        return ApexClient("http://apex-a:8053/", token=token, transport=fake.transport)

    def test_reads_parse_the_verified_shapes(self):
        fake = FakeApex(roster=[W, "0x" + "B" * 40], blocklist=[{"wallet": W.upper(), "reason": "dead"}])
        c = self.client(fake)
        self.assertEqual(c.roster(), sorted([W, "0x" + "b" * 40]))          # /api/wallets rows carry `wallet`
        self.assertEqual(c.blocklist(), [{"wallet": W, "reason": "dead"}])  # /api/blocklist {wallets: [...]}
        self.assertTrue(c.status()["paper_trade"])
        self.assertFalse(c.auto_roster()["authorised"])
        self.assertEqual(c.roster_prune_preview()["enabled"], True)
        self.assertEqual(c.health(), {"ok": True})

    def test_prune_is_only_ever_previewed(self):
        fake = FakeApex(); self.client(fake).roster_prune_preview()
        self.assertEqual(fake.calls[-1][0], "GET")
        self.assertIn("/api/roster-prune", fake.calls[-1][1])

    def test_403_and_409_raise_with_apex_reason(self):
        for status in (403, 409):
            fake = FakeApex(follow_status=status, follow_body={"ok": False, "error": "add refused: floor"})
            with self.assertRaises(ApexError) as cm:
                self.client(fake).roster_follow(W, "add")
            self.assertEqual(cm.exception.status, status)
            self.assertIn("add refused: floor", str(cm.exception))

    def test_unreachable_raises_status_zero(self):
        with self.assertRaises(ApexError) as cm:
            self.client(FakeApex(healthy=False)).health()
        self.assertEqual(cm.exception.status, 0)

    def test_token_is_sent_only_when_configured(self):
        fake = FakeApex(); self.client(fake).roster_follow(W, "add")
        self.assertNotIn("token", fake.posts[0][2])
        fake = FakeApex(); self.client(fake, token="s3cret").roster_follow(W, "add")
        self.assertEqual(fake.posts[0][2]["token"], "s3cret")

    def test_invalid_action_never_reaches_the_wire(self):
        fake = FakeApex()
        with self.assertRaises(ValueError):
            self.client(fake).roster_follow(W, "nuke")
        self.assertEqual(fake.calls, [])
