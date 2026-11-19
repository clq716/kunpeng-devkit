"""The first production entry, frozen input, actual ARM64 run and promotion order."""

import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from plan9_first_entry import check_placement, checked_coverage, configure, contract, observed, run, validate
from plan9_templates import assembler_context
from plan9_workspace import Workspace, WorkspaceError, read_json, ref, write_json


ENTRY = {"file": "entry.go", "symbol": "Compute", "implementation": {"file": "core_arm64.s", "symbol": "·core"},
         "test": "TestEntry", "overlays": []}
EVENT = {"entry": "Compute", "implementation": "·core", "candidate_calls": 2, "checked_cases": 2}
DRIVER = '''package calc
import "testing"
func TestEntry(t *testing.T) {
    before := calls
    inputs := []uint64{0, 12}
    for _, value := range inputs {
        if got := Compute(value); got != value+1 { t.Fatalf("input %d: got %d", value, got) }
    }
    t.Logf(`PLAN9_FIRST_ENTRY {"entry":"Compute","implementation":"·core","candidate_calls":%d,"checked_cases":%d}`, calls-before, len(inputs))
}
'''


class FirstEntryTest(unittest.TestCase):
    def test_batch_needs_pilot(self):
        with self.assertRaisesRegex(WorkspaceError, "Before batch generation"):
            configure(None, {"first_entry_version": 1}, {"functions": ["a", "b"]}, {"first_entry": ENTRY})
        with self.assertRaisesRegex(WorkspaceError, "legacy candidate"):
            configure(None, {}, {"functions": ["a", "b"]}, {})
        self.assertEqual(configure(None, {}, {"functions": ["a", "b"]}, {}, historical=True), {})
        with self.assertRaisesRegex(WorkspaceError, "version 1"):
            configure(None, {"first_entry_version": True}, {}, {})

    def test_direct_entry_needs_public_bodyless_declaration_and_its_own_assembly_symbol(self):
        from plan9_resources import final_target, go_declaration, digest
        entry = {**ENTRY, "kind": "assembly_declaration", "implementation": {"file": "core_arm64.s", "symbol": "·Compute"}}
        plan = {"differential_tests": ["TestEntry"], "write_paths": ["entry.go", "core_arm64.s"]}
        self.assertEqual(contract({"first_entry": entry}, plan), entry)
        for symbol, impl in (("core", {"file": "core_arm64.s", "symbol": "·core"}),
                             ("Compute", {"file": "core_arm64.s", "symbol": "·helper"}),
                             ("Compute", {"file": "internal/core_arm64.s", "symbol": "·Compute"})):
            with self.subTest(symbol=symbol, impl=impl), self.assertRaisesRegex(WorkspaceError, "same public Go symbol"):
                contract({"first_entry": {**entry, "symbol": symbol, "implementation": impl}}, plan)
        signature = "func Compute(\n value int,\n) int"
        for declaration in ("func Compute() {}", "func (r T) Compute()",
                            "//go:linkname Compute some.other.helper\nfunc Compute()"):
            with self.subTest(declaration=declaration), self.assertRaises(WorkspaceError):
                go_declaration("package calc\n" + declaration, "Compute", external=True)
        content = "//go:build linux\n\npackage calc\n" + signature + "\n// Another declaration\nvar x int\n"
        self.assertEqual(go_declaration(content, "Compute", external=True), (4, signature.splitlines()))
        target = {"file": "entry.go", "kind": "assembly_declaration", "symbol": "Compute",
                  "first_line": 4, "last_line": 6, "sha256": digest(signature.encode())}
        self.assertEqual(final_target(content, content.replace(signature, "// Compute sums.\n" + signature), target)
                         ["first_line"], 5)
        with self.assertRaisesRegex(WorkspaceError, "package or build constraints"):
            final_target(content, content.replace("linux", "darwin"), target)

    def test_named_event_needs_executed_work_and_pass(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "log"
            for candidate_calls, outcome, test in ((0, "pass", "TestEntry"), (1, "skip", "TestEntry"),
                                                   (1, "pass", "TestOther")):
                with self.subTest(candidate_calls=candidate_calls, outcome=outcome, test=test):
                    event = {**EVENT, "candidate_calls": candidate_calls}
                    rows = [{"Action": "run", "Test": test}, {"Action": "output", "Test": test,
                            "Output": "PLAN9_FIRST_ENTRY " + json.dumps(event)},
                            {"Action": outcome, "Test": test}, {"Action": "pass"}]
                    path.write_text("\n".join(json.dumps(x) for x in rows))
                    with self.assertRaises(WorkspaceError):
                        observed(path, ENTRY)
            path.write_text("mode: count\npkg/entry.go:14.1,17.1 1 4\nother/entry.go:4.1,6.1 1 4\n")
            with self.assertRaisesRegex(WorkspaceError, "never executed"):
                checked_coverage(path, "pkg", ENTRY, (4, 6))

    def test_real_arm64_differential_and_promotion(self):
        go = shutil.which("go")
        qemu = None if platform.machine().lower() in {"arm64", "aarch64"} else (
            os.environ.get("PLAN9_TEST_QEMU") or shutil.which("qemu-aarch64"))
        if not go or (qemu is None and platform.machine().lower() not in {"arm64", "aarch64"}):
            self.skipTest("Requires native ARM64 or qemu-aarch64 (PLAN9_TEST_QEMU) and Go")
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            repo = root / "src"
            repo.mkdir()
            subprocess.run(["git", "init", "-q", repo], check=True)
            ws = Workspace(root, repo)
            (repo / "go.mod").write_text("module example.test/calc\ngo 1.16\n")
            (repo / "entry.go").write_text("package calc\nvar calls uint64\nfunc core(x uint64) uint64\n"
                                          "func Compute(x uint64) uint64 { return core(x) }\n")
            source = '''#include "textflag.h"
TEXT ·core(SB), NOSPLIT, $0-16
    MOVD x+0(FP), R0
    ADD $1, R0
    MOVD R0, ret+8(FP)
    MOVD ·calls(SB), R1
    ADD $1, R1
    MOVD R1, ·calls(SB)
    RET
'''
            (repo / "core_arm64.s").write_text(source.replace("ADD $1, R0", "ADD $2, R0"))
            ws.git("add", ".")
            ws.git("-c", "user.email=test@example.test", "-c", "user.name=Test", "commit", "-qm", "base")
            base = ws.git("rev-parse", "HEAD^{tree}")
            (repo / "core_arm64.s").write_text(source)
            ws.git("add", "core_arm64.s")
            result = ws.index_tree(repo)
            driver = root / "driver.go"
            driver.write_text(DRIVER)
            inputs = [ref(ws, driver)]
            entry = {**ENTRY, "overlays": [{"source": inputs[0], "target": "driver_test.go"}]}
            taskfile = root / "task.json"
            write_json(taskfile, {"build_context": {"tags": []}})
            tool, *_ = assembler_context(SimpleNamespace(go=go, build_cwd=repo, asmflag=[]))
            plan = {"functions": [{"id": "a"}], "parent_tree": base, "write_paths": ["core_arm64.s"], "toolchain": tool,
                    "features": [], "first_entry": entry, "inputs": inputs, "differential_tests": ["TestEntry"],
                    "task_plan": ref(ws, taskfile), "task_id": "arithmetic"}
            plan_path = root / "plan.json"
            write_json(plan_path, plan)
            plan_ref = ref(ws, plan_path)
            with patch("plan9_resources.load_plan", return_value=plan):
                receipt = run(ws, plan_path, result, "out", qemu)["first_entry_receipt"]
                measured = read_json(ws.path(receipt["path"]))
                self.assertEqual(measured["observation"], EVENT)
                # The project can integrate an existing kernel by modifying its caller alone.
                source_file = repo / "entry.go"
                previous = source_file.read_text()
                source_file.write_text(previous.replace("return core(x)", "v := core(x); return v"))
                ws.git("add", "entry.go")
                wrapper = {**plan, "parent_tree": result, "write_paths": ["entry.go"]}
                wrapper_path = root / "wrapper.json"
                write_json(wrapper_path, wrapper)
                with patch("plan9_resources.load_plan", return_value=wrapper):
                    trial = run(ws, wrapper_path, ws.index_tree(repo), "wrapper", qemu)
                    self.assertEqual(trial["status"], "passed")
                source_file.write_text(previous)
                ws.git("add", "entry.go")
                next_plan = {**plan, "parent_tree": result, "task_id": "additional-callers",
                             "functions": [{"id": "a"}, {"id": "b"}]}
                promotion = {"promotion_from": receipt,
                             "promotion_targets": {k: ENTRY["implementation"] for k in ("a", "b")}}
                self.assertEqual(configure(ws, {"first_entry_version": 1}, next_plan, promotion), promotion)
                placed = {**next_plan, **promotion}
                del placed["first_entry"]
                actual = {"retained": [{"function_id": k, "target": ENTRY["implementation"]} for k in ("a", "b")]}
                check_placement(ws, placed, actual, result)
                with self.assertRaisesRegex(WorkspaceError, "each declared source"):
                    check_placement(ws, placed, {"retained": actual["retained"][:1]}, result)
                (repo / "core_arm64.s").write_text(source + "\nTEXT ·other(SB), NOSPLIT, $0-0\n    RET\n")
                ws.git("add", "core_arm64.s")
                unrelated = {**placed, "promotion_targets": {"a": ENTRY["implementation"],
                                                            "b": {"file": "core_arm64.s", "symbol": "·other"}}}
                with self.assertRaisesRegex(WorkspaceError, "Promoted code must"):
                    check_placement(ws, unrelated, actual, ws.index_tree(repo))
                with self.assertRaisesRegex(WorkspaceError, "another resource plan"):
                    configure(ws, {"first_entry_version": 1}, {**next_plan, "parent_tree": base}, promotion)
                with self.assertRaisesRegex(WorkspaceError, "conditions differ"):
                    validate(ws, plan, plan_ref, receipt, result, {"assembler_sha256": "changed"})

                (repo / "core_arm64.s").write_text(source.replace("ADD $1, R0", "ADD $3, R0"))
                ws.git("add", "core_arm64.s")
                with self.assertRaisesRegex(WorkspaceError, "test failed"):
                    run(ws, plan_path, ws.index_tree(repo), "bad", qemu)
                self.assertFalse((root / "bad/first-entry.json").exists())
                failure = read_json(root / "bad/failure.json")
                self.assertEqual(failure["result_tree"], ws.index_tree(repo))
                self.assertIn("tested.patch", failure["files"])
                with self.assertRaisesRegex(WorkspaceError, "another resource plan"):
                    configure(ws, {"first_entry_version": 1}, next_plan,
                              {**promotion, "promotion_from": ref(ws, root / "bad/failure.json")})

                (root / "out/differential.jsonl").write_text("changed")
                with self.assertRaisesRegex(WorkspaceError, "digest mismatch"):
                    configure(ws, {"first_entry_version": 1}, next_plan, promotion)


class WritableEntryTest(unittest.TestCase):
    def test_write_contract_cannot_use_a_shared_or_unchecked_pilot(self):
        from plan9_first_entry import check_writable_fixture, requires_writable_fixture

        source = {"id": "xor", "resources": {"templates": [{"id": "xor-vector", "status": "use"}]}}
        kernel = {"id": "xor-vector", "kind": "kernel", "writable_slices": True}
        observed = {"xor": {"templates": {"candidates": [kernel]}}}
        plan = {"functions": [source], "first_entry": ENTRY, "inputs": []}
        for task in ({"first_entry_version": 1}, {}):
            with self.subTest(task=task), self.assertRaisesRegex(WorkspaceError, "writable_fixture"):
                check_writable_fixture(None, task, plan, observed)
        kernel["writable_slices"] = False
        check_writable_fixture(None, {}, plan, observed)
        del kernel["writable_slices"]
        self.assertTrue(requires_writable_fixture(None, source, observed["xor"]))
        kernel["writable_slices"] = False
        source["resources"]["blocks"] = [{"id": "bitbuf-commit-le64", "status": "use"}]
        self.assertTrue(requires_writable_fixture(None, source, observed["xor"]))
        manifest = {"path": "frozen.json", "sha256": "0" * 64}
        plan["first_entry"] = {**ENTRY, "writable_fixture": manifest}
        plan["inputs"] = [manifest]
        with patch("plan9_tests.verify_writable_fixture", return_value="different-source"), self.assertRaisesRegex(
                WorkspaceError, "another source"):
            check_writable_fixture(None, {}, plan, observed)

    def test_writable_success_must_come_from_the_same_named_differential(self):
        entry = {**ENTRY, "test": "TestEntry/sample", "writable_fixture": {"path": "case.json"}}
        name = entry["test"]
        with tempfile.TemporaryDirectory() as temp:
            log = Path(temp) / "events"
            for witness in ("TestEntry", "TestEntry/other", name):
                rows = [{"Action": "run", "Test": name}, {"Action": "output", "Test": name,
                        "Output": "PLAN9_FIRST_ENTRY " + json.dumps(EVENT)},
                        {"Action": "output", "Test": witness, "Output": "  fixture_test.go:55: PLAN9_WRITABLE_OK\n"},
                        {"Action": "pass", "Test": name}, {"Action": "pass"}]
                log.write_text("\n".join(map(json.dumps, rows)))
                if witness == name:
                    self.assertEqual(observed(log, entry), EVENT)
                else:
                    with self.assertRaisesRegex(WorkspaceError, "independent writable fixture"):
                        observed(log, entry)


if __name__ == "__main__":
    unittest.main()
