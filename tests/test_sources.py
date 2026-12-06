import os
import tempfile
import unittest

from wallet_judge.discovery.sources import add_manual, import_vault_leaders
from wallet_judge.store import Store

L1, L2, V1, V2, V3 = ("0x" + "1" * 40, "0x" + "2" * 40, "0x" + "a" * 40, "0x" + "b" * 40, "0x" + "c" * 40)
VAULTS = [{"apr": 0.1, "pnls": [[1, "0"]], "summary": {"leader": L1, "vaultAddress": V1, "name": "Alpha", "tvl": "500", "isClosed": False, "createTimeMillis": 1}},
          {"apr": 0.2, "pnls": [], "summary": {"leader": L1, "vaultAddress": V2, "name": "Beta", "tvl": "900", "isClosed": True, "createTimeMillis": 2}},
          {"apr": 0.0, "pnls": [], "summary": {"leader": L2.upper(), "vaultAddress": V3, "name": "Gamma", "tvl": "10", "isClosed": False, "createTimeMillis": 3}},
          {"summary": {"leader": "not-an-address", "vaultAddress": "", "name": "Junk", "tvl": "0"}}]


class VaultImport(unittest.TestCase):
    def setUp(self):
        self.store = Store(os.path.join(tempfile.mkdtemp(), "t.sqlite"))

    def test_leaders_become_candidates_with_one_provenance_row_per_vault(self):
        r = import_vault_leaders(self.store, fetch=lambda: VAULTS, now_ms=1000)
        self.assertEqual(r, {"vaults": 4, "leaders": 2, "vault_addresses": 3, "links": 3, "skipped": 1})
        self.assertEqual(sorted(c.address for c in self.store.candidates()), sorted([L1, L2, V1, V2, V3]))
        s = self.store.sightings(L1)
        self.assertEqual(sorted(x.coin for x in s), sorted([V1, V2]))        # two vaults -> two provenance rows
        self.assertEqual({x.source for x in s}, {"vault"})
        self.assertEqual(self.store.candidate(L2).status, "new")              # address lower-cased

    def test_vault_addresses_are_evaluable_vault_entities(self):
        import_vault_leaders(self.store, fetch=lambda: VAULTS, now_ms=1000)
        v = self.store.candidate(V1)
        self.assertEqual((v.status, v.screen_rule, sorted(v.role_set)), ("new", "", ["vault"]))
        self.assertEqual(self.store.sightings(V1)[0].source, "vault_address")  # provenance on the vault side too
        self.assertEqual(sorted(self.store.candidate(L1).role_set), ["vault_leader"])
        self.assertEqual({x.vault_address for x in self.store.vault_links(L1)}, {V1, V2})

    def test_reimport_is_idempotent_and_keeps_decisions(self):
        import_vault_leaders(self.store, fetch=lambda: VAULTS, now_ms=1000)
        from wallet_judge.discovery.pipeline import set_decision
        set_decision(self.store, L1, "watching", "interesting", now_ms=1500)
        import_vault_leaders(self.store, fetch=lambda: VAULTS, now_ms=1000 + 5 * 60_000)   # a later minute
        c = self.store.candidate(L1)
        self.assertEqual((c.decision, c.decision_note, c.first_seen_ms, c.last_seen_ms), ("watching", "interesting", 1000, 1000 + 5 * 60_000))
        self.assertEqual(len(self.store.sightings(L1)), 4)                     # a new minute bucket per import, nothing lost

    def test_limit_takes_largest_tvl_first(self):
        r = import_vault_leaders(self.store, fetch=lambda: VAULTS, limit=1, now_ms=1000)
        self.assertEqual(r["leaders"], 1)
        self.assertEqual(self.store.sightings(L1)[0].coin, V2)                 # Beta, tvl 900


class Manual(unittest.TestCase):
    def test_manual_entry_has_provenance_and_validates(self):
        store = Store(os.path.join(tempfile.mkdtemp(), "t.sqlite"))
        c = add_manual(store, L1.upper(), note="from a tweet", now_ms=5000)
        self.assertEqual((c.address, c.status), (L1, "new"))
        self.assertEqual(store.sightings(L1)[0].source, "manual")
        self.assertIn("from a tweet", store.sightings(L1)[0].detail)
        with self.assertRaises(ValueError):
            add_manual(store, "0x123")
