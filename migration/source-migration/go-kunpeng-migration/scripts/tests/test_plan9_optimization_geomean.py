"""Check the phase-6 performance rollup without executing any benchmarks."""

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))
sys.dont_write_bytecode = True

from plan9_optimization_geomean import summarize
from plan9_workspace import WorkspaceError, sha256_file


def workload(name, baseline="original_arm64", role="representative"):
    return {"id": name, "baseline_kind": baseline, "role": role}


def timing(name, before, after, **extra):
    return {"id": name, "baseline_ns_per_op": before, "candidate_ns_per_op": after, **extra}


class OptimizationGeomeanTest(unittest.TestCase):
    def test_frozen_workload_coverage_negative_results_and_separate_baselines(self):
        workloads = [
            workload("wins"), workload("slows"), workload("missing"),
            workload("relative", "arm64_scalar"), workload("absolute", "absolute"),
            workload("probe", role="boundary"),
        ]
        measurements = [
            timing("wins", 100, 50), timing("slows", 100, 125, significant=False),
            timing("relative", 100, 100), timing("probe", 100, 1),
        ]
        result = summarize(workloads, measurements, source="verified_default")
        original, scalar = result["groups"]
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["representative_count"], 5)
        self.assertEqual((original["count"], original["expected_count"]), (2, 3))
        self.assertAlmostEqual(original["geomean_speedup"], (2 * 0.8) ** 0.5)
        self.assertAlmostEqual(original["geomean_time_reduction"], 1 - 1 / (2 * 0.8) ** 0.5)
        self.assertEqual(scalar["geomean_speedup"], 1)
        self.assertEqual([row["id"] for row in result["excluded"]], ["missing", "absolute", "probe"])

    def test_missing_pairs_do_not_imply_no_performance_change(self):
        result = summarize([workload("missing")], [], source="verified_default")
        self.assertEqual(result["status"], "unavailable")
        self.assertIsNone(result["groups"][0]["geomean_speedup"])
        repeated = timing("missing", 100, 200)
        with self.assertRaisesRegex(WorkspaceError, "repeated final workload"):
            summarize([workload("missing")], [repeated, repeated], source="verified_default")

    def test_cli_uses_raw_medians_and_rejects_changed_samples(self):
        with tempfile.TemporaryDirectory(prefix="optimization-summary-test-") as directory:
            root = Path(directory)
            repo = root / "candidate"
            subprocess.run(["git", "init", "-q", repo], check=True)
            before, after = root / "before.txt", root / "after.txt"
            for path, durations in ((before, (10, 50, 500)), (after, (5, 25, 600))):
                path.write_text("".join(f"BenchmarkRead-8 1 {value} ns/op\n" for value in durations),
                                encoding="utf-8")
            pair = {
                "benchmark": "BenchmarkRead-8",
                "baseline_samples": {"path": before.name, "sha256": sha256_file(before)},
                "candidate_samples": {"path": after.name, "sha256": sha256_file(after)},
            }
            spec = root / "comparisons.json"
            spec.write_text(json.dumps({"schema_version": 1, "workloads": [
                {**workload("primary"), "comparison": pair},
            ]}), encoding="utf-8")
            argv = [sys.executable, "-B", SCRIPTS / "plan9_optimization_geomean.py",
                    "--work-dir", root, "--repo", repo, "--comparisons", spec]
            result = subprocess.run(argv, capture_output=True, text=True, check=True)
            report = json.loads(result.stdout)
            self.assertEqual(report["status"], "complete")
            self.assertEqual(report["groups"][0]["geomean_speedup"], 2)
            after.write_text("BenchmarkRead-8 1 1 ns/op\n", encoding="utf-8")
            failed = subprocess.run(argv, capture_output=True, text=True)
            self.assertEqual(failed.returncode, 1)
            self.assertIn("Artifact digest mismatch", failed.stderr)


if __name__ == "__main__":
    unittest.main()
