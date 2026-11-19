"""Per-function implementation delivery checks against isolated Git trees."""

import hashlib
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.dont_write_bytecode = True

from plan9_text_scope import build_proof, private_text_proof
from plan9_patch_gate import reconstruct, selection_proposal
from plan9_replay import record
from plan9_resources import (
    delivery_resources, freeze_plan, full_assembly_report, implementation_coverage, inspect, render_summary,
)
from plan9_tasks import PLAN_PATH, activate_plan, build_plan, check_current_text_scope, check_full_assembly_revision, create_handoff
from plan9_workspace import Workspace, WorkspaceError, read_json, ref, write_json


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
GO_HOST = (
    "package scan\n\n"
    "func scan(value uint32) uint32 {\n"
    "\tresult := scanCore(value)\n"
    "\treturn result ^ value\n"
    "}\n\n"
    "func scanAlias(value uint32) uint32 {\n"
    "\tresult := scanCore(value)\n"
    "\treturn result ^ (value + 1)\n"
    "}\n"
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
        (self.repo / "package.go").write_text("package scan\n", encoding="utf-8")
        (self.repo / "scan_amd64.s").write_text(SOURCE, encoding="utf-8")
        self.workspace.git("add", "-A")
        self.workspace.git("commit", "-qm", "base")
        self.base = self.workspace.git("rev-parse", "HEAD")
        self.plan = {
            "build_context": {"go": shutil.which("go"), "goos": "linux", "goarches": ["arm64"], "tags": []},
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

    def implementation(self, tree, *rows):
        checks = [
            {"kind": kind, "candidate_id": row["candidate_id"], "revision": row["revision"],
             "tests": tests}
            for row in rows for kind, tests in row["checks"].items()
        ]
        return {row["function_id"]: row for row in implementation_coverage(
            self.workspace, self.plan, {SCAN_ID, ALIAS_ID}, rows, tree, checks=checks,
        )}

    def staged_combination(self):
        self.stage("scan_arm64.s", CORE)
        tree = self.stage("scan_arm64.go", GO_HOST)
        kernel = self.location("scan_arm64.s", 2, 2, "·scanCore(SB)")
        host = self.location("scan_arm64.go", 4, 5, "scan")
        alias = self.location("scan_arm64.go", 9, 10, "scanAlias")
        return tree, kernel, host, alias

    def implementation_row(self, tree, function_id=SCAN_ID, *, gaps=(), entry=True):
        symbol, first, last = ("scan", 3, 6) if function_id == SCAN_ID else ("scanAlias", 8, 11)
        differential = ["TestScan" if function_id == SCAN_ID else "TestScanAlias"]
        dispatch = [differential[0] + "Dispatch"]
        row = self.row(function_id, gaps=gaps)
        row.update(candidate_id=symbol, revision=1, result_tree=tree, retained_work=[])
        row["entries"] = [{
            "target": self.location("scan_arm64.go", first, last, symbol),
            "differential_tests": differential,
            "dispatch_tests": dispatch,
        }] if entry else []
        row["checks"] = {"differential": differential, "dispatch": dispatch}
        return row

    def test_combined_implementation_accounts_for_each_entry_sharing_a_kernel(self):
        tree, kernel, host, alias = self.staged_combination()
        rows = self.implementation(
            tree,
            self.implementation_row(tree, gaps=[([2], kernel), ([3, 4], host)]),
            self.implementation_row(tree, ALIAS_ID, gaps=[([7], kernel), ([8, 9], alias)]),
        )
        for identifier in (SCAN_ID, ALIAS_ID):
            self.assertEqual(rows[identifier]["status"], "complete")
            self.assertEqual(rows[identifier]["uncovered_source_lines"], [])
            self.assertEqual({item["target"]["file"] for item in rows[identifier]["targets"]},
                             {"scan_arm64.s", "scan_arm64.go"})

    def test_integration_and_disposition_do_not_implement_missing_source_lines(self):
        tree, kernel, host, _ = self.staged_combination()
        row = self.implementation_row(tree, gaps=[([2], kernel), ([3, 4], None), ([], host)])
        del row["model_work"][1]["target"]
        row["model_work"][1]["disposition"] = "Go continuation was not implemented"
        row["planned_gaps"][2]["integration"] = True
        report = self.implementation(tree, row)[SCAN_ID]
        self.assertEqual(report["status"], "partial")
        self.assertEqual(report["uncovered_source_lines"], [3, 4])
        self.assertTrue(report["issues"])

    def test_integration_and_shared_kernel_do_not_substitute_for_entry(self):
        tree, kernel, host, _ = self.staged_combination()
        row = self.implementation_row(tree, gaps=[(SCAN_LINES, kernel), ([], host)], entry=False)
        row["planned_gaps"][1]["integration"] = True
        result = self.implementation(tree, row)[SCAN_ID]
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["uncovered_source_lines"], [])
        self.assertTrue(result["issues"])

    def test_shared_kernel_requires_entry_specific_dispatch(self):
        tree, kernel, host, alias = self.staged_combination()
        scan = self.implementation_row(tree, gaps=[([2], kernel), ([3, 4], host)])
        scan_alias = self.implementation_row(tree, ALIAS_ID, gaps=[([7], kernel), ([8, 9], alias)])
        scan_alias["checks"]["dispatch"] = scan["checks"]["dispatch"]
        report = self.implementation(tree, scan, scan_alias)
        self.assertEqual(report[SCAN_ID]["status"], "complete")
        self.assertEqual(report[ALIAS_ID]["status"], "partial")
        self.assertTrue(report[ALIAS_ID]["issues"])

    def test_retained_candidate_range_counts_only_with_a_live_target(self):
        tree, kernel, host, _ = self.staged_combination()
        row = self.implementation_row(tree, gaps=[([2], kernel)])
        row["retained"] = [{"source_lines": [3, 4], "reason": "Existing Go result logic"}]
        row["retained_work"] = [{"index": 0, "target": host}]
        report = self.implementation(tree, row)[SCAN_ID]
        self.assertEqual(report["status"], "complete")
        self.assertTrue(any(item["role"] == "retained" and item["target"] == host
                            for item in report["targets"]))
        row["retained_work"] = []
        report = self.implementation(tree, row)[SCAN_ID]
        self.assertEqual(report["status"], "partial")
        self.assertEqual(report["uncovered_source_lines"], [3, 4])

    def test_combined_implementation_rechecks_go_and_assembly_in_the_final_tree(self):
        tree, kernel, host, _ = self.staged_combination()
        row = self.implementation_row(tree, gaps=[([2], kernel), ([3, 4], host)])
        self.assertEqual(self.implementation(tree, row)[SCAN_ID]["status"], "complete")

        changed_go = self.stage("scan_arm64.go", GO_HOST.replace("return result ^ value", "return result"))
        self.assertEqual(self.implementation(changed_go, row)[SCAN_ID]["uncovered_source_lines"], [3, 4])
        self.stage("scan_arm64.go", GO_HOST)
        changed_asm = self.stage("scan_arm64.s", CORE.replace("CRC32CW R0", "CRC32CW R2"))
        self.assertEqual(self.implementation(changed_asm, row)[SCAN_ID]["uncovered_source_lines"], [2])

        self.stage("scan_arm64.s", CORE)
        (self.repo / "scan_arm64.go").unlink()
        removed_go = self.stage()
        self.assertEqual(self.implementation(removed_go, row)[SCAN_ID]["uncovered_source_lines"], [3, 4])
        self.stage("scan_arm64.go", GO_HOST)
        (self.repo / "scan_arm64.s").unlink()
        removed_asm = self.stage()
        self.assertEqual(self.implementation(removed_asm, row)[SCAN_ID]["uncovered_source_lines"], [2])

    def test_identical_target_can_relocate_only_in_its_own_scope(self):
        tree, kernel, host, _ = self.staged_combination()
        row = self.implementation_row(tree, gaps=[([2], kernel), ([3, 4], host)])
        other_asm = CORE.replace("scanCore", "other")
        self.stage("scan_arm64.s", other_asm + "\n" + CORE)
        relocated = self.stage("scan_arm64.go", GO_HOST.replace(
            "func scan(value", "// Position changed by another candidate.\nfunc scan(value", 1,
        ))
        result = self.implementation(relocated, row)[SCAN_ID]
        self.assertEqual(result["status"], "complete")
        placements = {item["target"]["file"]: item["target"]["first_line"]
                      for item in result["targets"] if item["role"] == "implementation"}
        self.assertEqual(placements, {"scan_arm64.s": 7, "scan_arm64.go": 5})

        wrong_scope = self.stage("scan_arm64.s", other_asm + "\n" + CORE.replace("CRC32CW R0", "CRC32CW R2"))
        self.assertEqual(self.implementation(wrong_scope, row)[SCAN_ID]["uncovered_source_lines"], [2])

        ambiguous = self.stage("scan_arm64.s", CORE.replace(
            "\tCRC32CW R0, R1", "\t// Moved\n\tCRC32CW R0, R1\n\tCRC32CW R0, R1",
        ))
        self.assertEqual(self.implementation(ambiguous, row)[SCAN_ID]["uncovered_source_lines"], [2])

    def inspect_historical_proposal(self, name, selection):
        path = self.root / f"{name}.json"
        write_json(path, selection)
        command = subprocess.run([
            sys.executable, "-B", str(Path(__file__).resolve().parents[1] / "plan9_patch_gate.py"),
            "--work-dir", str(self.root), "--repo", str(self.repo), "prepare",
            "--selection", str(path), "--output", name,
        ], capture_output=True, text=True)
        self.assertNotEqual(command.returncode, 0)
        self.assertIn("updated Stage 4 task plan", command.stderr)
        self.assertFalse((self.root / f"{name}.proposal.json").exists())
        # Historical accounting remains readable without issuing a managed delivery proposal.
        checkout = self.root / name
        proposal, patches = selection_proposal(self.workspace, ref(self.workspace, path), checkout)
        reconstruct(self.workspace, proposal, patches, checkout)
        return proposal

    # Construct two historical revisions to exercise legacy read-only release accounting.
    @patch("plan9_first_entry.configure", return_value={})
    @patch("plan9_first_entry.require_current")
    def test_historical_accounting_survives_while_managed_preparation_requires_upgrade(self, _current, _configure):
        go = shutil.which("go")
        if not go:
            self.skipTest("Go toolchain required for resource inspection")
        go = str(Path(go).resolve())
        version = subprocess.check_output([go, "version"], text=True).split()[2]
        go_files = ["scan_arm64.go", "scan_arm64.s"]
        context = {"go": go, "goos": "linux", "goarches": ["amd64", "arm64"], "tags": [],
                   "evidence": "Test build context"}
        handoff = self.root / "handoff.json"
        write_json(handoff, {
            "schema_version": 1, "cfg_status": "unavailable", "build_context": context,
            "functions": [{**item, "source_sha256": hashlib.sha256(SOURCE.encode()).hexdigest()}
                          for item in self.plan["functions"]],
        })
        scan = {"base_commit": self.base, "exit_code": 0}
        for field in ("log", "report"):
            path = self.root / f"scan.{field}"
            path.write_text("Synthetic clean scan evidence\n", encoding="utf-8")
            scan[field] = ref(self.workspace, path)
        task_plan = self.root / PLAN_PATH
        task_plan.parent.mkdir()
        write_json(task_plan, build_plan(self.workspace, {
            "schema_version": 1, "base_commit": self.base, "scan": scan,
            "handoff": ref(self.workspace, handoff), "build_context": context,
            "scope_review": "Checked both small source functions",
            "tasks": [{"id": "scan", "functions": [SCAN_ID, ALIAS_ID], "write_paths": go_files}],
        }))

        base_tree = self.workspace.commit_tree(self.base)
        request = self.root / "inspect.json"
        write_json(request, {
            "schema_version": 1, "task_plan": ref(self.workspace, task_plan), "task_id": "scan",
            "parent_tree": base_tree, "go_version": version, "features": [],
            "functions": [{"id": identifier, "query": "checksum wrapper", "region_queries": ["checksum"],
                           "cfg_gap": "Test fixture has no extracted CFG"} for identifier in (SCAN_ID, ALIAS_ID)],
        })
        inspection = inspect(self.workspace, request, self.root / "inspection.json")
        assertions = self.root / "scan_test.go"
        assertions.write_text("package scan\n", encoding="utf-8")
        inputs = [ref(self.workspace, assertions)]
        functions = []
        for identifier, lines in ((SCAN_ID, SCAN_LINES), (ALIAS_ID, ALIAS_LINES)):
            functions.append({
                "id": identifier,
                "resources": {kind: [{"status": "inapplicable", "reason": "Handwritten fixture"}]
                              for kind in ("templates", "blocks", "mappings")},
                "model_gaps": [{"source_lines": positions, "reason": reason}
                               for positions, reason in ((lines[:1], "ARM64 checksum"), (lines[1:], "Go result"))],
            })
        differential = ["TestScan", "TestScanAlias"]
        dispatch = ["TestScanDispatch", "TestScanAliasDispatch"]
        request = self.root / "resource-plan.json"
        write_json(request, {
            "inspection": inspection["inspection"], "candidate_id": "scan", "revision": 1,
            "generation": {"mode": "patch"}, "functions": functions,
            "differential_tests": differential, "inputs": inputs,
        })
        frozen = freeze_plan(self.workspace, request)["resource_plan"]

        tree, kernel, host, alias = self.staged_combination()
        targets = [(SCAN_ID, host, "scan", 3, 6), (ALIAS_ID, alias, "scanAlias", 8, 11)]
        actual = self.root / "resource-use.json"
        write_json(actual, {
            "plan_sha256": frozen["sha256"], "result_tree": tree, "uses": [],
            "model_gaps": [{"function_id": identifier, "index": index, "reason": "Placed as planned", "target": target}
                           for identifier, go_host, *_ in targets for index, target in enumerate((kernel, go_host))],
            "entries": [{"function_id": identifier, "target": self.location("scan_arm64.go", first, last, symbol),
                         "differential_tests": [test], "dispatch_tests": [activation]}
                        for (identifier, _, symbol, first, last), test, activation in zip(targets, differential, dispatch)],
        })
        description = self.root / "candidate.json"
        write_json(description, {
            "schema_version": 1, "candidate_id": "scan", "revision": 1, "parent_revision": None,
            "source_file": "scan_amd64.s", "symbol": "·scan(SB)", "base_commit": self.base,
            "parent_tree": base_tree, "result_tree": tree, "mode": "patch", "go": go,
            "differential_tests": differential, "inputs": [{"path": inputs[0]["path"], "target": "scan_test.go"}],
            "resource_plan": frozen, "resource_use": ref(self.workspace, actual),
        })
        archive = record(self.workspace, description, require_resources=True)["archive"]
        checks = [{"id": kind, "kind": kind} for kind in ("amd64_build", "arm64_build", "asmdecl")]
        checks += [{"id": kind, "kind": kind, "candidate_id": "scan", "revision": 1, **extra}
                   for kind, extra in (("differential", {"tests": differential}), ("dispatch", {"tests": dispatch}),
                                       ("coverage", {}), ("performance", {}))]
        selection = {
            "schema_version": 1, "base_commit": self.base, "common": [], "candidates": [archive],
            "excluded": [], "required_checks": checks, "paths": go_files,
        }
        proposal = self.inspect_historical_proposal("delivery", selection)
        self.assertEqual(self.workspace.index_tree(self.root / proposal["checkout"]), tree)
        self.assertEqual(proposal["completion"], "complete")
        self.assertEqual({item["function_id"]: item["status"]
                          for item in proposal["resource_usage"]["implementation_coverage"]},
                         {SCAN_ID: "complete", ALIAS_ID: "complete"})
        initial_summary = render_summary(proposal["resource_usage"])
        self.assertIn("最终树模型补写 · 3, 4 · scan_arm64.go scan 第 4–5 行", initial_summary)
        self.assertNotIn("候选归档模型记录", initial_summary)

        later_request = read_json(self.root / "inspect.json")
        later_request.update(parent_tree=tree, functions=later_request["functions"][1:])
        path = self.root / "inspect-later.json"
        write_json(path, later_request)
        later_inspection = inspect(self.workspace, path, self.root / "inspection-later.json")
        later_function = {
            **functions[1], "model_gaps": functions[1]["model_gaps"][1:],
            "retained": [{"source_lines": [7], "reason": "Keep the shared checksum"}],
        }
        path = self.root / "resource-plan-later.json"
        write_json(path, {
            "inspection": later_inspection["inspection"], "candidate_id": "later", "revision": 1,
            "generation": {"mode": "patch"}, "functions": [later_function],
            "differential_tests": differential[1:], "inputs": inputs,
        })
        later_plan = freeze_plan(self.workspace, path)["resource_plan"]

        # A later candidate editing a shared file changes one entry but only
        # shifts the already archived implementation of its own entry.
        later_tree = self.stage("scan_arm64.go", GO_HOST.replace(
            "\treturn result ^ value", "\treturn result + value",
        ).replace("func scanAlias", "// Candidate-specific dispatch note.\nfunc scanAlias"))
        path = self.root / "resource-use-later.json"
        write_json(path, {
            "plan_sha256": later_plan["sha256"], "result_tree": later_tree, "uses": [],
            "model_gaps": [{"function_id": ALIAS_ID, "index": 0, "reason": "Update the Go host",
                           "target": self.location("scan_arm64.go", 10, 11, "scanAlias")}],
            "retained": [{"function_id": ALIAS_ID, "index": 0, "target": kernel}],
            "entries": [{"function_id": ALIAS_ID, "target": self.location("scan_arm64.go", 9, 12, "scanAlias"),
                         "differential_tests": differential[1:], "dispatch_tests": dispatch[1:]}],
        })
        later_description = {
            **read_json(description), "candidate_id": "later", "symbol": "·scanAlias(SB)",
            "parent_tree": tree, "result_tree": later_tree, "differential_tests": differential[1:],
            "resource_plan": later_plan, "resource_use": ref(self.workspace, path),
        }
        path = self.root / "candidate-later.json"
        write_json(path, later_description)
        later_archive = record(self.workspace, path, require_resources=True)["archive"]
        later_checks = [{**check, "id": "later-" + check["id"], "candidate_id": "later",
                         **({"tests": check["tests"][1:]} if "tests" in check else {})}
                        for check in checks if "candidate_id" in check]
        proposal = self.inspect_historical_proposal("later-delivery", {
            **selection, "candidates": [archive, later_archive], "required_checks": checks + later_checks,
        })
        self.assertEqual(self.workspace.index_tree(self.root / proposal["checkout"]), later_tree)
        self.assertEqual(proposal["completion"], "partial")
        report = {item["function_id"]: item for item in proposal["resource_usage"]["implementation_coverage"]}
        self.assertEqual(report[SCAN_ID]["uncovered_source_lines"], [3, 4])
        self.assertIn("target_not_in_final_tree", {issue["code"] for issue in report[SCAN_ID]["issues"]})
        self.assertEqual(report[ALIAS_ID]["status"], "complete")
        later_summary = render_summary(proposal["resource_usage"])
        self.assertIn("最终树缺少原落点", later_summary)
        self.assertIn("候选归档模型记录 · 3, 4 · scan_arm64.go scan 第 4–5 行", later_summary)
        self.assertNotIn("最终树模型补写 · 3, 4 · scan_arm64.go scan 第 4–5 行", later_summary)
        self.assertIn("第 10–11 行 · 原位置第 9–10 行", later_summary)
        self.assertIn("最终树模型补写 · 8, 9 · scan_arm64.go scanAlias 第 10–11 行", later_summary)

    def test_model_supplies_all_source_lines_and_both_entries_share_native_core(self):
        tree = self.stage("scan_arm64.s", CORE)
        target = self.location("scan_arm64.s", 2, 4, "·scanCore(SB)")
        rows = self.coverage(tree, self.row(gaps=[(SCAN_LINES, target)]),
                             self.row(ALIAS_ID, gaps=[(ALIAS_LINES, target)]))
        for identifier in (SCAN_ID, ALIAS_ID):
            self.assertEqual(rows[identifier]["status"], "complete")
            self.assertEqual(rows[identifier]["uncovered_source_lines"], [])
            self.assertEqual(rows[identifier]["targets"], [{"file": "scan_arm64.s", "symbol": "·scanCore(SB)"}])

    def test_build_constraints_select_ordinary_assembly_in_the_final_tree(self):
        self.plan["build_context"]["tags"] = ["fast"]
        tags = "//go:build arm64 && fast\n// +build arm64,fast\n\n"
        self.stage("codec.s", tags + CORE)
        tree = self.stage("unused_arm64.s", "//go:build windows\n// +build windows\n\n" + CORE)
        active = self.location("codec.s", 5, 7, "·scanCore(SB)")
        inactive = self.location("unused_arm64.s", 5, 7, "·scanCore(SB)")
        for target, expected in ((active, "complete"), (inactive, "partial")):
            rows = self.implementation_row(tree, gaps=[(SCAN_LINES, target)], entry=False)
            self.assertEqual(self.coverage(tree, rows)[SCAN_ID]["status"], expected)
            self.assertEqual(self.implementation(tree, rows)[SCAN_ID]["status"], expected)
        self.plan["build_context"]["tags"] = []
        rows = self.implementation_row(tree, gaps=[(SCAN_LINES, active)], entry=False)
        self.assertEqual(self.coverage(tree, rows)[SCAN_ID]["uncovered_source_lines"], SCAN_LINES)
        # These are frozen delivery settings; the invoking shell has no such tags.
        self.plan["build_context"]["env"] = {"GOFLAGS": "-tags=fast"}
        self.assertEqual(self.coverage(tree, rows)[SCAN_ID]["status"], "complete")
        self.plan["build_context"].pop("env")
        # Uncommitted settings in the live copy cannot add coverage to this older tree.
        (self.repo / "codec.s").write_text(CORE)
        self.assertEqual(self.implementation(tree, rows)[SCAN_ID]["status"], "partial")

    def test_build_receipt_uses_actual_package_flags_and_dependencies(self):
        from plan9_verify import verify, validate_receipt
        from plan9_workspace import sha256_file

        go = shutil.which("go")
        if not go:
            self.skipTest("Locked Go needed to exercise cross-compilation")
        (self.repo / "go.mod").write_text("module example.org/selection\n\ngo 1.16\n")
        (self.repo / "lib").mkdir()
        (self.repo / "lib/lib.go").write_text("package lib\n")
        (self.repo / "lib/codec.s").write_text("//go:build arm64 && fast\n// +build arm64,fast\n\n"
                                               "TEXT ·use(SB), $0-0\n\tRET\n")
        (self.repo / "other").mkdir()
        (self.repo / "other/pkg.go").write_text("package other\n")
        tree = self.stage("package.go", 'package scan\nimport _ "example.org/selection/lib"\n')
        required = {"id": "target", "kind": "arm64_build"}
        target = "lib/codec.s"
        for i, (args, selected, status) in enumerate((
                (["-tags=fast", "."], [target], "pass"),
                (["."], [target], "fail"),
                (["-tags=fast", "./other"], [target], "fail"),
                (["-tags=fast", "."], [], "fail"))):
            with self.subTest(args=args, selected=selected):
                proposal_path = self.root / f"proposal-{i}.json"
                spec_path = self.root / f"spec-{i}.json"
                receipt_path = self.root / f"verify-{i}.json"
                write_json(proposal_path, {
                    "schema_version": 1, "base_commit": self.base, "result_tree": tree,
                    "required_checks": [required], "resource_usage": {
                        "arm64_assembly_selection": {"considered": [target], "selected": selected}},
                })
                write_json(spec_path, {
                    "schema_version": 1, "go": {"path": go, "sha256": sha256_file(go)},
                    "checks": {"target": {"args": args}}, "env": {"CGO_ENABLED": "0", "GOFLAGS": ""},
                })
                record = verify(self.workspace, proposal_path, spec_path, receipt_path)
                self.assertEqual(record["status"], status, record)
                if status == "pass":
                    validate_receipt(self.workspace, proposal_path, receipt_path)
                    evidence = record["checks"][0]["assembly_inputs"]
                    self.assertEqual(read_json(self.workspace.path(evidence["path"]))["files"], [target])
                    self.workspace.path(evidence["path"]).write_text("{}")
                    with self.assertRaisesRegex(WorkspaceError, "digest mismatch"):
                        validate_receipt(self.workspace, proposal_path, receipt_path)
                else:
                    self.assertIn(target, record["error"])

    def test_cgo_selection_uses_the_frozen_target_environment(self):
        from plan9_assembly_files import planned_assembly_selection

        self.stage("codec.s", "//go:build arm64 && cgo\n// +build arm64,cgo\n\n" + CORE)
        tree = self.stage()
        for cgo, expected in (("0", []), ("1", ["codec.s"])):
            self.plan["build_context"]["env"] = {"CGO_ENABLED": cgo, "GOFLAGS": ""}
            files = planned_assembly_selection(self.workspace, self.plan, tree, {"codec.s"})
            self.assertEqual(files["selected"], expected)

    def test_two_delivery_builds_cover_mutually_exclusive_assembly_variants(self):
        from plan9_assembly_files import planned_assembly_selection
        from plan9_verify import verify
        from plan9_workspace import sha256_file

        go = shutil.which("go")
        if not go:
            self.skipTest("Go required to test two ARM64 build variants")
        (self.repo / "go.mod").write_text("module example.org/variant\n\ngo 1.16\n")
        for name, tag in (("fast", "fast"), ("portable", "!fast")):
            (self.repo / (name + ".s")).write_text(
                f"//go:build arm64 && {tag}\n// +build arm64,{tag}\n\nTEXT ·codec(SB), $0-0\n\tRET\n")
        tree = self.stage()
        targets = {"fast.s", "portable.s"}
        profiles = {"accelerated": {"args": ["-tags=fast", "."]}, "fallback": {"args": ["."]}}
        self.plan["build_context"].update(arm64_builds=profiles, env={"GOFLAGS": "", "CGO_ENABLED": "0"})
        selection = planned_assembly_selection(self.workspace, self.plan, tree, targets)
        self.assertEqual(selection["by_build"], {"accelerated": ["fast.s"], "fallback": ["portable.s"]})
        self.assertEqual(selection["selected"], sorted(targets))
        proposal = self.root / "proposal.json"
        write_json(proposal, {"schema_version": 1, "base_commit": self.base, "result_tree": tree,
                              "resource_usage": {"arm64_assembly_selection": selection},
                              "required_checks": [{"id": name, "kind": "arm64_build"} for name in profiles]})
        for i, checks in enumerate((profiles, {"accelerated": profiles["fallback"], "fallback": profiles["accelerated"]})):
            spec = self.root / f"spec-{i}.json"
            write_json(spec, {"schema_version": 1, "go": {"path": go, "sha256": sha256_file(go)},
                              "env": self.plan["build_context"]["env"], "checks": checks})
            result = verify(self.workspace, proposal, spec, self.root / f"receipt-{i}.json")
            if i == 0:
                self.assertEqual(result["status"], "pass", result)
            else:
                self.assertIn("differ for build", result["error"])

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

    def test_unverified_retained_source_is_partial_in_either_mode(self):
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
                self.assertEqual(report["completion"], "partial")
                self.assertEqual({item["function_id"]: item["status"] for item in report["implementation_coverage"]},
                                 {SCAN_ID: "partial", ALIAS_ID: "partial"})
                self.assertEqual("assembly_coverage" in report, strict)
                if strict:
                    self.assertEqual({row["function_id"] for row in report["assembly_coverage"]},
                                     {SCAN_ID, ALIAS_ID})
                    self.assertTrue(all(row["status"] == "partial" for row in report["assembly_coverage"]))

    def test_retained_go_and_assembly_fallbacks_have_independent_proof(self):
        tree, kernel, host, _ = self.staged_combination()
        retained = [
            {"function_id": SCAN_ID, "status": "retained", "target": host,
             "reason": "Use the existing Go body", "fallback_tests": ["TestGoFallback"]},
            {"function_id": ALIAS_ID, "status": "retained", "target": kernel,
             "reason": "Use the existing ARM64 implementation", "fallback_tests": ["TestArmFallback"]},
        ]
        fallback = {"kind": "fallback", "tests": ["TestGoFallback", "TestArmFallback"]}
        coverage = {"kind": "coverage", "scope": [
            {"path": "scan_arm64.s", "symbol": "·scanCore(SB)", "variant": "crc32c"},
        ]}
        report = implementation_coverage(
            self.workspace, self.plan, {SCAN_ID, ALIAS_ID}, [], tree,
            checks=[fallback, coverage], dispositions=retained,
        )
        self.assertEqual({item["function_id"]: item["status"] for item in report},
                         {SCAN_ID: "complete", ALIAS_ID: "complete"})
        for item in report:
            self.assertEqual(item["targets"][0]["role"], "retained")

        report = {item["function_id"]: item for item in implementation_coverage(
            self.workspace, self.plan, {SCAN_ID, ALIAS_ID}, [], tree,
            checks=[{"kind": "fallback", "tests": ["TestArmFallback"]}], dispositions=retained,
        )}
        self.assertIn("missing_fallback_evidence", {issue["code"] for issue in report[SCAN_ID]["issues"]})
        self.assertIn("missing_retained_coverage", {issue["code"] for issue in report[ALIAS_ID]["issues"]})

    def test_revision_cannot_turn_off_the_frozen_full_requirement(self):
        for revision in ({}, {"full_assembly": False}):
            with self.subTest(revision=revision), self.assertRaisesRegex(WorkspaceError, "retain the full assembly"):
                check_full_assembly_revision(self.plan, revision)
        check_full_assembly_revision({}, self.plan)
        check_full_assembly_revision(self.plan, self.plan)
        reduced = {**self.plan, "tasks": [{"functions": [SCAN_ID]}]}
        with self.assertRaisesRegex(WorkspaceError, "Keep required AMD64 functions scheduled"):
            check_full_assembly_revision(self.plan, reduced)

    def test_text_reachability_proof_uses_source_architecture_and_real_source(self):
        amd64 = {"goarch": "amd64", "file": "scan_linux_amd64.s", "symbol": "·scan(SB)"}
        target = {"goos": "linux", "tags": ["custom"]}
        self.assertFalse(build_proof(SOURCE, amd64, target))
        self.assertFalse(build_proof(SOURCE, {**amd64, "goarch": "arm64"}, target))
        self.assertTrue(build_proof(SOURCE, {**amd64, "file": "scan_windows_amd64.s"}, target))
        self.assertFalse(build_proof(SOURCE, amd64, {**target, "goos": "android"}))
        for expr, legacy, expected in (("windows", "windows", True), ("amd64", "amd64", False),
                                       ("!custom", "!custom", True), ("arm64 || amd64", "arm64 amd64", False),
                                       ("windows", "", False), ("unknown", "unknown", False)):
            with self.subTest(expr=expr, legacy=legacy):
                src = "//go:build " + expr + "\n" + ("// +build " + legacy + "\n" if legacy else "") + "\n" + SOURCE
                self.assertEqual(bool(build_proof(src, amd64, target)), expected)
        self.assertFalse(private_text_proof(SOURCE, amd64))  # Go-visible symbol.
        private = {**amd64, "symbol": "old<>(SB)"}
        source = SOURCE + "TEXT old<>(SB),NOSPLIT,$0\n RET\n"
        self.assertTrue(private_text_proof(source, private))
        for use in ("DATA table+0(SB)/8, $old<>(SB)", "CALL old<>(SB)", "#include \"other.h\""):
            self.assertFalse(private_text_proof(source + use, private))

    def test_schedule_all_reachable_texts_and_exclude_only_evidenced_off_paths(self):
        file = "scan_amd64.s"
        private = "amd64:scan_amd64.s:unused<>(SB)"
        (self.repo / file).write_text(SOURCE.replace("·scanAlias(SB)", "unused<>(SB)"), encoding="utf-8")
        inventory = [self.plan["functions"][0], {**self.plan["functions"][1], "id": private, "symbol": "unused<>(SB)"}]
        (self.repo / "dispatch_amd64.go").write_text(
            "package scan\nfunc scan() uint32\nfunc Scan() uint32 { return scan() }\n", encoding="utf-8")
        self.workspace.git("add", ".")
        self.workspace.git("commit", "-qm", "Single public entry")
        base = self.workspace.git("rev-parse", "HEAD")
        routes = {"path": "routes.json", "sha256": "test"}
        context = {"go": "/usr/local/go/bin/go", "goos": "linux", "goarches": ["amd64", "arm64"],
                   "tags": [], "evidence": "Test build context"}
        stage2 = self.root / "stage2"
        stage2.mkdir()
        hints = {"cfg_gap": "No precomputed CFG", "build_context": context,
                 "manual_functions": [{**source, "evidence": "Named TEXT in scan_amd64.s"}
                                      for source in inventory]}
        proof = {"function": private, "kind": "closed_dispatch",
                 "reason": "Unused file-local TEXT has no incoming call or address reference.",
                 "sources": [{"file": "dispatch_amd64.go", "line": 3}, {"file": file, "line": 6}]}
        def handoff(excluded):
            run = stage2 / ("proof" if excluded else "inventory")
            run.mkdir()
            write_json(run / "hints.json", {**hints, "unreachable_texts": excluded})
            create_handoff(run, self.repo, None, "hints.json", "handoff.json")
            data = {**read_json(run / "handoff.json"), "source_routes": routes}
            saved = self.root / ("handoff-proven.json" if excluded else "handoff.json")
            write_json(saved, data)
            return ref(self.workspace, saved), data

        invalid = {"function": SCAN_ID, "kind": "closed_dispatch", "reason": "unreachable",
                   "sources": [{"file": "dispatch_amd64.go", "line": 1}]}
        for reason in ("closed_dispatch", "build_constraint"):
            with self.assertRaisesRegex(WorkspaceError, "keep this TEXT scheduled"):
                run = stage2 / reason
                run.mkdir()
                write_json(run / "hints.json", {**hints, "unreachable_texts": [{**invalid, "kind": reason}]})
                create_handoff(run, self.repo, None, "hints.json", "handoff.json")
        initial, _ = handoff([])
        proven, data = handoff([proof])
        self.assertEqual(data["unreachable_texts"][0]["sources"][0]["sha256"],
                         hashlib.sha256((self.repo / "dispatch_amd64.go").read_bytes()).hexdigest())
        scan = {"source_routes": routes, "files": {
            file: {"route": "plan9", "oid": self.workspace.git("rev-parse", f"{base}:{file}")}}}
        spec = {"schema_version": 2, "base_commit": base, "scan": {}, "handoff": initial,
                "build_context": context, "scope_review": "Checked project entry points",
                "tasks": [{"id": "scan", "functions": [SCAN_ID], "write_paths": ["scan_arm64.s"]}]}
        preference = [{"function": private, "reason": "The user selected only scan", "decision_id": "old"}]
        with patch("plan9_tasks.validate_routed_scan", return_value=scan), \
                patch("plan9_tasks.load_routes", return_value=({}, [routes])):
            for full in (True, False):
                with self.assertRaisesRegex(WorkspaceError, "all reachable TEXTs"):
                    activate_plan(self.workspace, {**spec, "full_assembly": full, "excluded": preference})
            with self.assertRaisesRegex(WorkspaceError, "require a task"):
                activate_plan(self.workspace, spec)
            with self.assertRaisesRegex(WorkspaceError, "Refresh TEXT reachability"):
                activate_plan(self.workspace, {**spec, "handoff": proven, "build_context": {**context, "tags": ["alt"]}})
            edge = {"id": "call-alias", "from": SCAN_ID, "to": private, "kind": "stable",
                    "edge_kind": "call", "evidence": "Resolved direct call"}
            with self.assertRaisesRegex(WorkspaceError, "Reachable TEXT edge"):
                activate_plan(self.workspace, {**spec, "handoff": proven, "dependency_reviews": [edge]})
            check_current_text_scope({"excluded": []})
            with self.assertRaisesRegex(WorkspaceError, "Replan historical"):
                check_current_text_scope(build_plan(self.workspace, {**spec, "excluded": preference}))
            reference, plan = activate_plan(self.workspace, {**spec, "handoff": proven, "full_assembly": True})
            self.assertEqual(plan["excluded"], data["unreachable_texts"])
            self.assertEqual(plan["text_scope_policy"], "all_reachable")
            self.assertEqual(build_plan(self.workspace, plan), plan)
            with self.assertRaisesRegex(WorkspaceError, "require a task"):
                activate_plan(self.workspace, {**spec, "parent_plan": reference})


if __name__ == "__main__":
    unittest.main()
