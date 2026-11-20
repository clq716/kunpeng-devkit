"""Exercise target capture and OpenCode model identity across actual subprocess boundaries."""

from pathlib import Path
import json
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[2] / "migration/source-migration/go-kunpeng-migration/scripts"
sys.path.insert(0, str(SCRIPTS))
import plan9_runtime as rt
from plan9_sve_execution import command, invoke_model
from plan9_workspace import WorkspaceError


class RuntimeBinding(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.model = {"providerID": "example", "id": "test/model", "variant": "high"}
        self.export = {"info": {"id": "ses_parent", "model": self.model},
                       "messages": [{"id": "msg_parent", "type": "assistant", "model": self.model}]}
        self.binary = self.root / "opencode"
        self.binary.write_text("#!/usr/bin/env python3\nimport json,sys,os\n"
                               "assert sys.argv[1:5] == ['--standalone','session','export','--sanitize']\n"
                               "print(open(os.environ['OPENCODE_TEST_EXPORT']).read())\n")
        self.binary.chmod(0o755)
        self.saved_export = self.root / "export.json"
        self.saved_export.write_text(json.dumps(self.export))
        env = patch.dict(os.environ, {"PLAN9_SVE_OPENCODE": str(self.binary),
                                     "OPENCODE_TEST_EXPORT": str(self.saved_export)})
        env.start()
        self.addCleanup(env.stop)

    def target(self):
        words = [(1 << 1) | (1 << 7) | (1 << 22), 0]
        return {"hwcap": words, "sve_vl_bytes": 32, **rt.capabilities(words, 32)}

    def workspace(self):
        class CommandWorkspace:
            root = self.root
            repo = self.root
            env = os.environ.copy()
            def path(self, value):
                return Path(value)
            def relative(self, value):
                return Path(value).relative_to(self.root).as_posix()
        return CommandWorkspace()

    def test_generated_source_requires_an_attested_worker_on_the_sealed_model(self):
        with patch.object(rt, "measured_target", self.target):
            reference = rt.capture(self.root, "ses_parent")
        self.binary.write_text("#!/usr/bin/env python3\nimport sys, json, os\n"
                               "if '--help' in sys.argv: print('  --standalone  private server')\n"
                               "elif 'export' in sys.argv: print(open(os.environ['OPENCODE_TEST_EXPORT']).read())\n"
                               "else:\n"
                               " assert sys.argv[1:7] == ['--standalone','run','--format','json','--model','example/test/model#high']\n"
                               " print(json.dumps({'type':'text','sessionID':'ses_child',"
                               "'part':{'messageID':'msg_source','text':'candidate'}}))\n")
        self.export["info"]["id"] = "ses_child"
        self.export["messages"][0]["id"] = "msg_source"
        self.saved_export.write_text(json.dumps(self.export))
        job = {"runtime_context": reference, "commands": []}
        invoke_model(self.workspace(), self.root, job, self.root / "request.txt")
        self.assertEqual(job["model_execution"]["model"], self.model)
        self.assertIn("--model", job["commands"][0]["argv"])
        self.export["messages"][0]["model"] = self.export["info"]["model"] = {"providerID": "other", "id": "free"}
        self.saved_export.write_text(json.dumps(self.export))
        another = self.root / "second"
        another.mkdir()
        with self.assertRaisesRegex(rt.ModelServiceError, "does not match"):
            invoke_model(self.workspace(), another, {"runtime_context": reference, "commands": []}, another / "request.txt")
        with self.assertRaisesRegex(rt.ModelServiceError, "blocked"):
            invoke_model(self.workspace(), another, {"runtime_context": reference, "commands": []}, another / "request.txt")

    def test_target_and_parent_are_immutable(self):
        with patch.object(rt, "measured_target", self.target):
            identity = rt.capture(self.root, "ses_parent")
            self.assertEqual(identity, rt.capture(self.root, "ses_parent"))
        record = rt.run_context(self.root, identity)[1]
        self.assertEqual(record["target"]["features"], ["asimd", "crc32", "sve"])
        self.assertIn("sve2", record["target"]["unsupported_features"])
        self.assertEqual(rt.model_selector(record["parent"]["model"]), "example/test/model#high")
        self.assertNotIn("text", record["parent"])
        bogus = {"path": identity["path"], "sha256": "0" * 64}
        with self.assertRaisesRegex(WorkspaceError, "differs"):
            rt.run_context(self.root, bogus)
        self.export["messages"][0]["model"] = {"id": "default-free", "providerID": "other"}
        self.saved_export.write_text(json.dumps(self.export))
        with self.assertRaisesRegex(rt.ModelServiceError, "disagree"):
            rt.session_model("ses_parent", binary=str(self.binary))

    def test_remote_target_probe_can_be_bound_without_probing_the_controller(self):
        import plan9_first_entry
        import plan9_loop_compare
        from types import SimpleNamespace

        target = {**self.target(), "machine": "aarch64", "system": "Linux", "node": "target.example",
                  "boot_id": "fixture-boot", "release": "fixture-kernel"}
        with tempfile.TemporaryDirectory() as remote:
            probe = Path(remote) / "native.json"
            with patch.object(rt, "measured_target", return_value=target):
                produced = rt.write_target_receipt(probe)
            with patch.object(rt, "measured_target", side_effect=AssertionError("probed controller CPU")):
                reference = rt.capture(self.root, "ses_parent", probe)
            _, frozen = rt.run_context(self.root, reference)
            self.assertEqual(frozen["target"], target)
            self.assertEqual(frozen["target_receipt"]["sha256"], produced["sha256"])
            archived = self.root / frozen["target_receipt"]["path"]
            self.assertEqual(archived.read_bytes(), probe.read_bytes())
        # The original target file has been removed; the run keeps its own immutable evidence.
        with patch.object(rt, "measured_target", return_value={**target, "sve_vl_bytes": 16}):
            with self.assertRaisesRegex(WorkspaceError, "same SVE VL"):
                plan9_first_entry.run_trial(self.workspace(), None, {"runtime_context": reference}, None,
                                            None, None, None, None)
            spec = self.root / "spec.json"
            spec.write_text("{}")
            with patch.object(plan9_loop_compare, "load", return_value={}), patch.object(
                    plan9_loop_compare, "runtime_evidence", return_value=(reference, frozen)):
                with self.assertRaisesRegex(WorkspaceError, "frozen migration target"):
                    plan9_loop_compare.run(self.workspace(), SimpleNamespace(spec=spec))
        archived.write_bytes(archived.read_bytes() + b" ")
        with self.assertRaisesRegex(WorkspaceError, "original target probe"):
            rt.run_context(self.root, reference)

    def test_authored_feature_list_cannot_replace_remote_probe(self):
        fake = self.root / "features.json"
        fake.write_text(json.dumps({"features": ["sve"], "sve_vl_bytes": 32}))
        with self.assertRaisesRegex(WorkspaceError, "original"):
            rt.capture(self.root, "ses_parent", fake)

    def test_source_output_identifies_worker_and_actual_model(self):
        raw = self.root / "model.stdout"
        raw.write_text(json.dumps({"type": "text", "sessionID": "ses_child",
                                   "part": {"messageID": "msg_source", "text": "candidate"}}))
        self.export["info"]["id"] = "ses_child"
        self.export["messages"][0]["id"] = "msg_source"
        self.saved_export.write_text(json.dumps(self.export))
        parent = {"session": "ses_parent", "model": self.model}
        session, messages = rt.source_session(raw)
        worker = rt.session_model(session, binary=str(self.binary), message_ids=messages)
        rt.verify_worker(raw, worker, parent)
        worker["model"] = {"providerID": "test", "id": "default-free"}
        with self.assertRaisesRegex(rt.ModelServiceError, "does not match"):
            rt.verify_worker(raw, worker, parent)

    def test_missing_vl_and_missing_auxv_stay_unknown(self):
        states = rt.capabilities([1 << 22, None], None)
        self.assertIn("sve", states["unknown_features"])
        self.assertIn("sve2", states["unknown_features"])
        self.assertNotIn("sve", states["unsupported_features"])

    def test_provider_error_event_blocks_siblings_and_can_recover(self):
        with patch.object(rt, "measured_target", self.target):
            reference = rt.capture(self.root, "ses_parent")
        steps = []
        work = self.workspace()
        # OpenCode emits structured errors in stdout even when stderr is empty.
        error = {"type": "error", "error": {"type": "provider.free-limit", "status": 429}}
        program = "import sys; print(" + repr(json.dumps(error)) + "); sys.exit(1)"
        path = self.root / "model.stdout"
        with self.assertRaisesRegex(rt.ModelServiceError, "HTTP 429"):
            with rt.model_service(self.root, reference, path):
                command(work, self.root, "model", [sys.executable, "-c", program], steps)
        self.assertEqual(len(steps), 1)
        self.assertEqual(steps[0]["exit_code"], 1)
        with self.assertRaisesRegex(rt.ModelServiceError, "blocked"):
            with rt.model_service(self.root, reference, path):
                self.fail("A second worker started before the service was restored")
        rt.resume_service(self.root)
        with rt.model_service(self.root, reference, path):
            pass
        directory = rt.model_gate_dir(self.root, reference)
        self.assertTrue((directory / "recovered-1.json").is_file())
        self.assertTrue((directory / "verified.json").is_file())


if __name__ == "__main__":
    unittest.main()
