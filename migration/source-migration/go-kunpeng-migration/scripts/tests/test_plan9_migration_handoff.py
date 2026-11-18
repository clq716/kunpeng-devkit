"""Test the Stage 4 handoff from one verified CFG analysis."""

import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from test_plan9_regions import AssemblyFixture, BLOCKS, prefix_body, write_json


class MigrationHandoffTest(unittest.TestCase):
    def setUp(self):
        workspace = TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.root = Path(workspace.name)
        fixture = AssemblyFixture(self.root, "compare_amd64.s")
        self.first = fixture.add_function("·first(SB)", 32, prefix_body(False))["id"]
        self.second = fixture.add_function("·second(SB)", 32, prefix_body(True))["id"]
        self.adjusted = fixture.add_function("·adjusted(SB)", 32, prefix_body(True, one_based=True))["id"]
        self.unrecognized = fixture.add_function("·empty(SB)", 0, ((None, "RET"),))["id"]
        cfg = write_json(self.root / "cfg.json", fixture.write())
        self.analyze = [sys.executable, "-B", str(BLOCKS), "analyze", "--cfg", str(cfg), "--project-root", str(self.root)]
        self.project_handoff = [sys.executable, "-B", str(BLOCKS.with_name("plan9_migration_handoff.py")), "--analysis"]

    def read_output(self, arguments):
        result = subprocess.run(arguments, check=True, capture_output=True, text=True)
        return json.loads(result.stdout)

    def test_project_report_reuses_a_kernel_without_erasing_function_evidence(self):
        analysis = self.read_output([*self.analyze, "--go-version", "1.16.15", "--features", "asimd", "sve"])
        handoff = analysis["stage4_handoff"]
        self.assertEqual(handoff["summary"], {"scanned_functions": 4, "functions_with_sve_candidates": 2,
                                              "candidate_regions": 2, "candidate_kernels": 1,
                                              "functions_without_sve_candidates": 2})
        representative, = handoff["kernel_representatives"]
        self.assertEqual(representative["template_id"], "prefix-sve")
        self.assertEqual(representative["function_count"], 2)
        by_id = {item["function_id"]: item for item in handoff["functions"]}
        queue, = by_id[self.first]["sve_candidates"]
        proof, = queue["occurrences"]
        self.assertTrue(proof["blocks"])
        self.assertTrue(proof["evidence"])
        self.assertTrue(proof["host_blockers"])
        self.assertEqual(proof["chunk"]["bytes"], 1)
        self.assertEqual(proof["host_status"], "pending")
        self.assertEqual(by_id[self.unrecognized]["missing"], [{"code": "no_region_discovered"}])
        self.assertIn("incomplete_proof", {reason["code"] for region in by_id[self.adjusted]["region_review"]
                                            for reason in region["reasons"]})

        saved = write_json(self.root / "analysis.json", analysis)
        self.assertEqual(self.read_output([*self.project_handoff, str(saved)]), handoff)
        selected = self.read_output([*self.project_handoff, str(saved), "--function", self.second, "--brief"])
        self.assertEqual(selected["kernel_representatives"][0]["source_function"], self.second)
        self.assertEqual(selected["summary"]["scanned_functions"], 1)
        self.assertEqual(selected["functions"][0]["sve_candidates"][0]["chunk_widths"], [1])
        invalid = subprocess.run([*self.project_handoff, str(saved), "--function", "absent"],
                                 capture_output=True, text=True)
        self.assertEqual(invalid.returncode, 2)
        self.assertIn("Functions outside the saved analysis", invalid.stderr)

    def test_preserves_matcher_reasons_when_target_sve_is_unknown(self):
        analysis = self.read_output([*self.analyze, "--function", self.first])
        handoff = analysis["stage4_handoff"]
        self.assertEqual(analysis["summary"]["matched_kernel_regions"], 1)
        self.assertEqual(handoff["summary"]["candidate_regions"], 0)
        self.assertIsNone(handoff["target"]["features"])
        region, = handoff["functions"][0]["region_review"]
        reason, = region["reasons"]
        self.assertEqual(reason["status"], "pending")
        self.assertEqual(set(reason["prerequisites"]), {"target_features_unknown", "project_go_version_unknown"})


if __name__ == "__main__":
    unittest.main()
