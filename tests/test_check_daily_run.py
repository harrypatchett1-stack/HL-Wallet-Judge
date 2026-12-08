"""scripts/check_daily_run.py: read-only post-run assessment of the daily job and fill coverage."""
import importlib.util
import json
import os
import tempfile
import unittest

from wallet_judge.models import Coverage
from wallet_judge.store import Store

A = "0x" + "a" * 40
B = "0x" + "b" * 40
NOW = 1_796_700_000_000

spec = importlib.util.spec_from_file_location("check_daily_run", os.path.join(os.path.dirname(__file__), "..", "scripts", "check_daily_run.py"))
cdr = importlib.util.module_from_spec(spec); spec.loader.exec_module(cdr)


class Assess(unittest.TestCase):
    def test_counts_runs_coverage_states_and_writes_nothing(self):
        path = os.path.join(tempfile.mkdtemp(), "t.sqlite"); s = Store(path)
        s.add_wallet(A, now_ms=NOW); s.add_wallet(B, now_ms=NOW)
        s.put_coverage(Coverage(A, "fills", 1, 2, 10, False, [], "complete", covered=[[0, NOW]], gaps=[], coverage_complete=True,
                                last_pass={"status": "complete", "pages": 3}), NOW)
        s.put_coverage(Coverage(B, "fills", 1, 2, 10, True, [], "truncated"), NOW - 10)                     # legacy row: not tracked
        s.add_fill_interval(A, 0, NOW)
        s.put_run("d1-light", "equity_light", NOW, NOW + 60_000, 2, 0, 84.0, 0, False, {"snapshots": 2})
        s.put_run("d1-full", "ingest_full", NOW, NOW + 900_000, 1, 1, 12_000.0, 3, False,
                  {"planned": [A], "deferred": [B], "continuity": [], "runtime_s": 880.0, "peak_rss_mb": 410.5, "failures": {B: "429"}})
        s.put_run("p1", "pipeline", NOW + 1, NOW + 2, 3, 0, 34_000.0, 10, True, {"tier2_by_group": {"wallets": 3, "vaults": 0}, "cap_hit": ["tier2_wallets"], "runtime_s": 2000})
        s.put_run("p2", "pipeline", NOW + 5, NOW + 6, 1, 0, 100.0, 0, False, {"status": "running", "tier2": 1})
        before = s.db.execute("SELECT COUNT(*) FROM run_log").fetchone()[0]
        r = cdr.assess(path, NOW - 1, log_path="/nonexistent")
        kinds = {x["kind"]: x for x in r["runs"] if not (x["kind"] == "pipeline" and x["status"] == "running")}   # p2 checked below
        self.assertEqual(kinds["equity_light"]["api_weight"], 84.0); self.assertEqual(kinds["ingest_full"]["peak_rss_mb"], 410.5)
        statuses = {x["kind"] + "@" + x["started"]: x["status"] for x in r["runs"]}
        self.assertIn("running", statuses.values()); self.assertIn("complete", statuses.values())             # incomplete runs are distinguishable
        self.assertEqual(kinds["ingest_full"]["fail_detail"], {B: "429"}); self.assertEqual(kinds["pipeline"]["tier2_by_group"], {"wallets": 3, "vaults": 0})
        self.assertEqual(r["refreshed"], [A])
        c = r["coverage"]; self.assertEqual((c["complete"], c["incomplete"], c["not_tracked"]), (1, 0, 1))
        done = next(w for w in c["per_wallet"] if w["state"] == "complete")
        self.assertEqual(done["intervals"], 1); self.assertEqual(done["from"], "oldest available (0)")   # start 0 is a value, not "missing"
        self.assertEqual(s.db.execute("SELECT COUNT(*) FROM run_log").fetchone()[0], before)                   # read-only
        self.assertEqual(cdr.main(["--db", path, "--since", "2026-12-08T00:00", "--json"]), 0)


if __name__ == "__main__":
    unittest.main()
