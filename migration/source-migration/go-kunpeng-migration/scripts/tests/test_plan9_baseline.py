from copy import deepcopy
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from plan9_baseline import record, validate_baseline
from plan9_scan import scan_parameters, select_files
from plan9_workspace import Workspace, WorkspaceError, ref, write_json


class BaselineReceiptTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="plan9-baseline-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.repo = self.root / "source"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q", self.repo], check=True)
        self.ws = Workspace(self.root, self.repo)
        source = self.repo / "host.go"
        source.write_text("package example\n", encoding="utf-8")
        self.ws.git("add", "host.go")
        self.ws.git("-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                    "commit", "-qm", "baseline")
        self.base = self.ws.git("rev-parse", "HEAD")
        self.original_tree = self.ws.commit_tree(self.base)
        source.write_text("package example\nconst DependencyChanged = true\n", encoding="utf-8")
        self.ws.git("add", "host.go")
        self.scanned_tree = self.ws.git("write-tree")

        route = self.json("source-routes.json", {"schema_version": 1, "files": []})
        inputs, exclusions = select_files(self.ws, self.scanned_tree, route)
        scanner = "/test/tools/devkit"
        log = self.file("scan/scan.log", "isolated scan summary\n")
        report = self.file("scan/reports/report.csv", "rule,source\n")
        self.scan = {
            "schema_version": 2, "base_commit": self.base, "source_tree": self.scanned_tree,
            "source_routes": route, "files": inputs, "excluded": exclusions, "exit_code": 0,
            "source_types": "go", "build_system": "other",
            "tool": {"path": scanner, "version": "test fixture", "sha256": "a" * 64},
            "scan_root": str(self.root), "view": "scan/source", "output": "scan/reports",
            "argv": [scanner, "porting", "src-mig", "-i", str(self.root / "scan/source"),
                     *scan_parameters("go", "other"), "-o", str(self.root / "scan/reports")],
            "log": log, "reports": [report],
        }
        self.scan_ref = self.json("scan/scan.json", self.scan)
        self.binary = self.file("evidence/core.test", b"\x7fELF\x02\x01" + b"\0" * 12 + b"\xb7\0fixture")
        self.samples = self.file("evidence/sample.txt", "BenchmarkEntry-4 10 42.5 ns/op\nPASS\n")
        self.measured = {
            "role": "original", "status": "measured", "measured_tree": self.original_tree,
            "host": {"system": "Linux", "machine": "aarch64", "node": "fixture", "release": "test"},
            "go": {"path": "/test/go/bin/go", "version": "go version go1.16.15 linux/arm64",
                   "sha256": "b" * 64},
            "binary": self.binary,
            "build": {"argv": ["/test/go/bin/go", "test", "-c"], "log": self.file("evidence/build.log", "")},
            "workloads": [{"id": "normal", "entry": "Entry", "benchmark": "BenchmarkEntry-4",
                           "conditions": "Pinned CPU and four processors", "argv": ["core.test", "-test.bench=Entry"],
                           "input": self.file("evidence/input.bin", b"fixture"), "samples": self.samples}],
        }

    def file(self, name, content):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content if isinstance(content, bytes) else content.encode("utf-8"))
        return ref(self.ws, path)

    def json(self, name, content):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        write_json(path, content)
        return ref(self.ws, path)

    def spec(self, results, *, scan=None, name="baseline-spec.json", **fields):
        return self.json(name, {"schema_version": 1, "base_commit": self.base,
                                "scan": scan or self.scan_ref, "results": results, **fields})["path"]

    def test_records_distinct_original_and_scanned_tree_roles(self):
        candidate = {**self.measured, "role": "candidate_start", "measured_tree": self.scanned_tree}
        spec = self.spec([self.measured, candidate])
        receipt, document = record(self.ws, spec, "reports/baseline.json")
        self.assertEqual(document["scanned_tree"], self.scanned_tree)
        self.assertEqual(document["results"][0]["measured_tree"], self.original_tree)
        self.assertEqual(validate_baseline(self.ws, receipt, self.base, self.scan_ref), document)
        with self.assertRaisesRegex(WorkspaceError, "already exists"):
            record(self.ws, spec, receipt["path"])

    def test_records_unavailable_original_and_rejects_omitting_the_role(self):
        unavailable = {"role": "original", "measured_tree": self.original_tree, "status": "unavailable",
                       "reason": "The original has no native ARM64 entry"}
        candidate = {**self.measured, "role": "candidate_start", "measured_tree": self.scanned_tree}
        _, document = record(self.ws, self.spec([unavailable, candidate]), "reports/baseline.json")
        self.assertEqual(document["results"][0], unavailable)
        spec = self.spec([candidate], name="candidate-only.json")
        with self.assertRaisesRegex(WorkspaceError, "Record the original baseline outcome"):
            record(self.ws, spec, "reports/other.json")

    def test_rejects_scanned_tree_as_original_after_dependency_changes(self):
        wrong = {**self.measured, "measured_tree": self.scanned_tree}
        with self.assertRaisesRegex(WorkspaceError, "tree does not match its original role"):
            record(self.ws, self.spec([wrong]), "reports/baseline.json")

    def test_compatibility_scan_can_measure_a_distinct_tree_without_replacing_the_task_scan(self):
        (self.repo / "host.go").write_text("package example\nconst Runnable = true\n", encoding="utf-8")
        self.ws.git("add", "host.go")
        compatible_tree = self.ws.git("write-tree")
        files, excluded = select_files(self.ws, compatible_tree, self.scan["source_routes"])
        scan = self.json("scan/compatibility.json", {**self.scan, "source_tree": compatible_tree,
                                                     "files": files, "excluded": excluded})
        self.ws.git("read-tree", "--reset", "-u", self.scanned_tree)
        unavailable = {"role": "original", "measured_tree": self.original_tree, "status": "unavailable",
                       "reason": "No original ARM64 entry"}
        candidate = {**self.measured, "role": "candidate_start", "measured_tree": compatible_tree,
                     "compatibility_scan": scan}
        receipt, document = record(self.ws, self.spec([unavailable, candidate]), "reports/baseline.json")
        self.assertEqual(document["scanned_tree"], self.scanned_tree)
        self.assertEqual(validate_baseline(self.ws, receipt, self.base, self.scan_ref)["results"][1], candidate)

    def test_rejects_unsuccessful_scan_and_wrong_scan_reference(self):
        failed_scan = self.json("scan/failed.json", {**self.scan, "exit_code": 2})
        spec = self.spec([self.measured], scan=failed_scan, name="failed-spec.json")
        with self.assertRaisesRegex(WorkspaceError, "successful routed DevKit evidence"):
            record(self.ws, spec, "reports/failed.json")
        receipt, _ = record(self.ws, self.spec([self.measured]), "reports/baseline.json")
        with self.assertRaisesRegex(WorkspaceError, "identify this migration base and DevKit scan"):
            validate_baseline(self.ws, receipt, self.base, failed_scan)

    def test_record_requires_the_current_scan_tree_but_later_check_uses_frozen_evidence(self):
        spec = self.spec([self.measured])
        receipt, _ = record(self.ws, spec, "reports/baseline.json")
        (self.repo / "host.go").write_text("package changed\n", encoding="utf-8")
        with self.assertRaises(WorkspaceError):
            record(self.ws, spec, "reports/late.json")
        self.assertEqual(validate_baseline(self.ws, receipt, self.base, self.scan_ref)["scanned_tree"],
                         self.scanned_tree)

    def test_rejects_non_native_hosts_and_non_arm64_binaries(self):
        non_native = {**self.measured, "host": {**self.measured["host"], "machine": "amd64"}}
        spec = self.spec([non_native], name="bad-host-spec.json")
        with self.assertRaisesRegex(WorkspaceError, "native Linux/arm64 host"):
            record(self.ws, spec, "reports/host.json")
        non_arm64 = {**self.measured, "binary": self.file("evidence/other.test", b"not an ELF")}
        spec = self.spec([non_arm64], name="bad-binary-spec.json")
        with self.assertRaisesRegex(WorkspaceError, "must be Linux/arm64 ELF"):
            record(self.ws, spec, "reports/binary.json")

    def test_rejects_missing_benchmark_samples_and_changed_artifacts(self):
        wrong = deepcopy(self.measured)
        wrong["workloads"][0]["benchmark"] = "BenchmarkDifferent-4"
        spec = self.spec([wrong], name="different-workload.json")
        with self.assertRaisesRegex(WorkspaceError, "Missing raw benchmark samples"):
            record(self.ws, spec, "reports/workload.json")
        receipt, _ = record(self.ws, self.spec([self.measured]), "reports/baseline.json")
        self.file(self.samples["path"], "BenchmarkEntry-4 10 30 ns/op\n")
        with self.assertRaisesRegex(WorkspaceError, "Artifact digest mismatch"):
            validate_baseline(self.ws, receipt, self.base, self.scan_ref)

    def test_matches_measured_subset_of_the_confirmed_workloads(self):
        receipt, document = record(self.ws, self.spec([self.measured]), "reports/baseline.json")
        workload = self.measured["workloads"][0]
        scoped = {"id": workload["id"], "entry": "CompareEntry", "default_entry": workload["entry"],
                  "conditions": workload["conditions"], "input_sha256": workload["input"]["sha256"]}
        scope = {"workloads": [scoped, {**scoped, "id": "additional"}]}
        self.assertEqual(validate_baseline(self.ws, receipt, self.base, self.scan_ref, scope=scope), document)
        for revision in ({"id": "unknown"}, {"default_entry": "WrongEntry"},
                         {"input_sha256": "c" * 64}, {"conditions": "Wrong conditions"}):
            with self.subTest(revision=revision), self.assertRaisesRegex(WorkspaceError, "performance scope"):
                wrong = {"workloads": [{**scoped, **revision}]}
                validate_baseline(self.ws, receipt, self.base, self.scan_ref, scope=wrong)

    def test_new_cli_plan_requires_scoped_baseline_before_it_releases_batches(self):
        context = {"go": self.measured["go"]["path"], "goos": "linux", "goarches": ["amd64", "arm64"],
                   "tags": [], "evidence": "Project build configuration"}
        handoff = self.json("handoff.json", {"schema_version": 1, "source_routes": self.scan["source_routes"],
                            "cfg_status": "complete", "build_context": context, "functions": [], "dependencies": []})
        plan = {"schema_version": 2, "base_commit": self.base, "scan": self.scan_ref, "handoff": handoff,
                "build_context": context, "tasks": [{"id": "host", "functions": [], "write_paths": ["host.go"]}]}
        workload = self.measured["workloads"][0]
        scope = self.json("scope.json", {"schema_version": 1, "workloads": [{
            **{key: workload[key] for key in ("id", "entry", "benchmark", "conditions")},
            "input_sha256": workload["input"]["sha256"], "role": "representative", "critical": True,
            "unit": "bytes", "work_per_op": 8, "default_check": "public",
        }]})
        cli = [sys.executable, "-B", str(Path(__file__).resolve().parents[1] / "plan9_tasks.py"),
               "--work-dir", str(self.root), "plan", "--repo", str(self.repo)]

        def schedule(name, payload):
            spec = self.json(name, payload)
            return subprocess.run([*cli, "--spec", spec["path"]], text=True, capture_output=True, check=False)

        self.assertIn("confirmed performance scope", schedule("no-scope.json", plan).stderr)
        scoped = {**plan, "performance_scope": scope}
        self.assertIn("post-scan baseline", schedule("no-baseline.json", scoped).stderr)
        self.assertFalse((self.root / "asm_graph/task-plan-active.json").exists())
        receipt, _ = record(self.ws, self.spec([self.measured]), "reports/baseline.json")
        accepted = schedule("ready.json", {**scoped, "baseline": receipt})
        self.assertEqual(accepted.returncode, 0, accepted.stderr)
        self.assertEqual(json.loads(accepted.stdout)["batches"], [["host"]])


if __name__ == "__main__":
    unittest.main()
