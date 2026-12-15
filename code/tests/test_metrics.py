"""Unit tests for the deterministic layer (no API calls).

    python -m unittest discover -s code/tests
"""
import csv
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent.data import DATASET, Dataset, read_requests  # noqa: E402
from agent.metrics import check_allocations, pair_metrics  # noqa: E402
from agent.plan import safe_eval  # noqa: E402

DS = Dataset()
SAMPLES = {r["case_id"]: r for r in read_requests(DATASET / "sample_marketing_requests.csv")}
with open(DATASET / "sample_output.csv", encoding="utf-8", newline="") as f:
    WORKED = {r["case_id"]: r for r in csv.DictReader(f)}


class TestMetrics(unittest.TestCase):
    def test_case_01_numbers(self):
        m = {(x["ad_id"], x["scope_id"]): x for x in pair_metrics(DS.bundle(SAMPLES["case_01"]))}
        self.assertEqual(m[("ad_13", "scope_110")]["primary"]["value"], 6.0)
        self.assertEqual(m[("ad_13", "scope_110")]["secondary"]["value"], 12.0)
        self.assertFalse(m[("ad_13", "scope_110")]["secondary"]["meets_limit"])
        self.assertEqual(m[("ad_13", "scope_29")]["secondary"]["value"], 3.33)
        # Reported 06-05 but settling 06-08: pending at the 06-05 cutoff.
        self.assertEqual(m[("ad_12", "scope_29")]["secondary"]["status"], "pending")
        self.assertIsNone(m[("ad_12", "scope_29")]["secondary"]["meets_limit"])

    def test_no_report_after_cutoff(self):
        for req in list(SAMPLES.values()):
            b = DS.bundle(req)
            for d in b["deliveries"]:
                for r in d["outcome_reports"] + d["secondary_reports"]:
                    self.assertLessEqual(r["reported_on"], req["as_of"])
            for lim in b["limits"]:
                self.assertLessEqual(lim["reported_on"], req["as_of"])

    def test_all_worked_metrics_recompute(self):
        for cid, row in WORKED.items():
            m = {(x["ad_id"], x["scope_id"]): x for x in pair_metrics(DS.bundle(SAMPLES[cid]))}
            for d in json.loads(row["decision_metrics_json"]):
                got = m[(d["ad_variant_id"], d["scope"]["scope_id"])]
                self.assertAlmostEqual(got["primary"]["value"], d["primary"]["value"], delta=0.011, msg=cid)
                self.assertEqual(got["secondary"]["value"], d["secondary"]["value"], msg=cid)
                self.assertEqual(got["secondary"]["meets_limit"], d["secondary"]["meets_limit"], msg=cid)

    def test_worked_allocations_pass_checker(self):
        for cid, row in WORKED.items():
            al = [{"ad_id": a["ad_variant_id"], "scope_id": a["scope"]["scope_id"], "amount_usd": a["allocation_usd"]}
                  for a in json.loads(row["allocations_json"])]
            res = check_allocations(DS.bundle(SAMPLES[cid]), al)
            self.assertTrue(res["ok"], f"{cid}: {res['errors']}")
            self.assertAlmostEqual(res["unallocated_usd"], float(row["unallocated_budget_usd"]), delta=0.01)

    def test_checker_rejects_violations(self):
        b = DS.bundle(SAMPLES["case_01"])
        res = check_allocations(b, [{"ad_id": "ad_12", "scope_id": "scope_110", "amount_usd": 60}])
        self.assertFalse(res["ok"])  # ad-limit_01 caps ad_12 in scope_110 at $55
        res = check_allocations(b, [{"ad_id": "ad_13", "scope_id": "scope_29", "amount_usd": 200}])
        self.assertFalse(res["ok"])  # over scope cap and budget

    def test_safe_eval(self):
        self.assertEqual(safe_eval("round(3/25*100, 2)"), 12.0)
        with self.assertRaises(Exception):
            safe_eval("__import__('os')")


if __name__ == "__main__":
    unittest.main()
