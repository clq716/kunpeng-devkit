from pathlib import Path
import sys
import tempfile
import unittest


sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from plan9_entry_bench import compare_samples, samples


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


if __name__ == "__main__":
    unittest.main()
