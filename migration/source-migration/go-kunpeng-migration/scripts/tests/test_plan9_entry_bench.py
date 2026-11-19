import json
from copy import deepcopy
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch


sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import plan9_entry_bench
import plan9_verify
from plan9_entry_bench import compare_samples, prebuilt, samples
from plan9_verify import (ENTRY_EVENT, checked_same_entry, driver_summary, validate_comparison_pair,
                          validate_regional_measurement)
from plan9_workspace import Workspace, WorkspaceError, read_json, ref, sha256_file, write_json


class EntryBenchTest(unittest.TestCase):
    def test_bench_identity_uses_the_configured_frequency_policy_of_measured_cpus(self):
        from plan9_bench_reuse import cpu_frequency_policy

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for cpu in (0, 1):
                (root / f"cpu{cpu}/cpufreq").mkdir(parents=True)
            active = root / "cpu0/cpufreq/scaling_governor"
            active.write_text("performance")
            initial = cpu_frequency_policy([0], root)
            (root / "cpu1/cpufreq/scaling_governor").write_text("powersave")
            (active.parent / "scaling_cur_freq").write_text("1800000")
            self.assertEqual(initial, cpu_frequency_policy([0], root))
            active.write_text("powersave")
            self.assertNotEqual(initial, cpu_frequency_policy([0], root))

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

    def measure(self, *, fail_route=False, skip_activation=False, empty_commit=None, wrong_variant=False,
                skip_differential=None, switch_unset=True, vector_work=16, wrong_region=False, expect_restore=False):
        calls = []
        default = self.spec.get("intent") == "default"

        def execute(argv, cwd, env, log, timeout):
            calls.append((argv, log))
            if argv[0] == self.args.benchstat:
                group = log.name.removesuffix(".benchstat.txt")
                bench = next(workload for workload in self.spec["workloads"] if workload["id"] == group)
                name = bench["benchmark"].removeprefix("Benchmark")
                log.write_text("│ base │ candidate │\n│ sec/op │ sec/op vs base │\n"
                               f"{name} 100n 70n -30.00% (p=0.001 n=10)\n")
                return
            group = env["PLAN9_ENTRY_WORKLOAD"]
            bench = next(workload for workload in self.spec["workloads"] if workload["id"] == group)
            self.assertEqual(env["PLAN9_ENTRY_INPUT"], str(self.root / bench["input"]["path"]))
            if default:
                role = "baseline" if log.name.startswith(group + ".baseline.") else "default"
                mode = bench[role]
                executable = self.binary
                expected_cwd = self.workspace.repo
                if role == "baseline":
                    mode = {**mode, "variant": mode["identity"]}
                    executable = self.root / mode["binary"]["path"]
                    if "checkout" in mode:
                        expected_cwd = self.root / mode["checkout"]
                self.assertEqual(cwd, expected_cwd)
                if "value" in mode:
                    self.assertEqual(env["ENTRY_MODE"], mode["value"])
                else:
                    self.assertNotIn("ENTRY_MODE", env)
            else:
                role, mode = next((role, mode) for role, mode in bench["modes"].items()
                                  if mode["value"] == env["ENTRY_MODE"])
                executable = self.binary
            if argv[1:3] == ["tool", "test2json"]:
                self.assertEqual(argv[5], executable)
                if ".differential." in log.name:
                    index = int(log.name.split(".")[-2]) - 1
                    name = self.spec["differential_tests"][index]
                    self.assertIn("-test.run=" + plan9_entry_bench.selection_pattern(name), argv)
                    entries = [{"Action": "run", "Test": name},
                               {"Action": "skip" if skip_differential == role else "pass", "Test": name}]
                else:
                    name = mode["test"]
                    event = {"entry": self.spec["entry"], "workload": group, "input_sha256": bench["input"]["sha256"],
                             "unit": bench["unit"], "work_per_op": bench["work_per_op"],
                             "route": "unexpected" if fail_route else mode["route"], "calls": 1}
                    if mode["route"] == "sve" and vector_work is not None:
                        event["vector_work"] = vector_work
                        event.update({key: self.spec[key] for key in ("function_id", "region_id", "template_id")
                                      if key in self.spec})
                        if wrong_region:
                            event["region_id"] = "another-vector-loop"
                    if "variant" in mode:
                        variant = mode["variant"]
                        committed = 0 if variant in {"unfused", "fallback", empty_commit} else 16
                        event.update(variant="unexpected" if wrong_variant else variant, committed=committed)
                    if default:
                        event["switch_unset"] = switch_unset and "ENTRY_MODE" not in env
                    entries = [
                        {"Action": "run", "Test": name},
                        {"Action": "output", "Test": name, "Output": ENTRY_EVENT + json.dumps(event)},
                        {"Action": "skip" if skip_activation else "pass", "Test": name},
                    ]
                log.write_text("\n".join(map(json.dumps, [*entries, {"Action": "pass"}])))
            else:
                self.assertEqual(argv[0], executable)
                log.write_text(f"{bench['benchmark']} 1 {100 if role == 'baseline' else 70} ns/op\nPASS\n")

        with patch.object(plan9_entry_bench.platform, "system", return_value="Linux"), \
                patch.object(plan9_entry_bench.platform, "machine", return_value="aarch64"), \
                patch.object(plan9_entry_bench, "execute", side_effect=execute), \
                patch.dict(os.environ, {"ENTRY_MODE": "forced-inherited"}):
            result = prebuilt(self.args)
        if expect_restore:
            self.assertEqual(result["status"], "reused")
            self.assertEqual(calls, [])
            return result["summary"]
        self.assertEqual(result["status"], "measured")
        for workload in self.spec["workloads"]:
            if not default:
                differentials = self.spec.get("differential_tests", [])
                count = 23 + sum(test != mode["test"]
                                 for mode in workload["modes"].values() for test in differentials)
            elif "baseline" in workload:
                count = 22 + int("test" in workload["baseline"])
            else:
                count = 11
            self.assertEqual(sum(log.name.startswith(workload["id"] + ".") for _, log in calls), count)
        self.assertFalse(any(argv[1:3] == ["test", "-c"] for argv, _ in calls))
        if self.spec.get("differential_tests"):
            first_sample = next(index for index, (argv, _) in enumerate(calls) if argv[0] == self.binary)
            self.assertFalse(any(".differential." in log.name for _, log in calls[first_sample:]))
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

    def test_retry_after_coverage_failure_recovers_same_entry_benchmark(self):
        self.check_benchmark_resume(default=False)

    def test_retry_after_coverage_failure_recovers_public_default_benchmark(self):
        self.check_benchmark_resume(default=True)

    def check_benchmark_resume(self, *, default):
        # Exercise run --resume and publication, using synthetic Go/ARM outputs on this machine.
        repo = self.workspace.repo
        (repo / "copy_arm64.s").write_text("TEXT ·copy(SB), NOSPLIT, $0-0\n\tRET\n")
        self.workspace.git("add", "copy_arm64.s")
        self.workspace.git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                           "commit", "-qm", "source")
        base = self.workspace.git("rev-parse", "HEAD")
        if default:
            self.spec = self.default_spec()
            self.spec["workloads"][0]["baseline"] = {
                "kind": "original_arm64", "identity": "original", "binary": ref(self.workspace, self.binary),
                "tree": self.workspace.commit_tree(base), "route": "go", "test": "TestCopy/Original"}
        self.tree = self.spec["result_tree"] = self.workspace.commit_tree(base)
        self.args.spec = self.root / "frozen-entry.json"
        write_json(self.args.spec, self.spec)
        tools = self.root / "tools"
        tools.mkdir()
        (tools / "asm").write_text("asm")
        original_elf = self.binary.read_bytes()
        coverage = {"id": "coverage", "kind": "coverage", "scope": [
            {"path": "copy_arm64.s", "symbol": "copy", "variant": "scalar"}]}
        bench = {"id": self.spec["check_id"], "kind": "performance", "candidate_id": "copy", "revision": 2}
        if default:
            bench["intent"] = "public_default"
        proposal = self.root / "delivery.json"
        write_json(proposal, {"schema_version": 1, "base_commit": base, "result_tree": self.tree,
                              "driver_summary_version": 1, "performance_policy": {},
                              "required_checks": [bench, coverage]})
        inputs = [ref(self.workspace, self.args.spec), self.fixture]
        driver = {"package": ".", "argv": [str(self.go), "@BINARY@", "@EVIDENCE_DIR@"], "inputs": inputs}
        artifacts = ["entry-benchmark.json", "normal.benchstat.txt"]
        timed_mode = "default" if default else "candidate"
        for mode in (timed_mode, "baseline"):
            artifacts.extend([f"normal.{mode}.activation.jsonl", f"normal.{mode}.txt"])
            artifacts.extend(f"normal.{mode}.{number:03d}.log" for number in range(1, 11))
        spec_path = self.root / "verification-spec.json"
        write_json(spec_path, {"schema_version": 1, "go": {"path": str(self.go), "sha256": sha256_file(self.go)},
            "checks": {bench["id"]: {**driver, "artifacts": artifacts, "summary": "entry-benchmark.json"},
                       "coverage": {**driver, "artifacts": ["coverage.json", "trace", "assertion"],
                                    "summary": "coverage.json"}}})

        def verify(label, previous=None, *, fail_coverage=False, reuse=False, driver_env=None):
            def command(argv, cwd, env, log, timeout):
                if argv[1] == "env":
                    write_json(log, {"GOOS": "linux", "GOARCH": "arm64", "GOTOOLDIR": str(tools), "GOENV": "off"})
                elif argv[1:3] == ["test", "-c"]:
                    Path(argv[argv.index("-o") + 1]).write_bytes(original_elf)
                    log.write_text("build")
                elif log.parent.name == bench["id"]:
                    self.args.checkout = cwd
                    self.args.binary = self.binary = Path(argv[1])
                    self.args.output = Path(argv[2])
                    with patch.object(self, "workspace", Workspace(self.root, cwd)), \
                            patch.dict(os.environ, {**env, **(driver_env or {})}, clear=True):
                        self.measure(expect_restore=reuse)
                    log.write_text("formal benchmark driver")
                else:
                    log.write_text("coverage")
                    if fail_coverage:
                        return 1
                    target = coverage["scope"][0]
                    (log.parent / "trace").write_text("trace fixture")
                    (log.parent / "assertion").write_text(
                        '\n'.join(map(json.dumps, [{"Test": "TestCopy", "Action": "run"},
                            {"Test": "TestCopy", "Action": "pass"}, {"Action": "pass"}])))
                    write_json(log.parent / "coverage.json", {"schema_version": 1, "kind": "coverage",
                        "check_id": "coverage", "binary_sha256": sha256_file(argv[1]), "functions": [
                            {**target, "reachable": [], "hit": [], "unknown": [], "functional": "pass",
                             "branch_status": "no_branches", "trace": "trace", "native_recheck": "assertion",
                             "tests": ["TestCopy"]}]})
                return 0

            output = self.root / (label + ".json")
            with patch.object(plan9_verify.platform, "machine", return_value="aarch64"), \
                    patch.object(plan9_verify, "run_command", side_effect=command), \
                    patch("plan9_performance_gate.performance_selection", return_value={"status": "pass"}):
                receipt = plan9_verify.verify(self.workspace, proposal, spec_path, output, previous)
                self.assertEqual(receipt["status"], "fail" if fail_coverage else "pass", receipt)
                if not fail_coverage:
                    plan9_verify.validate_receipt(self.workspace, proposal, output)
            return output, receipt["checks"][0]

        first, first_row = verify("first", fail_coverage=True)
        second, second_row = verify("retry1", first, reuse=True)
        third, third_row = verify("retry2", second, reuse=True)
        self.assertEqual(second_row["summary"]["benchmark_origin"], third_row["summary"]["benchmark_origin"])
        self.assertEqual(third_row["summary"]["benchmark_origin"]["receipt"], ref(self.workspace, first))
        self.args.benchtime = "2x"
        _, changed = verify("different-sampling", third)
        self.assertNotIn("benchmark_origin", changed["summary"])
        self.args.benchtime = "1x"
        _, changed = verify("different-driver-environment", third, driver_env={"GOMAXPROCS": "27"})
        self.assertNotIn("benchmark_origin", changed["summary"])
        source_dir = (self.root / first_row["summary"]["artifact"]["path"]).parent
        (source_dir / f"normal.{timed_mode}.003.log").write_text("altered evidence")
        with self.assertRaisesRegex(WorkspaceError, "digest mismatch"):
            plan9_verify.validate_receipt(self.workspace, proposal, third)
        _, repaired = verify("remeasured", third)
        self.assertNotIn("benchmark_origin", repaired["summary"])
        self.assertIn("digest mismatch", repaired["bench_resume_miss"])

    def test_wrong_route_cannot_produce_a_performance_receipt(self):
        with self.assertRaisesRegex(WorkspaceError, "frozen entry, workload and route"):
            self.measure(fail_route=True)
        self.assertFalse((self.args.output / "entry-benchmark.json").is_file())

    def test_sve_call_without_measured_vector_work_cannot_start_sampling(self):
        for value in (None, 0, -1, True):
            with self.subTest(vector_work=value), self.assertRaisesRegex(WorkspaceError, "vector_work"):
                self.measure_spec(self.spec, "sve-" + str(value), vector_work=value)
            self.assertFalse(list(self.args.output.glob("*.001.log")))
            self.assertFalse((self.args.output / "entry-benchmark.json").exists())

    def test_other_vector_loop_does_not_prove_this_candidate(self):
        with self.assertRaisesRegex(WorkspaceError, "different SVE path"):
            self.measure(wrong_region=True)
        self.assertFalse((self.args.output / "entry-benchmark.json").exists())

    def test_sve_activation_and_timings_alone_cannot_close_the_frozen_differential(self):
        reference = self.measure()
        archive = {**self.archive, "differential_tests": ["TestCopy/CompareResults"]}
        with self.assertRaisesRegex(WorkspaceError, "differential tests in both comparison modes"):
            validate_regional_measurement(self.workspace, reference, archive, self.region)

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

    def comparison_spec(self, purpose):
        spec = deepcopy(self.spec)
        spec.update(check_id="measure-" + purpose, comparison={"purpose": purpose, "scope": "host"})
        unfused = {"value": "plain", "route": "scalar", "test": "TestCopy/Unfused", "variant": "unfused"}
        fused = {"value": "batch", "route": "scalar", "test": "TestCopy/Fused", "variant": "fused"}
        sve = {"value": "vector", "route": "sve", "test": "TestCopy/Vector", "variant": "fused-sve"}
        before, after = {"fusion": (unfused, fused), "sve_increment": (fused, sve), "combined": (unfused, sve)}[purpose]
        modes = {"baseline": before, "candidate": after}
        spec["workloads"][0]["modes"] = modes
        fallback = deepcopy(spec["workloads"][0])
        fallback.update(id="short", benchmark="BenchmarkCopy/7-8", work_per_op=7, selector="^BenchmarkCopy$/^7$")
        fallback["modes"] = {label: {**mode, "variant": "fallback", "route": "scalar"} for label, mode in modes.items()}
        spec["workloads"].append(fallback)
        return spec

    def measure_spec(self, spec, name, **options):
        self.spec = spec
        self.args.spec = self.root / f"{name}.json"
        self.args.output = self.root / name
        write_json(self.args.spec, spec)
        return self.measure(**options)

    def default_spec(self):
        spec = deepcopy(self.spec)
        spec.update(check_id="measure-default", intent="default")
        workload = spec["workloads"][0]
        del workload["modes"]
        workload["default"] = {"variant": "sve", "route": "sve", "test": "TestCopy/Default"}
        return spec

    def test_default_prebuilt_unsets_switch_without_benchstat(self):
        self.args.benchstat = self.args.benchstat_sha256 = self.args.benchstat_version = None
        receipt = self.measure_spec(self.default_spec(), "default")
        summary = read_json(self.root / receipt["path"])
        self.assertEqual(summary["intent"], "default")
        self.assertNotIn("same_entry", summary)
        self.assertEqual(summary["measurements"][0]["baseline"]["kind"], "absolute")
        self.assertEqual(summary["measurements"][0]["candidate_variant"], "sve")
        detail = summary["default_entry"]
        self.assertTrue(detail["switch_unset"])
        self.assertEqual(detail["switch_env"], "ENTRY_MODE")
        self.assertNotIn("benchstat_sha256", detail)
        run = detail["workloads"][0]
        self.assertEqual(run["activation"], "normal.default.activation.jsonl")
        self.assertEqual(run["rounds"][0], {"mode": "default", "round": 1, "artifact": "normal.default.001.log"})
        self.assertEqual(len(run["rounds"]), 10)
        required = {"id": self.spec["check_id"], "kind": "performance", "candidate_id": "copy", "revision": 2,
                    "intent": "public_default"}
        details = {"summary": Path(receipt["path"]).name, "inputs": [detail["spec"], self.fixture]}
        verified = {"binary": detail["binary"], "artifacts": [*detail["artifacts"], receipt]}
        checked = driver_summary(self.workspace, required, details, verified, self.args.output,
                                 self.tree, sha256_file(self.go))
        self.assertEqual(checked["default_entry"]["workloads"][0]["route"], "sve")
        with self.assertRaisesRegex(WorkspaceError, "frozen final-tree spec"):
            driver_summary(self.workspace, required, details, verified, self.args.output, "different-tree")
        required.pop("intent")
        with self.assertRaisesRegex(WorkspaceError, "explicit public_default"):
            driver_summary(self.workspace, required, details, verified, self.args.output, self.tree)

    def test_default_activation_requires_unset_switch_and_right_variant(self):
        spec = self.default_spec()
        for name, options in (
            ("forced", {"switch_unset": False}),
            ("wrong-variant", {"wrong_variant": True}),
            ("no-active-lanes", {"vector_work": 0}),
        ):
            with self.subTest(name=name), self.assertRaises(WorkspaceError):
                self.measure_spec(spec, name, **options)
            self.assertFalse((self.args.output / "entry-benchmark.json").exists())

    def test_default_prebuilt_pairs_original_binary_with_separate_checkout(self):
        checkout = self.root / "original"
        subprocess.run(["git", "init", "-q", checkout], check=True)
        baseline = Workspace(self.root, checkout)
        (checkout / "host.go").write_text("package sample\n\nvar Before = true\n")
        baseline.git("add", "host.go")
        binary = self.root / "original.test"
        binary.write_bytes(self.binary.read_bytes() + b"old")
        spec = self.default_spec()
        spec["workloads"][0]["baseline"] = {
            "kind": "original_arm64", "identity": "original", "binary": ref(self.workspace, binary),
            "tree": baseline.git("write-tree"), "checkout": "original",
            "route": "go", "test": "TestCopy/Original",
        }
        receipt = self.measure_spec(spec, "paired-default")
        summary = read_json(self.root / receipt["path"])
        self.assertEqual(summary["measurements"][0]["baseline"]["kind"], "original_arm64")
        self.assertEqual(summary["default_entry"]["benchstat_sha256"], self.args.benchstat_sha256)
        run = summary["default_entry"]["workloads"][0]
        self.assertEqual(run["baseline_activation"], "normal.baseline.activation.jsonl")
        self.assertEqual([(sample["round"], sample["mode"]) for sample in run["rounds"][:4]],
                         [(1, "baseline"), (1, "default"), (2, "default"), (2, "baseline")])

    def test_default_prebuilt_pairs_forced_scalar_of_same_binary(self):
        spec = self.default_spec()
        spec["workloads"][0]["baseline"] = {
            "kind": "arm64_scalar", "identity": "scalar", "binary": ref(self.workspace, self.binary),
            "tree": self.tree, "value": "scalar", "route": "scalar", "test": "TestCopy/Scalar",
        }
        receipt = self.measure_spec(spec, "scalar-default")
        summary = read_json(self.root / receipt["path"])
        self.assertEqual(summary["measurements"][0]["baseline"]["kind"], "arm64_scalar")

    def test_selection_runs_frozen_differential_tests_in_both_modes(self):
        spec = self.comparison_spec("fusion")
        spec["comparison"]["purpose"] = "selection"
        spec["differential_tests"] = ["TestCopy/Basic", "TestCopy/Boundary"]
        receipt = self.measure_spec(spec, "selection")
        summary = read_json(self.root / receipt["path"])
        for workload in summary["same_entry"]["workloads"]:
            self.assertEqual({role: sorted(tests) for role, tests in workload["differential"].items()},
                             {role: spec["differential_tests"] for role in ("baseline", "candidate")})
        for role in ("baseline", "candidate"):
            with self.subTest(role=role), self.assertRaisesRegex(ValueError, "differential test did not pass"):
                self.measure_spec(spec, "skip-" + role, skip_differential=role)

    def test_identical_activation_and_differential_share_only_the_same_mode_log(self):
        spec = self.comparison_spec("fusion")
        spec["comparison"]["purpose"] = "selection"
        shared = "TestCopy/Entry"
        separate = "TestCopy/Entry/Boundary"
        spec["differential_tests"] = [shared, separate]
        for workload in spec["workloads"]:
            for mode in workload["modes"].values():
                mode["test"] = shared
        spec["workloads"][1]["modes"]["candidate"]["test"] = "TestCopy/ShortFallback"
        receipt = self.measure_spec(spec, "shared-activation")
        path = self.root / receipt["path"]
        summary = read_json(path)
        runs = summary["same_entry"]["workloads"]
        for run, workload in zip(runs, spec["workloads"]):
            self.assertNotEqual(run["activation"]["baseline"], run["activation"]["candidate"])
            for label, mode in workload["modes"].items():
                paths = run["differential"][label]
                self.assertEqual(paths[shared] == run["activation"][label], mode["test"] == shared)
                self.assertNotIn(paths[separate], run["activation"].values())
        for test, label, prefix in ((shared, "baseline", ""), (shared, "baseline", "./"),
                                    (separate, "candidate", "")):
            with self.subTest(test=test, activation=label, prefix=prefix):
                forged = deepcopy(summary)
                run = forged["same_entry"]["workloads"][0]
                run["differential"]["candidate"][test] = prefix + run["activation"][label]
                with self.assertRaisesRegex(WorkspaceError, "Comparison differential evidence failed"):
                    checked_same_entry(self.workspace, forged, lambda name: path.parent / name)
        forged = deepcopy(summary)
        long_run, short_run = forged["same_entry"]["workloads"]
        short_run["differential"]["candidate"][shared] = long_run["activation"]["candidate"]
        with self.assertRaisesRegex(WorkspaceError, "Comparison differential evidence failed"):
            checked_same_entry(self.workspace, forged, lambda name: path.parent / name)
        with self.assertRaisesRegex(WorkspaceError, "Required activation test did not pass"):
            self.measure_spec(spec, "shared-activation-skipped", skip_activation=True)

    def test_same_fallback_still_requires_distinct_mode_activations(self):
        spec = self.comparison_spec("fusion")
        for mode in spec["workloads"][1]["modes"].values():
            mode["test"] = "TestCopy/Fallback"
        receipt = self.measure_spec(spec, "fallback-activation")
        path = self.root / receipt["path"]
        summary = read_json(path)
        activations = summary["same_entry"]["workloads"][1]["activation"]
        for prefix in ("", "./"):
            with self.subTest(prefix=prefix):
                activations["candidate"] = prefix + activations["baseline"]
                with self.assertRaisesRegex(WorkspaceError, "activation"):
                    checked_same_entry(self.workspace, summary, lambda name: path.parent / name)

    def test_comparison_pair_keeps_fusion_sve_and_combined_receipts_distinct(self):
        specs = [self.comparison_spec(purpose) for purpose in ("fusion", "sve_increment", "combined")]
        refs = [self.measure_spec(spec, spec["comparison"]["purpose"]) for spec in specs]
        checked = validate_comparison_pair(self.workspace, *refs)
        self.assertEqual(checked["status"], "verified")
        comparisons = checked["comparisons"]
        for purpose, baseline, candidate in (("fusion", "unfused", "fused"),
                                             ("sve_increment", "fused", "fused-sve"),
                                             ("combined", "unfused", "fused-sve")):
            measurement = comparisons[purpose]["measurements"][0]
            self.assertEqual(measurement["baseline_identity"], baseline)
            self.assertEqual(measurement["candidate_variant"], candidate)
            self.assertEqual(comparisons[purpose]["same_entry"]["workloads"][1]["committed"],
                             {"baseline": 0, "candidate": 0})
        with self.assertRaisesRegex(WorkspaceError, "Expected a receipt for sve_increment"):
            validate_comparison_pair(self.workspace, refs[0], refs[2])

    def test_fusion_receipt_requires_same_route_named_variant_and_committed_work(self):
        spec = self.comparison_spec("fusion")
        changed_route = deepcopy(spec)
        changed_route["workloads"][0]["modes"]["candidate"]["route"] = "sve"
        with self.assertRaisesRegex(WorkspaceError, "hold the route fixed"):
            self.measure_spec(changed_route, "mixed-route")
        changed_route["workloads"][0]["modes"]["baseline"]["route"] = "sve"
        with self.assertRaisesRegex(WorkspaceError, "without SVE"):
            self.measure_spec(changed_route, "both-sve")
        with self.assertRaisesRegex(WorkspaceError, "did not commit a nonzero batch"):
            self.measure_spec(spec, "empty-fusion", empty_commit="fused")
        with self.assertRaisesRegex(WorkspaceError, "frozen entry, workload and route"):
            self.measure_spec(spec, "wrong-variant", wrong_variant=True)

    def test_pair_rejects_a_different_common_control_or_workload(self):
        fusion, sve = self.comparison_spec("fusion"), self.comparison_spec("sve_increment")
        left = self.measure_spec(fusion, "fusion")
        for field, value, message in (
            ("mode", "another-fused", "share the same fused control"),
            ("work_per_op", 63, "frozen workload"),
            ("scope", "public", "same entry, scope"),
        ):
            with self.subTest(field=field):
                changed = deepcopy(sve)
                if field == "mode":
                    changed["workloads"][0]["modes"]["baseline"]["variant"] = value
                elif field == "scope":
                    changed["comparison"][field] = value
                else:
                    changed["workloads"][0][field] = value
                right = self.measure_spec(changed, field)
                with self.assertRaisesRegex(WorkspaceError, message):
                    validate_comparison_pair(self.workspace, left, right)
        right = self.measure_spec(sve, "uncommitted-control", empty_commit="fused")
        with self.assertRaisesRegex(WorkspaceError, "did not commit work in both comparisons"):
            validate_comparison_pair(self.workspace, left, right)
        right = self.measure_spec(sve, "uncommitted-sve", empty_commit="fused-sve")
        with self.assertRaisesRegex(WorkspaceError, "fused SVE variant did not commit work"):
            validate_comparison_pair(self.workspace, left, right)

    def test_pair_rejects_changed_binary_or_tree(self):
        fusion, sve = self.comparison_spec("fusion"), self.comparison_spec("sve_increment")
        left = self.measure_spec(fusion, "fusion")
        alternate = self.root / "alternate.test"
        alternate.write_bytes(self.binary.read_bytes() + b"different")
        self.args.binary = self.binary = alternate
        right = self.measure_spec(sve, "altered-binary")
        with self.assertRaisesRegex(WorkspaceError, "same entry, scope, tree, binary"):
            validate_comparison_pair(self.workspace, left, right)

        self.args.binary = self.binary = self.root / "kernel.test"
        path = self.workspace.repo / "host.go"
        path.write_text("package sample\n\nvar Changed = true\n")
        self.workspace.git("add", "host.go")
        sve["result_tree"] = self.workspace.git("write-tree")
        right = self.measure_spec(sve, "altered-tree")
        with self.assertRaisesRegex(WorkspaceError, "same entry, scope, tree, binary"):
            validate_comparison_pair(self.workspace, left, right)


if __name__ == "__main__":
    unittest.main()
