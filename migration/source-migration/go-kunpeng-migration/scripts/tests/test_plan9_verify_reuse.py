"""Exercise same-run build and assertion reuse with synthetic command outputs."""

from collections import Counter
from copy import deepcopy
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import plan9_verify as verifier
from plan9_workspace import Workspace, WorkspaceError, ref, sha256_file, write_json


ARM64_ELF = b"\x7fELF\x02\x01" + b"\0" * 12 + b"\xb7\0"


class VerificationReuseTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="plan9-verify-reuse-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        project = self.root / "candidate"
        subprocess.run(["git", "init", "-q", project], check=True)
        self.workspace = Workspace(self.root, project)
        (project / "entry.go").write_text("package fixture\n", encoding="utf-8")
        self.workspace.git("add", "entry.go")
        self.workspace.git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                           "commit", "-qm", "base")
        base = self.workspace.git("rev-parse", "HEAD")

        self.go = self.root / "go-fixture"
        self.go.write_text("locked Go identity\n", encoding="utf-8")
        self.tools = self.root / "tools"
        self.tools.mkdir()
        (self.tools / "asm").write_text("locked assembler identity\n", encoding="utf-8")
        self.driver = self.root / "driver-fixture"
        self.driver.write_text("pinned driver input\n", encoding="utf-8")
        driver_details = {"argv": [str(self.driver), "@BINARY@", "@EVIDENCE_DIR@"],
                          "artifacts": ["proof.txt"], "inputs": [ref(self.workspace, self.driver)]}
        checks = [
            ("differential", "differential", "TestCopy", {}),
            ("different-test", "specialty", "TestBoundary", {}),
            ("different-tags", "specialty", "TestCopy", {"build_args": ["-tags=other"]}),
            ("dispatch", "dispatch", "TestCopy", {}),
            ("forced-first", "specialty", "TestCopy", {"test_args": ["-test.count=1"]}),
            ("forced-second", "specialty", "TestCopy", {"test_args": ["-test.count=1"]}),
            ("coverage", "coverage", None, driver_details),
            ("performance", "performance", None, driver_details),
        ]
        self.test_names = {name: test for name, _, test, _ in checks if test}
        self.proposal = self.root / "proposal.json"
        self.spec = self.root / "spec.json"
        self.output = self.root / "verification.json"
        write_json(self.proposal, {"schema_version": 1, "base_commit": base,
                                   "result_tree": self.workspace.commit_tree(base), "required_checks": [
                                       {"id": name, "kind": kind, **({"tests": [test]} if test else {})}
                                       for name, kind, test, _ in checks]})
        write_json(self.spec, {"schema_version": 1, "go": {"path": str(self.go), "sha256": sha256_file(self.go)},
                               "env": {"GOENV": "off", "CGO_ENABLED": "0"},
                               "checks": {name: {"package": ".", **details}
                                          for name, _, _, details in checks}})
        self.commands = []

    def synthetic_command(self, argv, cwd, env, log, timeout):
        name = log.parent.name
        if argv[1] == "env":
            phase = "env"
            write_json(log, {"GOOS": "linux", "GOARCH": env["GOARCH"], "GOENV": "off",
                             "GOTOOLDIR": str(self.tools)})
        elif argv[1:3] == ["test", "-c"]:
            phase = "build"
            binary = Path(argv[argv.index("-o") + 1])
            binary.write_bytes(ARM64_ELF + name.encode())
            binary.chmod(0o755)
            log.write_text("build fixture\n", encoding="utf-8")
        elif argv[1:3] == ["tool", "test2json"]:
            phase = "test"
            test = self.test_names[name]
            self.assertIn("-test.run=^" + test + "$", argv)
            log.write_text("\n".join(map(json.dumps, [
                {"Action": "run", "Test": test}, {"Action": "pass", "Test": test}, {"Action": "pass"},
            ])) + "\n", encoding="utf-8")
        else:
            phase = "driver"
            self.assertEqual(argv[0], str(self.driver))
            (Path(argv[2]) / "proof.txt").write_text(name, encoding="utf-8")
            log.write_text("driver fixture\n", encoding="utf-8")
        self.commands.append((name, phase, argv))
        return 0

    def verify(self):
        with patch.object(verifier.platform, "machine", return_value="aarch64"), \
                patch.object(verifier, "run_command", side_effect=self.synthetic_command):
            receipt = verifier.verify(self.workspace, self.proposal, self.spec, self.output)
        self.assertEqual(receipt["status"], "pass", receipt)
        return receipt

    def test_reuses_only_the_matching_build_and_assertion(self):
        receipt = self.verify()
        self.assertEqual(Counter(phase for _, phase, _ in self.commands),
                         {"env": 1, "build": 2, "test": 5, "driver": 2})
        checked = {result["id"]: result for result in receipt["checks"]}
        leader = checked["differential"]
        self.assertEqual(checked["dispatch"]["argv"], leader["argv"])
        self.assertEqual(checked["dispatch"]["reused"],
                         {"env": "differential", "build": "differential", "test": "differential"})
        self.assertEqual(checked["dispatch"]["binary"]["sha256"], leader["binary"]["sha256"])
        self.assertNotEqual(checked["dispatch"]["binary"]["path"], leader["binary"]["path"])
        copied = self.root / checked["dispatch"]["binary"]["path"]
        self.assertTrue(copied.stat().st_mode & 0o111)
        self.assertNotEqual(copied.stat().st_ino, (self.root / leader["binary"]["path"]).stat().st_ino)
        for name in ("different-test", "forced-first", "forced-second", "coverage", "performance"):
            self.assertEqual(checked[name]["reused"], {"env": "differential", "build": "differential"})
        self.assertEqual(checked["different-tags"]["reused"], {"env": "differential"})
        self.assertEqual(checked["forced-first"]["argv"], checked["forced-second"]["argv"])
        verifier.validate_receipt(self.workspace, self.proposal, self.output)

    def test_declared_build_outputs_are_revalidated_with_the_receipt(self):
        names = ["file-build", "dir-build", "no-output"]
        checks = [{"id": name, "kind": "arm64_build"} for name in names]
        proposal, spec = (json.loads(path.read_text()) for path in (self.proposal, self.spec))
        proposal["required_checks"] = checks
        spec["checks"] = {name: {"args": ["."]} for name in names}
        spec["checks"]["file-build"]["output"] = "app"
        spec["checks"]["dir-build"]["output"] = "bin/"
        self.proposal, self.spec = self.root / "build-proposal.json", self.root / "build-spec.json"
        write_json(self.proposal, proposal)
        write_json(self.spec, spec)
        def command(argv, cwd, env, log, timeout):
            if argv[1] == "env":
                return self.synthetic_command(argv, cwd, env, log, timeout)
            self.assertEqual(argv[1:3], ["build", "-o"])
            if log.parent.name == "file-build":
                Path(argv[3]).write_bytes(b"app")
            elif log.parent.name == "dir-build":
                for filename in ("one", "two"):
                    (Path(argv[3]) / filename).write_bytes(filename.encode())
            log.write_text("ok\n")
            return 0

        with patch.object(verifier, "run_command", side_effect=command):
            receipt = verifier.verify(self.workspace, self.proposal, self.spec, self.output)
        self.assertEqual(receipt["status"], "pass", receipt)
        def validate(path=self.output):
            verifier.validate_receipt(self.workspace, self.proposal, path)
        validate()
        self.assertNotIn("build_outputs", receipt["checks"][2])
        original = deepcopy(receipt)
        del original["checks"][0]["build_outputs"]
        legacy = self.root / "legacy-build.json"
        write_json(legacy, original)
        with self.assertRaisesRegex(WorkspaceError, "unrecorded"):
            validate(legacy)

        evidence = self.root / receipt["evidence_dir"]
        file = evidence / "file-build" / "app"
        file.unlink()
        with self.assertRaisesRegex(WorkspaceError, "Missing"):
            validate()
        file.write_bytes(b"different")
        with self.assertRaisesRegex(WorkspaceError, "outputs differ"):
            validate()
        file.write_bytes(b"app")
        directory = evidence / "dir-build" / "bin"
        for name, action in (("one", "remove"), ("two", "change"), ("extra", "add")):
            with self.subTest(action=action):
                member = directory / name
                if action == "remove":
                    member.unlink()
                else:
                    member.write_bytes(b"different")
                with self.assertRaisesRegex(WorkspaceError, "outputs differ"):
                    validate()
                if action == "add":
                    member.unlink()
                else:
                    member.write_bytes(name.encode())
        validate()

    def test_build_output_cannot_shadow_its_own_verification_logs(self):
        checks = {"build": {"id": "build", "kind": "amd64_build"}}
        spec = json.loads(self.spec.read_text())
        for output in ("run.log", "go-env.json", "go-env.json/nested"):
            with self.subTest(output=output), self.assertRaisesRegex(WorkspaceError, "verification logs"):
                spec["checks"] = {"build": {"args": ["."], "output": output}}
                verifier.load_spec(spec, checks)

    def test_publish_rejects_wrong_reuse_owner(self):
        receipt = self.verify()
        for operation, owner in (("test", "different-test"), ("build", "different-tags")):
            with self.subTest(operation=operation):
                forged = deepcopy(receipt)
                dispatch = next(item for item in forged["checks"] if item["id"] == "dispatch")
                dispatch["reused"][operation] = owner
                altered = self.root / ("altered-" + operation + ".json")
                write_json(altered, forged)
                with self.assertRaisesRegex(WorkspaceError, "Reused " + operation + " evidence"):
                    verifier.validate_receipt(self.workspace, self.proposal, altered)

    def test_package_run_supplies_only_observed_assertions_in_the_same_configuration(self):
        context = patch.object(verifier.assertion_reuse, "native_context", return_value=["same test host"])
        context.start()
        self.addCleanup(context.stop)
        checks = [
            ("suite", "TestParser", {"test_args": ["-test.run=."], "reusable_result": True}),
            ("boundary", "TestParser/Boundary", {"reusable_result": True}),
            ("missing", "TestMissing", {}),
            ("skipped", "TestOptional", {}),
            ("race", "TestParser/Boundary", {"build_args": ["-race"]}),
            ("explicit", "TestParser/Boundary", {"test_args": ["-test.run=^TestParser$/^Boundary$"]}),
        ]
        proposal, spec = (json.loads(p.read_text()) for p in (self.proposal, self.spec))
        proposal["required_checks"] = [{"id": name, "kind": "differential", "tests": [test]}
                                       for name, test, _ in checks]
        spec["checks"] = {name: {"package": ".", **details} for name, _, details in checks}
        self.proposal, self.spec = self.root / "suite-proposal.json", self.root / "suite-spec.json"
        write_json(self.proposal, proposal)
        write_json(self.spec, spec)
        actual = []
        original = self.synthetic_command
        expected = {name: test for name, test, _ in checks}

        def execute(argv, cwd, env, log, timeout):
            if argv[1:3] != ["tool", "test2json"]:
                return original(argv, cwd, env, log, timeout)
            check = log.parent.name
            actual.append(check)
            names = [(expected[check], "pass")]
            if check == "suite":
                names.extend([("TestParser/Boundary", "pass"), ("TestOptional", "skip")])
            log.write_text("\n".join(json.dumps(event) for event in [
                *({"Test": name, "Action": action} for name, outcome in names for action in ("run", outcome)),
                {"Action": "pass"},
            ]) + "\n")
            return 0

        self.synthetic_command = execute
        receipt = self.verify()
        self.assertEqual(actual, ["suite", "missing", "skipped", "race", "explicit"])
        by_id = {item["id"]: item for item in receipt["checks"]}
        self.assertEqual(by_id["boundary"]["reused"]["test"], "suite")
        verifier.validate_receipt(self.workspace, self.proposal, self.output)
        actual.clear()
        retry = self.root / "suite-retry.json"
        with patch.object(verifier.platform, "machine", return_value="aarch64"), \
                patch.object(verifier, "run_command", side_effect=execute):
            receipt = verifier.verify(self.workspace, self.proposal, self.spec, retry, self.output)
        self.assertEqual(receipt["status"], "pass", receipt)
        self.assertEqual(actual, ["missing", "skipped", "race", "explicit"])
        verifier.validate_receipt(self.workspace, self.proposal, retry)

    def test_filtered_child_does_not_cover_the_parent_or_an_explicit_wider_run(self):
        source = "^TestParser$/^Boundary$"
        self.assertFalse(verifier.selector_covers(source, "^TestParser$", {}, ["TestParser"]))
        self.assertFalse(verifier.selector_covers(source, ".", {"test_args": ["-test.run=."]},
                                                   ["TestParser/Boundary"]))

    def test_check_existing_requires_the_requested_spec_and_original_evidence(self):
        verified = self.verify()
        cli = [sys.executable, "-B", verifier.__file__, "--work-dir", str(self.root),
               "--repo", str(self.workspace.repo), "check-existing", "--proposal", str(self.proposal),
               "--verification", str(self.output), "--spec"]

        def check(spec):
            return subprocess.run([*cli, str(spec)], capture_output=True, text=True)

        validated = check(self.spec)
        self.assertEqual(validated.returncode, 0, validated.stderr)
        self.assertEqual(json.loads(validated.stdout)["archived_checks"], len(verified["checks"]))
        changed = json.loads(self.spec.read_text())
        changed["checks"]["dispatch"]["test_args"] = ["-test.count=2"]
        more = self.root / "new-spec.json"
        write_json(more, changed)
        self.assertNotEqual(check(more).returncode, 0)
        (self.root / verified["checks"][0]["log"]["path"]).write_text("changed")
        self.assertNotEqual(check(self.spec).returncode, 0)

    def test_policy_decision_precedes_tracing_and_a_rejected_tree_does_not_launch_it(self):
        proposal = json.loads(self.proposal.read_text())
        proposal["performance_policy"] = {}
        self.proposal = self.root / "policy-proposal.json"
        write_json(self.proposal, proposal)
        for verdict, drivers in (("fail", ["performance"]), ("pass", ["performance", "coverage"])):
            with self.subTest(verdict=verdict):
                self.commands.clear()
                output = self.root / (verdict + ".json")
                with patch.object(verifier.platform, "machine", return_value="aarch64"), \
                        patch.object(verifier, "run_command", side_effect=self.synthetic_command), \
                        patch("plan9_performance_gate.performance_selection", return_value={"status": verdict}) as decision:
                    receipt = verifier.verify(self.workspace, self.proposal, self.spec, output)
                    decision.assert_called_once()
                self.assertEqual(receipt["status"], verdict, receipt)
                self.assertEqual([name for name, phase, _ in self.commands if phase == "driver"], drivers)
                self.assertEqual(receipt["checks"][-1]["status"], "blocked" if verdict == "fail" else "pass")
                self.assertTrue(all(row["elapsed_seconds"] >= 0 for row in receipt["checks"]))
    def test_retry_recovers_only_reproducible_passes_and_keeps_direct_provenance(self):
        spec = json.loads(self.spec.read_text())
        for name in ("differential", "different-test", "forced-first"):
            spec["checks"][name]["reusable_result"] = True
            spec["checks"][name]["inputs"] = [ref(self.workspace, self.driver)]
        self.spec = self.root / "resume-spec.json"
        write_json(self.spec, spec)
        self.assertion_run_number = 0
        outcomes = []

        def run_again(previous=None, *, fail=None, host="host-1", binary_changed=False):
            self.assertion_run_number += 1
            out = self.root / ("assertions-" + str(self.assertion_run_number) + ".json")
            actual = []

            def execute(argv, cwd, env, log, timeout):
                status = self.synthetic_command(argv, cwd, env, log, timeout)
                if binary_changed and argv[1:3] == ["test", "-c"]:
                    with Path(argv[argv.index("-o") + 1]).open("ab") as stream:
                        stream.write(b"changed linked implementation")
                if argv[1:3] == ["tool", "test2json"]:
                    actual.append(log.parent.name)
                    if fail == log.parent.name:
                        return 1
                return status

            with patch.object(verifier.platform, "machine", return_value="aarch64"), \
                    patch.object(verifier.assertion_reuse, "native_context", return_value=host), \
                    patch.object(verifier, "run_command", side_effect=execute):
                receipt = verifier.verify(self.workspace, self.proposal, self.spec, out, previous)
            outcomes.append({item["id"]: item for item in receipt["checks"]})
            if fail is None:
                self.assertEqual(receipt["status"], "pass", receipt.get("error"))
                verifier.validate_receipt(self.workspace, self.proposal, out)
            else:
                self.assertEqual(receipt["status"], "fail")
            return out, actual

        original, _ = run_again(fail="different-test")
        retry, actual = run_again(original)
        self.assertNotIn("differential", actual)
        self.assertIn("different-test", actual)
        self.assertIn("forced-first", actual)
        self.assertIn("dispatch", actual)  # no cross-run opt-in
        self.assertEqual(outcomes[-1]["differential"]["resumed_from"], ref(self.workspace, original))
        next_run, actual = run_again(retry)
        self.assertNotIn("differential", actual)
        self.assertNotIn("different-test", actual)
        self.assertEqual(outcomes[-1]["differential"]["resumed_from"], ref(self.workspace, original))
        self.assertEqual(outcomes[-1]["different-test"]["resumed_from"], ref(self.workspace, retry))

        _, actual = run_again(next_run, host="different ISA or VL")
        self.assertIn("differential", actual)
        self.assertIn("host", outcomes[-1]["differential"]["resume_miss"])
        _, actual = run_again(next_run, binary_changed=True)
        self.assertIn("differential", actual)
        self.assertIn("binary", outcomes[-1]["differential"]["resume_miss"])
        (self.root / outcomes[0]["differential"]["log"]["path"]).write_text("truncated")
        _, actual = run_again(next_run)
        self.assertIn("differential", actual)
        self.assertNotIn("different-test", actual)
        self.assertRaisesRegex(WorkspaceError, "digest mismatch", verifier.validate_receipt,
                               self.workspace, self.proposal, retry)

        spec["checks"]["different-test"]["env"] = {"TEST_MODE": "another"}
        self.spec = self.root / "changed-spec.json"
        write_json(self.spec, spec)
        _, actual = run_again(next_run)
        self.assertIn("different-test", actual)


if __name__ == "__main__":
    unittest.main()
