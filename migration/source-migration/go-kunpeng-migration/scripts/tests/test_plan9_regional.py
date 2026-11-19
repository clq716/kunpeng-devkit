"""Exercise independent regional disposition and the managed delivery boundary."""

import hashlib
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))
sys.dont_write_bytecode = True

from plan9_patch_gate import prepare, publish
from plan9_regional import check_plan, delivery_review, worklist
from plan9_resources import catalog_identity, render_summary
from plan9_tasks import activate_plan, build_plan
from plan9_workspace import Workspace, WorkspaceError, read_json, ref, write_json


SOURCE = "TEXT ·scan(SB), NOSPLIT, $0-8\n\tMOVQ $1, ret+0(FP)\n\tRET\n"
SOURCE_ID = "amd64:scan_amd64.s:·scan(SB)"
REGION = {"function_id": SOURCE_ID, "region_id": "prefix-loop", "template_id": "prefix-sve", "entry": "scan"}
OCCURRENCE = {"region_id": REGION["region_id"], "blocks": ["loop"],
              "host_status": "pending", "host_blockers": ["read_bounds"]}


class RegionalReviewTest(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory(prefix="plan9-regional-review-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        repo = self.root / "project"
        repo.mkdir()
        subprocess.run(["git", "init", "-q", repo], check=True)
        self.ws = Workspace(self.root, repo)
        self.ws.git("config", "core.autocrlf", "false")
        self.ws.git("config", "user.name", "Plan 9 test")
        self.ws.git("config", "user.email", "plan9@example.invalid")
        (repo / "scan_amd64.s").write_text(SOURCE, encoding="utf-8")
        self.ws.git("add", "-A")
        self.ws.git("commit", "-qm", "base")
        self.base = self.ws.git("rev-parse", "HEAD")
        self.context = {"go": sys.executable, "goos": "linux", "goarches": ["amd64", "arm64"],
                        "tags": [], "evidence": "Isolated unit-test target"}
        routes = self.save("routes.json", {"schema_version": 1, "files": [
            {"path": "scan_amd64.s", "route": "plan9", "evidence": "Go TEXT syntax"},
        ]})
        self.scan = {"source_routes": routes, "files": {"scan_amd64.s": {
            "oid": self.ws.git("rev-parse", f"{self.base}:scan_amd64.s"), "route": "plan9"}}}
        scan = self.save("scan.json", self.scan)
        handoff = self.save("handoff.json", {
            "schema_version": 1, "cfg_status": "unavailable", "source_routes": routes,
            "build_context": self.context,
            "functions": [{"id": SOURCE_ID, "goarch": "amd64", "file": "scan_amd64.s",
                           "symbol": "·scan(SB)", "source_sha256": hashlib.sha256(SOURCE.encode()).hexdigest()}],
        })
        # The routed scan is a fixture. The real task and delivery checks run on its Git objects.
        verifier = patch("plan9_tasks.validate_routed_scan", return_value=self.scan)
        verifier.start()
        self.addCleanup(verifier.stop)
        self.plan = build_plan(self.ws, {
            "schema_version": 2, "regional_review_version": 1, "base_commit": self.base,
            "scan": scan, "handoff": handoff, "build_context": self.context,
            "scope_review": "Reviewed the fixture source", "tasks": [
                {"id": "scan", "functions": [SOURCE_ID], "write_paths": ["scan_arm64.s", "scan_arm64.go"]},
            ],
        })
        self.plan_ref = self.save("asm_graph/task-plan.json", self.plan)
        automatic = {"stage4_handoff": {"functions": [{
            "function_id": SOURCE_ID,
            "sve_candidates": [{"family": "bounded-first-difference", "template_id": "prefix-sve",
                                "representative_region_id": "prefix-loop", "occurrences": [OCCURRENCE]}],
        }]}}
        self.observation = {"id": SOURCE_ID, "automatic_regions": automatic}
        self.inspection = self.save("inspect.json", {
            "schema_version": 1, "base_commit": self.base, "task_plan": self.plan_ref, "task_id": "scan",
            "catalog": catalog_identity(), "functions": [self.observation],
        })
        self.review = {"function_id": SOURCE_ID, "inspection": self.inspection, "regions": []}
        self.excluded = {"status": "unverified", "reason": "Await the same-entry comparison"}
        self.identity = {"region_id": "prefix-loop", "template_id": "prefix-sve", "candidate_id": "local", "revision": 1}

    def save(self, path, data):
        file = self.root / path
        file.parent.mkdir(parents=True, exist_ok=True)
        write_json(file, data)
        return ref(self.ws, file)

    def review_regions(self, items=(), *, archive=None, row=None, excluded=None, resource=None):
        selection = {"vector_reviews": [{**self.review, "regions": list(items)}]}
        rows = {("local", 1): (resource, archive, row, excluded)} if resource is not None else {}
        return delivery_review(self.ws, selection, self.plan_ref, self.plan, [self.plan_ref], {SOURCE_ID}, rows, [])

    def test_initial_exclusion_and_legacy_replan_preserve_stage_two_discovery(self):
        handoff = read_json(self.root / self.plan["handoff"]["path"])
        source, = handoff["functions"]
        source["sve_regions"] = [{"region_id": "scan", "function_id": SOURCE_ID, "source_lines": [2],
                                  "evidence": "A bounded source direction in the fixture"}]
        updated = self.save("vector-handoff.json", handoff)
        original_spec = {**self.plan, "handoff": updated, "tasks": [
            {"id": "dispatch", "functions": [], "write_paths": ["dispatch_arm64.go"]}],
            "excluded": [{"function": SOURCE_ID, "reason": "Scalar version already works", "decision_id": "scope-1"}]}
        active_file = self.root / self.plan_ref["path"]
        active_file.unlink()
        for full_assembly in (False, True):
            with self.assertRaisesRegex(WorkspaceError, "detected SVE regions scheduled"):
                activate_plan(self.ws, {**original_spec, "full_assembly": full_assembly})
            self.assertFalse(active_file.exists())
        legacy = build_plan(self.ws, original_spec)
        legacy_ref = self.save(self.plan_ref["path"], legacy)
        blocked, = delivery_review(self.ws, {}, legacy_ref, legacy, [legacy_ref], set(), {}, [])
        self.assertEqual((blocked["function_id"], blocked["next_action"]), (SOURCE_ID, "schedule"))
        with self.assertRaisesRegex(WorkspaceError, "Retain detected SVE"):
            activate_plan(self.ws, {**self.plan, "parent_plan": legacy_ref})
        fixed, planned = activate_plan(self.ws, {**self.plan, "handoff": updated, "parent_plan": legacy_ref})
        self.assertEqual(planned["functions"][0]["sve_regions"][0]["region_id"], "scan")
        self.assertNotEqual(fixed, legacy_ref)
        source["sve_regions"][0]["source_lines"] = [3]
        moved = self.save("moved-handoff.json", handoff)
        with self.assertRaisesRegex(WorkspaceError, "Retain detected SVE"):
            activate_plan(self.ws, {**self.plan, "handoff": moved, "parent_plan": fixed})

    def test_prepare_leaves_omitted_local_candidate_at_stage_four(self):
        selection = {
            "schema_version": 1, "base_commit": self.base, "paths": [], "candidates": [],
            "excluded": [], "common": [],
            "function_dispositions": [
                {"function_id": SOURCE_ID, "status": "retained", "reason": "Retain the original route"},
            ],
            "required_checks": [{"id": kind, "kind": kind} for kind in ("amd64_build", "arm64_build")],
            "vector_reviews": [self.review],
        }
        plan_ref = self.save("selection.json", selection)
        prepared = prepare(self.ws, SimpleNamespace(selection=self.root / plan_ref["path"], output="delivery",
                                                    require_resources=True))
        proposal = read_json(self.root / "delivery.proposal.json")
        regional, = proposal["resource_usage"]["regional_sve"]
        self.assertEqual((regional["status"], regional["next_stage"]), ("not_generated", 4))
        self.assertEqual(proposal["completion"], "partial")
        self.assertEqual(prepared["pending_sve"], [regional])
        verification = self.save("scalar-results.json", {"status": "passed"})
        with self.assertRaisesRegex(WorkspaceError, "prefix-loop .Stage 4"):
            publish(self.ws, SimpleNamespace(proposal=prepared["proposal"]["path"], verification=verification["path"],
                                             require_resources=True))
        self.assertFalse((self.root / "reports/migration.patch").exists())
        self.assertIn("未生成", render_summary(proposal["resource_usage"]))
        plan = worklist(self.ws, "inspect.json")
        region, = plan["functions"][0]["candidates"]
        self.assertEqual(region["template_id"], "prefix-sve")
        self.assertEqual(region["host_blockers"], ["read_bounds"])

    def test_static_explanation_cannot_close_detected_path(self):
        evidence = self.save("scalar.json", {"scalar": "fast", "toolchain": "needs WORD"})
        static = {**self.identity, "status": "not_applicable", "reason": "Scalar already fast", "evidence": evidence}
        with self.assertRaisesRegex(WorkspaceError, "requires generation and testing"):
            self.review_regions([static])
        with self.assertRaisesRegex(WorkspaceError, "requires generation and testing"):
            self.review_regions([{**static, "template_id": None}])

    def test_model_candidate_can_test_same_region_when_template_cannot_be_adopted(self):
        region = {key: value for key, value in REGION.items() if key != "template_id"}
        functions = [{"id": SOURCE_ID, "resources": {"blocks": []}}]
        self.assertEqual(check_plan({"regional_sve": region}, functions, {"mode": "compose"},
                                    {SOURCE_ID: self.observation}), region)
        archive = {"result_tree": self.ws.commit_tree(self.base)}
        row = {"function_id": SOURCE_ID, "candidate_id": "local", "revision": 1, "entries": [
            {"function_id": SOURCE_ID, "target": {"symbol": "scan"}, "dispatch_tests": ["TestScan"]}]}
        evidence = self.save("model-bench.json", {})
        with patch("plan9_verify.validate_regional_measurement") as verify:
            result, = self.review_regions([{**self.identity, "template_id": None}], row=row, archive=archive,
                                          resource={"regional_sve": region}, excluded={"status": "tested_not_selected",
                                          "reason": "Observed regression", "evidence": evidence})
        verify.assert_called_once()
        self.assertEqual(result["status"], "tested_not_selected")

    def test_whole_result_cannot_dispose_of_the_local_region(self):
        with self.assertRaisesRegex(WorkspaceError, "sealed candidate revision"):
            # An unrelated whole-function revision cannot appear in the regional candidate ledger.
            self.review_regions([self.identity])

    def test_seal_regional_plan_only_for_exact_source_and_region(self):
        route = {"mode": "candidate", "source_function": SOURCE_ID, "region": "prefix-loop"}
        functions = [{"id": SOURCE_ID, "resources": {"blocks": [
            {"id": "prefix-sve", "status": "use", "region_id": "prefix-loop"},
        ]}}]
        spec = {"regional_sve": REGION}
        observations = {SOURCE_ID: self.observation}
        self.assertEqual(check_plan(spec, functions, route, observations), REGION)
        with self.assertRaisesRegex(WorkspaceError, "different regions"):
            check_plan(spec, functions, {**route, "region": "different"}, observations)
        with self.assertRaisesRegex(WorkspaceError, "whole-function"):
            check_plan(spec, functions, {"mode": "instantiate"}, observations)

    def test_unmeasured_and_measured_dispositions_have_distinct_evidence(self):
        row = {"function_id": SOURCE_ID, "candidate_id": "local", "revision": 1,
               "entries": [{"function_id": SOURCE_ID, "target": {"symbol": "scan"}, "dispatch_tests": ["TestScan"]}]}
        resource = {"regional_sve": REGION}
        archive = {"result_tree": self.ws.commit_tree(self.base)}
        result, = self.review_regions([self.identity], archive=archive, row=row,
                                      excluded=self.excluded, resource=resource)
        self.assertEqual((result["status"], result["next_stage"]), ("unmeasured", 5))
        measured = {**self.excluded, "status": "tested_not_selected"}
        with self.assertRaisesRegex(WorkspaceError, "requires same-entry comparison"):
            self.review_regions([self.identity], archive=archive, row=row, excluded=measured, resource=resource)
        evidence = self.save("comparison.json", {"synthetic": True})
        with patch("plan9_verify.validate_regional_measurement", return_value={}) as verify:
            result, = self.review_regions([self.identity], archive=archive, row=row,
                                          excluded={**measured, "evidence": evidence}, resource=resource)
        verify.assert_called_once_with(self.ws, evidence, archive, {**REGION, "integration": row["entries"][0]})
        self.assertEqual(result["status"], "tested_not_selected")
        self.assertNotIn("next_stage", result)


if __name__ == "__main__":
    unittest.main()
