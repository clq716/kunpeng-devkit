import json
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch


sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import plan9_entry_bench
from plan9_entry_bench import compare_samples, prebuilt, samples
from plan9_verify import ENTRY_EVENT, driver_summary, validate_regional_measurement
from plan9_workspace import Workspace, WorkspaceError, read_json, ref, sha256_file, write_json


class EntryBenchTest(unittest.TestCase):
    def test_parses_go_benchmarks_and_separates_host_baseline(self):
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / "bench.log"
            log.write_text("goos: linux\nBenchmarkEntry-8\t30\t200 ns/op\t0 B/op\nPASS\n")
            out = compare_samples({"off": samples(log), "on": {"BenchmarkEntry-8": [100]},
                                   "baseline": {"BenchmarkEntry-8": [80]}}, 1)
        self.assertEqual(out["BenchmarkEntry-8"]["on_vs_off_change_percent"], -50)
        self.assertEqual(out["BenchmarkEntry-8"]["on_vs_baseline_change_percent"], 25)

    def test_incomplete_or_different_load_is_not_comparable(self):
        for on in ({"BenchmarkEntry-8": []}, {"BenchmarkOther-8": [10]}, {"BenchmarkEntry-8": [0]}):
            with self.subTest(on=on), self.assertRaises(ValueError):
                compare_samples({"off": {"BenchmarkEntry-8": [10]}, "on": on}, 1)

    def test_each_round_has_one_sample_per_benchmark(self):
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / "bench.log"
            sample = "BenchmarkEntry-8\t30\t200 ns/op\n"
            for output in ("PASS\n", sample + sample):
                with self.subTest(output=output), self.assertRaises(ValueError):
                    log.write_text(output)
                    samples(log)


class PrebuiltEntryBenchTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="plan9-entry-bench-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        checkout = self.root / "checkout"
        subprocess.run(["git", "init", "-q", checkout], check=True)
        self.workspace = Workspace(self.root, checkout)
        (checkout / "host.go").write_text("package sample\n")
        self.workspace.git("add", "host.go")
        self.tree = self.workspace.git("write-tree")
        self.binary = self.root / "kernel.test"
        self.binary.write_bytes(b"\x7fELF\x02\x01" + b"\0" * 12 + b"\xb7\0synthetic")
        self.go = self.root / "go"
        self.go.write_text("toolchain fixture")
        benchstat = self.root / "benchstat"
        benchstat.write_text("benchstat fixture")
        data = self.root / "input"
        data.write_bytes(b"same 64 byte workload")
        self.fixture = ref(self.workspace, data)
        self.spec = {
            "schema_version": 1, "check_id": "measure-entry", "candidate_id": "copy", "revision": 2,
            "result_tree": self.tree, "function_id": "copy", "region_id": "prefix", "entry": "example.Copy",
            "switch_env": "ENTRY_MODE", "workloads": [{
                "id": "normal", "input": self.fixture, "unit": "bytes", "work_per_op": 64,
                "conditions": "Pinned CPU and fixed work", "benchmark": "BenchmarkCopy/64-8",
                "selector": "^BenchmarkCopy$/^64$", "modes": {
                    "baseline": {"value": "neon", "route": "neon", "test": "TestCopy/NEON"},
                    "candidate": {"value": "sve", "route": "sve", "test": "TestCopy/SVE"},
                },
            }],
        }
        path = self.root / "entry-spec.json"
        write_json(path, self.spec)
        self.args = SimpleNamespace(
            samples=10, timeout=5, work_dir=self.root, checkout=checkout, output=self.root / "evidence",
            spec=path, binary=self.binary, package=".", go=self.go, benchstat=benchstat,
            benchstat_sha256=sha256_file(benchstat), benchstat_version="test-fixture-v1", benchtime="1x",
        )
        self.archive = {
            "candidate_id": "copy", "revision": 2, "result_tree": self.tree,
            "toolchain": {"binary_sha256": sha256_file(self.go)},
            "validation_inputs": [{"archived": self.fixture}],
        }
        self.region = {"function_id": "copy", "region_id": "prefix", "entry": "example.Copy",
                       "integration": {"dispatch_tests": ["TestCopy/NEON", "TestCopy/SVE"]}}

    def measure(self, *, fail_route=False, skip_activation=False):
        calls = []

        def execute(argv, cwd, env, log, timeout):
            calls.append(argv)
            bench = self.spec["workloads"][0]
            if argv[0] == self.args.benchstat:
                log.write_text("│ base │ candidate │\n│ sec/op │ sec/op vs base │\n"
                               "Copy/64-8 100n 70n -30.00% (p=0.001 n=10)\n")
                return
            route = env["ENTRY_MODE"]
            self.assertEqual(env["PLAN9_ENTRY_INPUT"], str(self.root / "input"))
            self.assertEqual(env["PLAN9_ENTRY_WORKLOAD"], "normal")
            if argv[1:3] == ["tool", "test2json"]:
                name = "TestCopy/NEON" if route == "neon" else "TestCopy/SVE"
                event = {"entry": self.spec["entry"], "workload": "normal", "input_sha256": self.fixture["sha256"],
                         "unit": bench["unit"], "work_per_op": bench["work_per_op"],
                         "route": "neon" if fail_route else route, "calls": 1}
                log.write_text("\n".join(map(json.dumps, [
                    {"Action": "run", "Test": name},
                    {"Action": "output", "Test": name, "Output": ENTRY_EVENT + json.dumps(event)},
                    {"Action": "skip" if skip_activation else "pass", "Test": name}, {"Action": "pass"},
                ])))
            else:
                self.assertEqual(argv[0], self.binary)
                log.write_text(f"{bench['benchmark']} 1 {100 if route == 'neon' else 70} ns/op\nPASS\n")

        with patch.object(plan9_entry_bench.platform, "system", return_value="Linux"), \
                patch.object(plan9_entry_bench.platform, "machine", return_value="aarch64"), \
                patch.object(plan9_entry_bench, "execute", side_effect=execute):
            result = prebuilt(self.args)
        self.assertEqual(len(calls), 23)
        self.assertFalse(any(argv[1:3] == ["test", "-c"] for argv in calls))
        return result["summary"]

    def test_prebuilt_same_entry_is_valid_for_regional_and_delivery_checks(self):
        summary_ref = self.measure()
        checked = validate_regional_measurement(self.workspace, summary_ref, self.archive, self.region)
        self.assertEqual(checked["measurements"][0]["time_reduction"], 0.3)
        self.assertEqual(checked["same_entry"]["workloads"][0]["routes"], {"baseline": "neon", "candidate": "sve"})
        path = self.root / summary_ref["path"]
        summary = read_json(path)
        verification = {"binary": ref(self.workspace, self.binary),
                        "artifacts": summary["same_entry"]["artifacts"] + [summary_ref]}
        regional = {key: self.region[key] for key in ("entry", "function_id", "region_id")}
        regional["dispatch_tests"] = self.region["integration"]["dispatch_tests"]
        required = {"id": self.spec["check_id"], "kind": "performance", "candidate_id": "copy", "revision": 2,
                    "regional_sve": regional}
        details = {"summary": path.name, "inputs": [self.fixture, ref(self.workspace, self.args.spec)]}
        self.assertEqual(checked["same_entry"], driver_summary(
            self.workspace, required, details, verification, self.args.output, self.tree, sha256_file(self.go),
        )["same_entry"])
        with self.assertRaisesRegex(WorkspaceError, "different source tree"):
            driver_summary(self.workspace, required, details, verification, self.args.output, "another-tree")
        with self.assertRaisesRegex(WorkspaceError, "unfrozen activation test"):
            driver_summary(self.workspace, {**required, "regional_sve": {**regional, "dispatch_tests": []}},
                           details, verification, self.args.output, self.tree)

    def test_wrong_route_cannot_produce_a_performance_receipt(self):
        with self.assertRaisesRegex(WorkspaceError, "frozen entry, workload and route"):
            self.measure(fail_route=True)
        self.assertFalse((self.args.output / "entry-benchmark.json").is_file())

    def test_skipped_activation_cannot_produce_a_performance_receipt(self):
        with self.assertRaisesRegex(WorkspaceError, "activation test did not pass"):
            self.measure(skip_activation=True)
        self.assertFalse((self.args.output / "entry-benchmark.json").is_file())

    def test_regional_evidence_rejects_mislabeled_scope_or_changed_artifacts(self):
        measured = self.measure()
        with self.assertRaisesRegex(WorkspaceError, "does not match the regional plan"):
            validate_regional_measurement(self.workspace, measured, self.archive, {**self.region, "region_id": "other"})
        (self.args.output / "normal.candidate.001.log").write_text("BenchmarkCopy/64-8 1 20 ns/op\n")
        with self.assertRaisesRegex(WorkspaceError, "digest mismatch"):
            validate_regional_measurement(self.workspace, measured, self.archive, self.region)

    def test_regional_evidence_rejects_noninterleaved_rounds(self):
        measured = self.measure()
        summary = read_json(self.root / measured["path"])
        rounds = summary["same_entry"]["workloads"][0]["rounds"]
        rounds[0], rounds[1] = rounds[1], rounds[0]
        altered = self.args.output / "out-of-order.json"
        write_json(altered, summary)
        with self.assertRaisesRegex(WorkspaceError, "not distinct and interleaved"):
            validate_regional_measurement(self.workspace, ref(self.workspace, altered), self.archive, self.region)


if __name__ == "__main__":
    unittest.main()
