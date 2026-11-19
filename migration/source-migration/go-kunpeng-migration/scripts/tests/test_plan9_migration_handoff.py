"""Test the Stage 4 handoff from one verified CFG analysis."""

import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from test_plan9_region_discovery import indexed_writer_body
from test_plan9_regions import AssemblyFixture, BLOCKS, prefix_body, write_json
from plan9_migration_handoff import build_handoff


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
                                              "functions_without_sve_candidates": 2, "required_sve_paths": 2})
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
        for identifier in (self.first, self.second):
            entry, = by_id[identifier]["sve_execution"]
            self.assertEqual(entry["function_id"], identifier)
            self.assertEqual(entry["template_id"], "prefix-sve")
            self.assertEqual(entry["generation_route"], "candidate")
            self.assertEqual(entry["region_id"], by_id[identifier]["sve_candidates"][0]["representative_region_id"])
        self.assertEqual(by_id[self.adjusted]["sve_execution"], [])
        self.assertEqual(by_id[self.unrecognized]["sve_execution"], [])
        self.assertEqual(by_id[self.unrecognized]["missing"], [{"code": "no_region_discovered"}])
        self.assertIn("incomplete_proof", {reason["code"] for region in by_id[self.adjusted]["region_review"]
                                            for reason in region["reasons"]})

        saved = write_json(self.root / "analysis.json", analysis)
        self.assertEqual(self.read_output([*self.project_handoff, str(saved)]), handoff)
        selected = self.read_output([*self.project_handoff, str(saved), "--function", self.second, "--brief"])
        self.assertEqual(selected["kernel_representatives"][0]["source_function"], self.second)
        self.assertEqual(selected["summary"]["scanned_functions"], 1)
        self.assertEqual(selected["functions"][0]["sve_candidates"][0]["chunk_widths"], [1])
        self.assertEqual(selected["functions"][0]["sve_execution"], by_id[self.second]["sve_execution"])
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
        entry, = handoff["functions"][0]["sve_execution"]
        self.assertEqual(entry["next_action"], "prepare_target_and_generate")
        self.assertEqual(entry["region_id"], region["region_id"])
        self.assertEqual(set(entry["prerequisites"]), set(reason["prerequisites"]))

    def test_detected_gather_without_a_template_is_work_and_unreachable_gather_is_not(self):
        fixture = AssemblyFixture(self.root, "writer_amd64.s")

        def gather_body(gather, *, reachable=True):
            return tuple((label, instructions.replace("VPGATHERDD (AX)(Z2*4), K0, Z3", gather))
                         for label, instructions in indexed_writer_body(reachable=reachable))

        gather = "VPGATHERQQ (AX)(Z2*8), K1, Z3"
        detected = fixture.add_function("·writer(SB)", 0, gather_body(gather))["id"]
        uncalled = fixture.add_function("·uncalled(SB)", 0, gather_body(gather, reachable=False))["id"]
        pending = fixture.add_function("·pending(SB)", 0, gather_body("VPGATHERDD (AX)(Z2*4), K1, Z3"))["id"]
        cfg = write_json(self.root / "writer.json", fixture.write())
        analysis = self.read_output([*self.analyze[:4], "--cfg", str(cfg), "--project-root", str(self.root),
                                     "--go-version", "1.16.15", "--features", "sve"])
        by_id = {item["function_id"]: item for item in analysis["stage4_handoff"]["functions"]}
        record, = by_id[detected]["sve_execution"]
        self.assertEqual(record["region_id"], "indexed-lookup-and-ordered-writer:b001")
        self.assertIsNone(record["template_id"])
        self.assertEqual(record["generation_route"], "compose")
        self.assertEqual(record["next_action"], "model_generate")
        self.assertIn("VPGATHERQQ", {item["op"] for item in record["evidence"]})
        self.assertEqual(by_id[detected]["sve_candidates"], [])
        self.assertEqual(by_id[uncalled]["sve_execution"], [])
        entry, = by_id[pending]["sve_execution"]
        self.assertEqual(entry["generation_route"], "compose")
        self.assertEqual(entry["template_id"], "u32-indexed-lookup-sve")
        self.assertEqual(entry["next_action"], "review_host_and_generate")
        self.assertIn("ordered-writer", {item["code"] for item in entry["host_blockers"]})

    def test_stable_representative_keeps_all_source_region_obligations(self):
        analysis = self.read_output([*self.analyze, "--function", self.first, "--go-version", "1.16.15",
                                     "--features", "asimd", "sve"])
        first, = analysis["regions"]
        match = first["kernel_match"]
        other_id = "bounded-first-difference:b099"
        other = {**first, "kernel_match": {**match, "region_id": other_id},
                 "evidence": [{**item, "line": item["line"] + 100} for item in first["evidence"]]}
        function = {"id": self.first, "file": "compare_amd64.s", "goarch": "amd64"}
        for regions in ([first, other], [other, first]):
            with self.subTest(order=[item["kernel_match"]["region_id"] for item in regions]):
                handoff = build_handoff({}, [function], regions, {"prefix-sve"}, features={"sve"}, version="1.16.15")
                representative, = handoff["kernel_representatives"]
                self.assertEqual(representative["region_id"], match["region_id"])
                execution = {item["region_id"] for item in handoff["functions"][0]["sve_execution"]}
                self.assertEqual(execution, {match["region_id"], other_id})


if __name__ == "__main__":
    unittest.main()
