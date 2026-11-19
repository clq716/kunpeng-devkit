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


if __name__ == "__main__":
    unittest.main()
