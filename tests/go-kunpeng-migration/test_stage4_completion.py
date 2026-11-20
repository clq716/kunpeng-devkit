import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[2] / "migration/source-migration/go-kunpeng-migration/scripts"
sys.path.insert(0, str(SCRIPTS))
import plan9_stage4 as stage
from plan9_regional import opportunities, eligibility_reviews
from plan9_runtime import provider_failure
from plan9_workspace import Workspace, WorkspaceError, ref, write_json


class CompletionTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        path = Path(root.name)
        subprocess.run(["git", "init", "-q", str(path / "project")], check=True)
        self.ws = Workspace(path, "project")
        self.tree = self.ws.index_tree(self.ws.repo)
        (path / "reports").mkdir()
        self.entry = {"entry": "Transform", "functions": ["scan"]}
        self.runtime = self.artifact("runtime", {"machine": "arm64"})
        self.handoff = self.artifact("handoff", {"functions": [
            {"id": "scan", "sve_regions": [{"region_id": "prefix"}]}]})
        self.plan = {"runtime_context": self.runtime, "sve_execution_version": 1, "functions": [],
                     "base_commit": "base", "handoff": self.handoff,
                     "tasks": [{"id": "job", "functions": ["scan"], "business_entries": [self.entry]}]}
        self.row = {"scope": "region", "isa": "sve", "function_id": "scan", "region_id": "prefix",
                    "status": "integrated", "business_entry": self.entry, "result_tree": self.tree,
                    "first_entry_receipt": self.artifact("first", {"consumed": 17}),
                    "production_dispatch": self.artifact("public", {"native": True}),
                    "comparison": self.artifact("ab", {"size": 17})}

    def artifact(self, name, value):
        path = self.ws.root / (name + ".json")
        write_json(path, value)
        return ref(self.ws, path)

    def snapshot(self, rows, generation="generated", jobs=()):
        with (patch("plan9_runtime.run_context", return_value=(self.runtime, {"target": {"unsupported_features": [], "features":["sve"]}})),
              patch.object(stage, "validate_attempts", return_value={"status": generation, "reviews": [], "jobs": list(jobs)}),
              patch.object(stage, "stage4_integration", return_value={
                  "status": "ready", "jobs": rows, "reviews": [], "errors": []})):
            return stage.collect(self.ws, self.handoff, self.plan)

    def test_generation_failure_and_missing_opportunity_cannot_close(self):
        (self.ws.root / "reports/timeline.log").write_text("PHASE_4_END|2026-11-19 19:23:48\n")
        with self.assertRaises(WorkspaceError):
            stage.certificate(self.ws, self.snapshot([], generation="generation_failed"), create=True)
        with self.assertRaisesRegex(WorkspaceError, "Stage 2 opportunity"):
            self.snapshot([{**self.row, "isa": "scalar"}])
        self.assertFalse((self.ws.root / "reports/stage4-completion").exists())

    def test_measurement_is_required_even_if_integration_returns_ready(self):
        with self.assertRaises((WorkspaceError, KeyError)):
            self.snapshot([{k: v for k, v in self.row.items() if k != "comparison"}])
        with self.assertRaisesRegex(WorkspaceError, "ordinary public-program"):
            self.snapshot([{k: v for k, v in self.row.items() if k != "production_dispatch"}])
        snapshot = self.snapshot([self.row])
        old = stage.certificate(self.ws, snapshot, create=True)
        self.assertEqual(old, stage.certificate(self.ws, snapshot, create=True))
        (self.ws.root / "ab.json").write_text(json.dumps({"size": 23}))
        with self.assertRaisesRegex(WorkspaceError, "digest"):
            self.snapshot([self.row])
        self.row["comparison"] = ref(self.ws, "ab.json")
        with self.assertRaisesRegex(WorkspaceError, "No Stage 4 completion"):
            stage.certificate(self.ws, self.snapshot([self.row]))

    def test_specialist_plan_cannot_close_using_a_result_from_another_contract(self):
        from plan9_stage41 import freeze_specialist

        specialist = freeze_specialist(self.ws)
        self.plan["sve_specialist"] = specialist
        for row in (self.row, {**self.row, "sve_specialist": self.handoff}):
            with self.subTest(row=row), self.assertRaisesRegex(WorkspaceError, "specialist"):
                self.snapshot([row])
        snapshot = self.snapshot([{**self.row, "sve_specialist": specialist}])
        self.assertEqual(snapshot["status"], "ready")
        self.assertEqual(snapshot["jobs"][0]["sve_specialist"], specialist)

    def test_historical_filtered_cfg_rechecked_before_integration(self):
        self.plan["handoff"] = self.artifact("truncated", {"cfg": self.artifact("graph", {}),
                                                       "indexed_read_version": 1, "cfg_status": "complete"})
        with patch.object(stage, "build_plan", side_effect=WorkspaceError("missing source CFG")) as verify:
            with self.assertRaisesRegex(WorkspaceError, "missing source CFG"):
                self.snapshot([self.row])
        verify.assert_called_once_with(self.ws, self.plan, allow_legacy=False)

    def test_historical_model_request_keeps_measured_candidate_open(self):
        attempt = self.artifact("old-model-receipt", {"model_request_schema": 2})
        job = {"status": "generated", "function_id": "scan", "region_id": "prefix",
               "candidate_id": "kernel", "receipt": attempt}
        with patch("plan9_sve_execution.require_measured_model_request",
                   side_effect=WorkspaceError("missing measured target in source request")) as verify:
            snapshot = self.snapshot([self.row], jobs=[job])
        verify.assert_called_once_with(self.ws, attempt, self.runtime)
        self.assertEqual(snapshot["reviews"][0]["next_action"], "regenerate_with_measured_runtime")
        self.assertEqual(snapshot["reviews"][0]["attempt"], attempt)
        with self.assertRaisesRegex(WorkspaceError, "outstanding"):
            stage.certificate(self.ws, snapshot, create=True)

    def test_measured_inner_cannot_close_a_lost_outer(self):
        original = json.loads((Path(__file__).parent / "v20/generation-failure.json").read_text())
        leaf = original["sve_region"]
        loop = {**original["loop"], "scope":"complete_loop"}
        self.plan["handoff"] = self.artifact("loops", {"build_context":{"features":["sve"]}, "functions":[{
            "id":"scan", "loop_candidates":[loop], "sve_regions":[leaf]}]})
        inner = {**self.row, "region_id":leaf["region_id"]}
        outer = {**self.row, "scope":"complete_loop", "region_id":loop["region_id"]}
        with self.assertRaisesRegex(WorkspaceError, "complete loop lacks"):
            self.snapshot([inner, {**outer, "isa":"scalar"}])
        self.assertEqual(self.snapshot([inner, outer])["status"], "ready")

    def test_actual_v20_parent_and_provider_event(self):
        failure = json.loads((Path(__file__).parent / "v20/generation-failure.json").read_text())
        source = {"id": failure["function_id"], "sve_regions": [failure["sve_region"]],
                  "loop_candidates": [failure["loop"]],
                  "context": {"features": failure["features_received"], "target_features_known": False}}
        outer = failure["loop"]["region_id"]
        self.assertEqual(failure["isa_requested"], "scalar")
        self.assertIn((outer, "target_features_unknown"),
                      {(r["region_id"], r["status"]) for r in eligibility_reviews(source)})
        source["context"].update(features=["asimd", "crc32", "sve"], target_features_known=True)
        actual = {(r["region_id"], r["isa"]) for r in opportunities(source)}
        self.assertIn((outer, "sve"), actual)
        self.assertIn((failure["sve_region"]["region_id"], "sve"), actual)
        log = self.ws.root / "model.stdout"
        log.write_text(json.dumps(failure["model_error"]) + "\n")
        self.assertIn("429", provider_failure(log))

    def test_baseline_copy_requires_a_commit_and_fresh_destination(self):
        repo = self.ws.repo
        (repo / "go.mod").write_text("module sample\n")
        self.ws.git("add", "go.mod")
        self.ws.git("-c", "user.name=Test", "-c", "user.email=t@example.invalid", "commit", "-qm", "baseline")
        self.ws.git("config", "core.autocrlf", "false")
        base = self.ws.git("rev-parse", "HEAD")
        args = [sys.executable, "-B", str(SCRIPTS / "plan9_baseline.py"), "--work-dir", self.ws.root,
                "--repo", repo, "checkout", "--output", "measurement", "--base"]
        for invalid in ("", "/"):
            self.assertNotEqual(subprocess.run(args + [invalid], capture_output=True).returncode, 0)
            self.assertFalse((self.ws.root / "measurement").exists())
        subprocess.run(args + [base], capture_output=True, check=True)
        self.assertEqual((self.ws.root / "measurement/go.mod").read_bytes(), (repo / "go.mod").read_bytes())
        self.assertNotEqual(subprocess.run(args + [base], capture_output=True).returncode, 0)


if __name__ == "__main__":
    unittest.main()
