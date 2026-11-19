"""Run real generator subprocesses and the automatic SVE queue without a model service."""

from contextlib import redirect_stderr, redirect_stdout
import hashlib
from io import StringIO
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from plan9_sve_execution import after_inspect, command, read_attempt, start, validate_attempts, word_scope
from plan9_tasks import PLAN_PATH
from plan9_workspace import WorkspaceError, read_json, ref, verify_ref, write_json


class GenerationCommand(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="plan9-generation-command-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.ws = SimpleNamespace(
            env=dict(os.environ),
            path=lambda value: (self.root / value).resolve(),
            relative=lambda value: Path(value).resolve().relative_to(self.root).as_posix(),
        )

    def test_progress_intervals_keep_one_process_and_preserve_input_and_output(self):
        payload = b"one request\n\x00remaining input"
        program = """
import json, os, sys, time
from pathlib import Path
request = sys.stdin.buffer.read()
pid = os.getpid()
with Path('starts').open('a') as stream:
    stream.write(str(pid) + '\\n')
print(json.dumps({'type': 'started', 'pid': pid, 'input': request.hex()}), flush=True)
print('child diagnostic', file=sys.stderr, flush=True)
time.sleep(0.12)
print(json.dumps({'type': 'finished', 'pid': pid}), flush=True)
"""
        steps = []
        diagnostic, parent_output = StringIO(), StringIO()
        with patch("plan9_sve_execution.PROGRESS_INTERVAL_SECONDS", 0.02), \
                patch("plan9_sve_execution.subprocess.Popen", wraps=subprocess.Popen) as launch, \
                redirect_stderr(diagnostic), redirect_stdout(parent_output):
            output = command(self.ws, self.root, "model", [sys.executable, "-c", program], steps,
                             stdin=payload)

        self.assertEqual(launch.call_count, 1)
        self.assertEqual(parent_output.getvalue(), "")
        self.assertGreaterEqual(len(diagnostic.getvalue().splitlines()), 2)
        events = [json.loads(line) for line in output.read_text().splitlines()]
        self.assertEqual([row["type"] for row in events], ["started", "finished"])
        self.assertEqual(events[0]["input"], payload.hex())
        self.assertEqual(events[0]["pid"], events[1]["pid"])
        self.assertEqual((self.root / "starts").read_text().splitlines(), [str(events[0]["pid"])])
        self.assertEqual(len(steps), 1)
        self.assertEqual(steps[0]["exit_code"], 0)
        self.assertEqual(verify_ref(self.ws, steps[0]["stdout"]), output)
        self.assertEqual(verify_ref(self.ws, steps[0]["stderr"]).read_text(), "child diagnostic\n")

    def test_nonzero_exit_after_progress_keeps_logs_and_failed_receipt(self):
        program = """
import sys, time
print('partial generation output', flush=True)
time.sleep(0.12)
print('generation rejected', file=sys.stderr, flush=True)
raise SystemExit(7)
"""
        steps = []
        diagnostic = StringIO()
        with patch("plan9_sve_execution.PROGRESS_INTERVAL_SECONDS", 0.02), redirect_stderr(diagnostic):
            with self.assertRaisesRegex(WorkspaceError, "generate exited 7"):
                command(self.ws, self.root, "generate", [sys.executable, "-c", program], steps)

        self.assertGreaterEqual(len(diagnostic.getvalue().splitlines()), 2)
        self.assertEqual(len(steps), 1)
        self.assertEqual(steps[0]["exit_code"], 7)
        self.assertEqual(verify_ref(self.ws, steps[0]["stdout"]).read_text(), "partial generation output\n")
        self.assertEqual(verify_ref(self.ws, steps[0]["stderr"]).read_text(), "generation rejected\n")


@unittest.skipUnless(shutil.which("go") and (shutil.which("clang") or shutil.which("llvm-mc")),
                     "Locked Go and ARM encoder required")
