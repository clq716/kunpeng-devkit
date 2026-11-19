"""Test native coverage scheduling, invalidation and interrupted-run recovery."""

import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from plan9_coverage import archive_run, load_cases, missing_plan
from plan9_workspace import WorkspaceError


class CoveragePlanTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.context = {"host": "target-a", "isa": "arm64+sve", "dispatch": "default", "toolchain": "pinned",
                        "vl_bytes": 32, "environment": {"GOMAXPROCS": "1"}}
        self.put("context", self.context)
        self.put("inventory", {"outcomes": ["f@4:branch", "f@4:fallthrough", "f@8:branch"]})
        for f in ("binary", "gdb.py", "input1", "input2"):
            (self.root / f).write_text("original " + f)
        self.spec = {"schema_version": 1, "binary": "binary", "inventory": "inventory", "context": "context",
                     "probes": ["gdb.py"], "trace_format": "project-driver", "cases": [
                         {"id": "small", "tests": ["TestBoundary"], "inputs": ["input1"],
                          "targets": ["f@4:branch", "f@4:fallthrough"]},
                         {"id": "large", "tests": ["TestBoundary"], "inputs": ["input2"],
                          "targets": ["f@4:fallthrough", "f@8:branch"]}]}
        self.manifest = self.put("plan.json", self.spec)
        self.store = self.root / "evidence"
        self.store.mkdir()

    def put(self, name, data):
        path = self.root / name
        path.write_text(json.dumps(data))
        return path

    def plan(self):
        return missing_plan(self.store, *load_cases(self.manifest))

    def observe(self, name, hits, **overrides):
        cases = load_cases(self.manifest)[1]
        logs = {"trace": "trace", "traced_tests": "traced", "native_recheck": "native"}
        (self.store / "trace").write_text("event log")
        for filename in ("traced", "native"):
            (self.store / filename).write_text('\n'.join(json.dumps(e) for e in [
                {"Test": "TestBoundary", "Action": "run"}, {"Test": "TestBoundary", "Action": "pass"},
                {"Action": "pass"}]))
        path = self.put("evidence/run", {"case": name, "case_key": cases[name]["case_key"],
                        "trace_complete": True, "inferior_exit": 0, "native_exit": 0,
                        "hits": hits, "attempted": cases[name]["targets"], **logs, **overrides})
        return archive_run(self.store, cases, path)

    def test_completed_shards_merge_while_only_missing_outcomes_are_scheduled(self):
        self.observe("small", ["f@4:branch"])
        plan = self.plan()
        self.assertEqual(["f@4:fallthrough", "f@8:branch"], plan["missing"])
        self.assertEqual(["large"], [c["case"] for c in plan["cases"]])
        self.assertEqual(plan["missing"], plan["cases"][0]["targets"])
        self.observe("large", plan["cases"][0]["targets"])
        plan = self.plan()
        self.assertEqual([], plan["cases"])
        self.assertEqual([], plan["missing"])
        self.assertEqual(2, len(plan["witnesses"]))

    def test_same_manifest_on_a_different_runtime_does_not_reuse_target_evidence(self):
        with patch("plan9_coverage.platform.machine", return_value="aarch64"), \
                patch("plan9_coverage.platform.system", return_value="Linux"):
            with patch("plan9_coverage.native_context", return_value=["boot-A", 32]):
                self.observe("small", ["f@4:branch"])
                self.assertNotIn("f@4:branch", self.plan()["missing"])
            with patch("plan9_coverage.native_context", return_value=["boot-B", 16]):
                self.assertIn("f@4:branch", self.plan()["missing"])

    def test_fully_attempted_case_cannot_hide_a_missing_outcome_or_schedule_an_identical_retry(self):
        self.observe("small", ["f@4:fallthrough"])
        self.observe("large", ["f@8:branch"])
        plan = self.plan()
        self.assertEqual([], plan["cases"])
        self.assertEqual(["f@4:branch"], plan["missing"])
        self.assertEqual(plan["missing"], plan["needs_new_case"])

        (self.root / "input1").write_text("new boundary input")
        self.assertEqual(["small"], [c["case"] for c in self.plan()["cases"]])
        self.assertEqual([], self.plan()["needs_new_case"])

    def test_changed_case_reopens_only_its_own_hits_and_scope_is_independent(self):
        self.observe("small", ["f@4:branch"])
        self.observe("large", ["f@4:fallthrough", "f@8:branch"])
        (self.root / "input1").write_text("different seed")
        self.assertEqual(["f@4:branch"], self.plan()["missing"])
        self.spec["cases"] = self.spec["cases"][1:]
        self.put("plan.json", self.spec)
        self.assertEqual(["f@4:branch"], self.plan()["missing"])
        self.assertEqual([], self.plan()["cases"])  # Unassigned gap still in the denominator.

    def test_changed_binary_probe_inventory_or_target_cannot_reuse(self):
        self.observe("small", ["f@4:branch"])
        for file in ("binary", "gdb.py", "inventory", "context"):
            path = self.root / file
            before = path.read_bytes()
            if file == "context":
                self.put(file, {**self.context, "vl_bytes": 64})
            else:
                path.write_bytes(before + b" ")
            with self.subTest(file=file):
                self.assertEqual([], self.plan()["witnesses"])
            path.write_bytes(before)
        self.assertEqual(1, len(self.plan()["witnesses"]))

    def test_incomplete_observations_and_shared_rerun_are_not_accepted(self):
        for fields in ({"trace_complete": False}, {"inferior_exit": 1}, {"native_exit": None},
                       {"native_recheck": "traced"}, {"case_key": "old"}, {"hits": ["other"]}):
            with self.subTest(fields=fields), self.assertRaises(WorkspaceError):
                self.observe("small", **{"hits": ["f@4:branch"], **fields})
        self.assertEqual([], self.plan()["witnesses"])

    def test_native_collector_requires_actual_source_and_expected_successor(self):
        del self.spec["trace_format"]
        self.put("plan.json", self.spec)
        _, cases = load_cases(self.manifest)
        case = cases["small"]
        with self.assertRaises(ValueError):
            self.observe("small", ["f@4:branch"])
        event = {"verified_step": True, "outcome": "f@4:branch", "from_pc": 0x10,
                 "observed_pc": 0x28, "target_pc": 0x28, "fallthrough_pc": 0x14, "side": "taken"}
        raw = {"format": "plan9-gdb-edges-v1", "case_key": case["case_key"], "trace_complete": True,
               "inferior_exit": 0, "events": [event], "attempted": case["targets"]}
        for bad in ({"verified_step": False}, {"observed_pc": 0x90}, {"target_pc": 0x14},
                    {"fallthrough_pc": 0x18}, {"outcome": "another"}, {"side": "fallthrough"}):
            with self.subTest(bad=bad), self.assertRaisesRegex(WorkspaceError, "no verified"):
                self.put("evidence/trace", {**raw, "events": [{**event, **bad}]})
                archive_run(self.store, cases, self.store / "run")
        self.put("evidence/trace", raw)
        archive_run(self.store, cases, self.store / "run")
        self.assertEqual(["f@4:fallthrough", "f@8:branch"], self.plan()["missing"])

    def test_skipped_native_test_or_missing_raw_trace_reopens_hit(self):
        self.observe("small", ["f@4:branch"])
        (self.store / "native").write_text('{"Action":"pass"}')
        plan = self.plan()
        self.assertTrue(plan["ignored"])
        self.assertIn("f@4:branch", plan["missing"])
        (self.store / "trace").unlink()
        self.assertFalse(self.plan()["witnesses"])
        cases = load_cases(self.manifest)[1]
        (self.store / "trace").write_text("trace")
        with self.assertRaisesRegex(WorkspaceError, "did not pass"):
            archive_run(self.store, cases, self.store / "run")


if __name__ == "__main__":
    unittest.main()
