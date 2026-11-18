"""Per-function ARM64 assembly delivery checks against isolated Git trees."""

import hashlib
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.dont_write_bytecode = True

from plan9_resources import delivery_resources, full_assembly_report
from plan9_tasks import activate_plan, check_full_assembly_revision
from plan9_workspace import Workspace, WorkspaceError, ref, write_json


SOURCE = (
    "TEXT ·scan(SB), NOSPLIT, $0-8\n"
    "\tCRC32L AX, BX\n"
    "\tMOVL BX, ret+0(FP)\n"
    "\tRET\n\n"
    "TEXT ·scanAlias(SB), NOSPLIT, $0-8\n"
    "\tCRC32L AX, BX\n"
    "\tMOVL BX, ret+0(FP)\n"
    "\tRET\n"
)
CORE = (
    "TEXT ·scanCore(SB), NOSPLIT, $0-8\n"
    "\tCRC32CW R0, R1\n"
    "\tMOVW R1, ret+0(FP)\n"
    "\tRET\n"
)
SCAN_ID = "amd64:scan_amd64.s:·scan(SB)"
ALIAS_ID = "amd64:scan_amd64.s:·scanAlias(SB)"
SCAN_LINES = [2, 3, 4]
ALIAS_LINES = [7, 8, 9]


class FullAssemblyTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="plan9-full-assembly-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.repo = self.root / "project"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q", self.repo], check=True)
        self.workspace = Workspace(self.root, self.repo)
        self.workspace.git("config", "core.autocrlf", "false")
        self.workspace.git("config", "user.name", "Plan 9 test")
        self.workspace.git("config", "user.email", "plan9@example.invalid")
        (self.repo / "scan_amd64.s").write_text(SOURCE, encoding="utf-8")
        self.workspace.git("add", "-A")
        self.workspace.git("commit", "-qm", "base")
        self.base = self.workspace.git("rev-parse", "HEAD")
        self.plan = {
            "base_commit": self.base,
            "full_assembly": True,
            "tasks": [{"functions": [SCAN_ID, ALIAS_ID]}],
            "functions": [
                {"id": SCAN_ID, "goarch": "amd64", "file": "scan_amd64.s", "symbol": "·scan(SB)"},
                {"id": ALIAS_ID, "goarch": "amd64", "file": "scan_amd64.s", "symbol": "·scanAlias(SB)"},
            ],
        }

    def stage(self, path=None, source=None):
        if path is not None:
            (self.repo / path).write_text(source, encoding="utf-8")
        self.workspace.git("add", "-A")
        return self.workspace.git("write-tree")

    def location(self, path, first, last, symbol=None):
        lines = (self.repo / path).read_text(encoding="utf-8").splitlines()
        digest = hashlib.sha256("\n".join(lines[first - 1:last]).encode()).hexdigest()
        target = {"file": path, "first_line": first, "last_line": last, "sha256": digest}
        if symbol:
            target["symbol"] = symbol
        return target

    def row(self, function_id=SCAN_ID, gaps=(), actual_use=(), templates=(), status="selected"):
        return {
            "function_id": function_id,
            "status": status,
            "resources": {"templates": list(templates)},
            "actual_use": list(actual_use),
            "planned_gaps": [{"source_lines": lines} for lines, _ in gaps],
            "model_work": [{"index": index, "target": target} for index, (_, target) in enumerate(gaps)],
        }

    def coverage(self, tree, *rows):
        return {row["function_id"]: row for row in full_assembly_report(
            self.workspace, self.plan, {SCAN_ID, ALIAS_ID}, rows, tree,
        )}

    def test_model_supplies_all_source_lines_and_both_entries_share_native_core(self):
        tree = self.stage("scan_arm64.s", CORE)
        target = self.location("scan_arm64.s", 2, 4, "·scanCore(SB)")
        rows = self.coverage(tree, self.row(gaps=[(SCAN_LINES, target)]),
                             self.row(ALIAS_ID, gaps=[(ALIAS_LINES, target)]))
        for identifier in (SCAN_ID, ALIAS_ID):
            self.assertEqual(rows[identifier]["status"], "complete")
            self.assertEqual(rows[identifier]["uncovered_source_lines"], [])
            self.assertEqual(rows[identifier]["targets"], [{"file": "scan_arm64.s", "symbol": "·scanCore(SB)"}])

    def test_only_a_local_mapping_and_go_loop_leave_uncovered_source_lines(self):
        self.stage("scan_arm64.s", CORE)
        tree = self.stage("scan_arm64.go", "package scan\nfunc scan() { goCore() }\n")
        native = self.location("scan_arm64.s", 2, 2, "·scanCore(SB)")
        wrapper = self.location("scan_arm64.go", 2, 2)
        rows = self.coverage(tree, self.row(
            gaps=[([3, 4], wrapper)],
            actual_use=[{"category": "mappings", "source_lines": [2], "target": native}],
        ), self.row(ALIAS_ID, gaps=[(ALIAS_LINES, wrapper)]))
        self.assertEqual(rows[SCAN_ID]["status"], "partial")
        self.assertEqual(rows[SCAN_ID]["uncovered_source_lines"], [3, 4])
        self.assertEqual(rows[ALIAS_ID]["status"], "partial")
        self.assertEqual(rows[ALIAS_ID]["uncovered_source_lines"], ALIAS_LINES)
        self.assertEqual(rows[ALIAS_ID]["targets"], [])

    def test_forwarding_stub_cannot_claim_the_source_body(self):
        for body in ("\tRET\n", "\tJMP ·goCore(SB)\n", "\tBL ·goCore(SB)\n\tRET\n"):
            with self.subTest(body=body):
                tree = self.stage("scan_arm64.s", CORE.splitlines(keepends=True)[0] + body)
                target = self.location("scan_arm64.s", 2, 1 + len(body.splitlines()), "·scanCore(SB)")
                report = self.coverage(tree, self.row(gaps=[(SCAN_LINES, target)]))[SCAN_ID]
                self.assertEqual(report["status"], "partial")
                self.assertTrue(report["forwarding_only"])

    def test_complete_cfg_does_not_require_migrating_unreachable_instructions(self):
        source = self.plan["functions"][0]
        source["source_sha256"] = hashlib.sha256(SOURCE.encode()).hexdigest()
        cfg = self.root / "cfg.json"
        write_json(cfg, {
            "source_sha256": {source["file"]: source["source_sha256"]},
            "functions": [{
                "id": SCAN_ID, "file": source["file"], "entry": "reachable",
                "blocks": [
                    {"id": "reachable", "instructions": [{"line": 2, "text": "CRC32L AX, BX"},
                                                         {"line": 4, "text": "RET"}]},
                    {"id": "dead", "instructions": [{"line": 3, "text": "MOVL BX, ret+0(FP)"}]},
                ],
                "edges": [],
            }],
            "diagnostics": [],
        })
        self.plan["cfg"] = ref(self.workspace, cfg)
        tree = self.stage("scan_arm64.s", CORE)
        target = self.location("scan_arm64.s", 2, 4, "·scanCore(SB)")
        row = self.row(gaps=[([2, 4], target)])
        self.assertEqual(self.coverage(tree, row)[SCAN_ID]["status"], "complete")
        self.plan.pop("cfg")
        self.assertEqual(self.coverage(tree, row)[SCAN_ID]["uncovered_source_lines"], [3])

    def test_whole_function_template_uses_its_archived_source_coverage(self):
        tree = self.stage("scan_arm64.s", CORE)
        target = self.location("scan_arm64.s", 2, 4, "·scanCore(SB)")
        rows = self.coverage(tree, self.row(
            actual_use=[{"category": "templates", "id": "scan-core", "target": target}],
            templates=[{"status": "use", "id": "scan-core", "covered_source_lines": SCAN_LINES}],
        ))
        self.assertEqual(rows[SCAN_ID]["status"], "complete")
        self.assertEqual(rows[ALIAS_ID]["uncovered_source_lines"], ALIAS_LINES)

    def test_rejected_candidate_and_stale_or_removed_target_are_incomplete(self):
        tree = self.stage("scan_arm64.s", CORE)
        target = self.location("scan_arm64.s", 2, 4, "·scanCore(SB)")
        rows = self.coverage(tree, self.row(gaps=[(SCAN_LINES, target)], status="tested_not_selected"))
        self.assertEqual(rows[SCAN_ID]["uncovered_source_lines"], SCAN_LINES)

        changed = self.stage("scan_arm64.s", CORE.replace("MOVW R1", "MOVW R2"))
        (self.repo / "scan_arm64.s").unlink()
        removed = self.stage()
        for result in (changed, removed):
            with self.subTest(result=result):
                rows = self.coverage(result, self.row(gaps=[(SCAN_LINES, target)]))
                self.assertEqual(rows[SCAN_ID]["status"], "partial")
                self.assertEqual(rows[SCAN_ID]["uncovered_source_lines"], SCAN_LINES)
                self.assertEqual(rows[SCAN_ID]["targets"], [])

    def test_retained_source_is_partial_only_when_full_assembly_is_required(self):
        selection = {
            "base_commit": self.base, "excluded": [],
            "function_dispositions": [{"function_id": identifier, "status": "retained",
                                       "reason": "Temporary Go reference"}
                                      for identifier in (SCAN_ID, ALIAS_ID)],
        }
        for strict in (False, True):
            with self.subTest(full_assembly=strict):
                plan = {key: value for key, value in self.plan.items() if strict or key != "full_assembly"}
                path = self.root / f"plan-{strict}.json"
                write_json(path, plan)
                report = delivery_resources(self.workspace, selection, {}, active=(ref(self.workspace, path), plan),
                                            result_tree=self.stage())
                self.assertEqual(report["completion"], "partial" if strict else "complete")
                self.assertEqual("assembly_coverage" in report, strict)
                if strict:
                    self.assertEqual({row["function_id"] for row in report["assembly_coverage"]},
                                     {SCAN_ID, ALIAS_ID})
                    self.assertTrue(all(row["status"] == "partial" for row in report["assembly_coverage"]))

    def test_revision_cannot_turn_off_the_frozen_full_requirement(self):
        for revision in ({}, {"full_assembly": False}):
            with self.subTest(revision=revision), self.assertRaisesRegex(WorkspaceError, "retain the full assembly"):
                check_full_assembly_revision(self.plan, revision)
        check_full_assembly_revision({}, self.plan)
        check_full_assembly_revision(self.plan, self.plan)
        reduced = {**self.plan, "tasks": [{"functions": [SCAN_ID]}]}
        with self.assertRaisesRegex(WorkspaceError, "Keep required AMD64 functions scheduled"):
            check_full_assembly_revision(self.plan, reduced)

    def test_new_task_plan_defaults_to_full_and_requires_recorded_scope_exclusions(self):
        file = "scan_amd64.s"
        routes = {"path": "routes.json", "sha256": "test"}
        context = {"go": "/usr/local/go/bin/go", "goos": "linux", "goarches": ["amd64", "arm64"],
                   "tags": [], "evidence": "Test build context"}
        handoff = self.root / "handoff.json"
        source_sha256 = hashlib.sha256(SOURCE.encode()).hexdigest()
        write_json(handoff, {
            "schema_version": 1, "cfg_status": "unavailable", "source_routes": routes, "build_context": context,
            "functions": [{**source, "source_sha256": source_sha256} for source in self.plan["functions"]],
        })
        scan = {"source_routes": routes, "files": {
            file: {"route": "plan9", "oid": self.workspace.git("rev-parse", f"{self.base}:{file}")},
        }}
        spec = {
            "schema_version": 2, "base_commit": self.base, "scan": {},
            "handoff": ref(self.workspace, handoff), "build_context": context,
            "scope_review": "Source inventory reviewed against the test build",
            "tasks": [{"id": "scan", "functions": [SCAN_ID], "write_paths": ["scan_arm64.s"]}],
            "excluded": [{"function": ALIAS_ID, "reason": "The user selected only scan"}],
        }
        with patch("plan9_tasks.validate_routed_scan", return_value=scan), \
                patch("plan9_tasks.load_routes", return_value=({}, [routes])):
            with self.assertRaisesRegex(WorkspaceError, "Stage 3 scope decision"):
                activate_plan(self.workspace, spec)
            spec["excluded"][0]["decision_id"] = "confirmed-scope"
            _, plan = activate_plan(self.workspace, spec)
        self.assertIs(plan["full_assembly"], True)
        self.assertEqual(plan["excluded"], spec["excluded"])


if __name__ == "__main__":
    unittest.main()