class SVEExecution(unittest.TestCase):
    def setUp(self):
        from test_plan9_declared_sve import DeclaredSVE

        self.case = DeclaredSVE()
        self.case.setUp()
        self.addCleanup(self.case.doCleanups)
        self.ws = self.case.ws
        self.plan = self.case.activate(self.case.handoff(self.case.declaration))
        self.active = ref(self.ws, PLAN_PATH)
        self.model = self.case.root / "offline-opencode"
        self.env_patch = patch.dict(os.environ, {"PLAN9_SVE_OPENCODE": str(self.model)})
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)

    def install_model(self, *, new_forms=False):
        body = {
            "asm": '#include "textflag.h"\nTEXT ·{{FUNCTION}}(SB), NOSPLIT, $0-16\n'
                   '    MOVD dst+0(FP), R0\n    MOVD src+8(FP), R1\n    MOVD $1, R2\n    MOVD ZR, R3\n'
                   '    // SVE: whilelo p0.b, x3, x2\n    // SVE: ld1b {z0.b}, p0/z, [x1, x3]\n'
                   '    // SVE: st1b {z0.b}, p0, [x0, x3]\n    RET\n',
            "go": "package {{PACKAGE}}\nfunc {{FUNCTION}}(dst, src *byte)\n",
        }
        if new_forms:
            # Valid SVE forms for which the catalog has no native lowering.
            body["asm"] = ('#include "textflag.h"\nTEXT ·{{FUNCTION}}(SB), NOSPLIT, $0-8\n'
                           '    MOVD dst+0(FP), R0\n    // SVE: ptrue p0.b, vl1\n'
                           '    // SVE: dup z0.b, #0\n    // SVE: st1b {z0.b}, p0, [x0]\n    RET\n')
            body["go"] = "package {{PACKAGE}}\nfunc {{FUNCTION}}(dst *byte)\n"
        event = {"type": "text", "part": {"text": json.dumps(body)}}
        self.model.write_text("#!/usr/bin/env python3\nimport json, os, sys\nfrom pathlib import Path\n"
                              "assert os.environ['PLAN9_SVE_MODEL_CHILD'] == '1'\n"
                              "assert json.loads(os.environ['OPENCODE_CONFIG_CONTENT'])['permission'] == {'*':'deny'}\n"
                              "assert 'function_id' in Path(sys.argv[sys.argv.index('--file')+1]).read_text()\n"
                              "print(" + repr(json.dumps(event)) + ")\n")
        self.model.chmod(0o755)

    def test_missing_model_then_resume_assembles_word_and_preserves_sources(self):
        failed, = start(self.ws, self.active, self.plan)["jobs"]
        self.assertEqual(failed["status"], "generation_failed")
        receipt = read_attempt(self.ws, failed["receipt"])
        self.assertEqual(read_json(verify_ref(self.ws, receipt["job"]))["region"]["region_id"], "copy-out")
        self.assertIn("No such file", verify_ref(self.ws, receipt["commands"][0]["stderr"]).read_text())
        self.assertEqual(start(self.ws, self.active, self.plan)["jobs"], [failed])
        self.install_model()
        result = start(self.ws, self.active, self.plan, retry=True)
        made, = result["jobs"]
        receipt = read_attempt(self.ws, made["receipt"])
        self.assertEqual(result["errors"], [])
        self.assertNotIn("error", receipt.keys(), receipt.get("error"))
        self.assertEqual(made["status"], "generated")
        manifest = read_json(verify_ref(self.ws, receipt["manifest"]))
        self.assertIn(manifest["encoding"]["mode"], {"native", "word"})
        if manifest["encoding"]["mode"] == "word":
            self.assertEqual(manifest["encoding"]["probe"]["status"], "unsupported")
            self.assertIn("WORD", next(verify_ref(self.ws, f) for f in made["outputs"] if f["path"].endswith(".s")).read_text())
        self.assertEqual(validate_attempts(self.ws, self.active, self.plan)["jobs"], [made])
        self.assertEqual(self.ws.git("status", "--porcelain"), "")
        self.assertEqual((self.case.original / self.case.filename).read_text(), self.case.text)
        verify_ref(self.ws, receipt["commands"][-1]["stdout"]).write_text("{}")
        with self.assertRaisesRegex(WorkspaceError, "digest mismatch"):
            validate_attempts(self.ws, self.active, self.plan)

    def test_changed_catalog_refreshes_current_generation_with_discoveries_intact(self):
        self.install_model()
        before, = start(self.ws, self.active, self.plan)["jobs"]
        from plan9_resources import catalog_identity
        changed = {**catalog_identity(), "example-template-update": "fixture-current-digest"}
        with patch("plan9_sve_execution.catalog_identity", return_value=changed), \
                patch("plan9_resources.catalog_identity", return_value=changed):
            with self.assertRaisesRegex(WorkspaceError, "Missing automatic"):
                validate_attempts(self.ws, self.active, self.plan)
            after, = start(self.ws, self.active, self.plan)["jobs"]
            self.assertEqual(after["status"], "generated")
            self.assertNotEqual(before["receipt"], after["receipt"])
            self.assertEqual(after["region_id"], before["region_id"])
            self.assertEqual(validate_attempts(self.ws, self.active, self.plan)["jobs"], [after])

    def test_explicit_word_scopes_preserve_same_package_unit_boundaries(self):
        (self.case.repo / "go.mod").write_text("module example.test/demo\n")
        self.ws.git("add", "go.mod")
        tree = self.ws.git("write-tree")
        observed = self.plan["functions"][0]
        inspection = {"parent_tree": tree, "task_id": "copy"}
        exact = "example.test/demo:copy"
        other = "example.test/demo:copy-extra"
        restricted = {"allowed": True, "scopes": [other, exact]}
        self.assertEqual(word_scope(self.ws, self.plan, inspection, observed, {}, restricted), exact)
        self.assertIsNone(word_scope(self.ws, self.plan, inspection, observed, {}, {**restricted, "scopes": [other]}))
        explicit = {**self.plan, "tasks": [{**self.plan["tasks"][0], "word_scopes": {observed["id"]: other}}]}
        self.assertEqual(word_scope(self.ws, explicit, inspection, observed, {}, restricted), other)
        self.assertIsNone(word_scope(self.ws, explicit, inspection, observed, {}, {"allowed": False}))

    def test_unknown_native_forms_probe_real_dialects_before_word(self):
        self.install_model(new_forms=True)
        result = start(self.ws, self.active, self.plan)
        job, = result["jobs"]
        receipt = read_attempt(self.ws, job["receipt"])
        if job["status"] == "generation_failed":
            # A native-capable compiler can require mappings for these specific operands.
            step = receipt["commands"][-1]
            err = read_json(verify_ref(self.ws, step["stderr"]))
            self.assertEqual(err["code"], "needs_model_native_lowering", err)
            self.assertTrue(any(row["dialect_probe"]["exit_code"] == 0 for row in err["probe"]["attempts"]))
        else:
            encoding = read_json(verify_ref(self.ws, receipt["manifest"]))["encoding"]
            self.assertEqual(encoding["mode"], "word")
            self.assertEqual(encoding["verified_word_rows"], 3)
            self.assertTrue(all(row["dialect_opcode_rejected"] for row in encoding["probe"]["attempts"]))

    def test_later_inspection_retains_earlier_real_generation_and_sibling_failures(self):
        self.install_model()
        previous = start(self.ws, self.active, self.plan)
        self.assertEqual(previous["status"], "generated", previous)
        source = {"file": self.case.filename, "goarch": "amd64",
                  "sha256": hashlib.sha256(self.case.text.encode()).hexdigest()}
        semantic = self.case.root / "extra-region.json"
        write_json(semantic, {"schema_version": 1, "function_id": self.case.name, "source": source,
                              "regions": [{"id": "second-region", "source_lines": [2], "sve": "Bounded reads"}]})
        self.model.unlink()
        second = self.case.inspect("extra", semantics=ref(self.ws, semantic))
        after_inspect(self.ws, self.active, self.plan, second)
        fresh = self.case.inspect("narrow", query="unrelated")
        result = after_inspect(self.ws, self.active, self.plan, fresh)
        self.assertEqual({row["region_id"] for row in result["jobs"]}, {"copy-out", "second-region"})
        self.assertEqual(len(result["errors"]), 0, result)
        scoped = next(r for r in result["jobs"] if r["region_id"] == "second-region")
        self.assertEqual(read_attempt(self.ws, scoped["receipt"])["semantics"], ref(self.ws, semantic))
        self.assertEqual(next(r["status"] for r in result["jobs"] if r["region_id"] == "second-region"), "generation_failed")
        # The independent successful work remains usable while a sibling lacks a model.
        self.assertEqual(next(r["status"] for r in result["jobs"] if r["region_id"] == "copy-out"), "generated")
