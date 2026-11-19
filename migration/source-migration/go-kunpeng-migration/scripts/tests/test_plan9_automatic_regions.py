"""Exercise the automatic scan independently of reviewed semantic inputs."""

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from test_plan9_regions import AssemblyFixture, BLOCKS, prefix_body, write_json


class AutomaticRegionsTest(unittest.TestCase):
    def test_project_scan_deduplicates_variants_and_checks_source_bytes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            fixture = AssemblyFixture(root, "compare_amd64.s")
            fn = fixture.add_function("·prefix(SB)", 32, prefix_body(False))
            fixture.add_function("·adjusted(SB)", 32, prefix_body(True, one_based=True))
            cfg = write_json(root / "cfg.json", fixture.write())
            argv = [sys.executable, "-B", str(BLOCKS), "analyze", "--cfg", str(cfg),
                    "--project-root", directory, "--go-version", "1.16", "--features", "asimd", "sve"]

            result = subprocess.run(argv, check=True, capture_output=True, text=True)
            analysis = json.loads(result.stdout)
            counts = analysis["summary"]
            self.assertEqual(counts["scanned_functions"], 2)
            self.assertEqual(counts["discovered_functions"], 2)
            self.assertEqual(counts["matched_kernel_functions"], 1)
            self.assertEqual(counts["pending_kernel_functions"], 1)
            self.assertEqual(counts["generatable_sve_kernel_functions"], 1)
            prefix = next(item for item in analysis["regions"] if item["kernel_match"]["function_id"] == fn["id"])
            self.assertEqual(prefix["host_status"], "pending")
            self.assertEqual(prefix["semantic_facts"]["chunk_bytes"]["value"], 1)
            self.assertEqual({item["isa"] for item in prefix["kernel_match"]["families"][0]["variants"]},
                             {"scalar", "neon", "sve"})

            source_file = root / fixture.file
            original = source_file.read_bytes()
            source_file.write_bytes(original.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n"))
            checkout = subprocess.run(argv, check=True, capture_output=True, text=True)
            self.assertEqual(json.loads(checkout.stdout)["summary"], counts)

            with source_file.open("a") as source:
                source.write("// changed after CFG extraction\n")
            stale = subprocess.run(argv, capture_output=True, text=True)
            self.assertNotEqual(stale.returncode, 0)
            self.assertIn("Source SHA-256 differs from CFG", stale.stderr)

    def test_whole_signature_search_normalizes_argument_names_and_builtin_aliases(self):
        argv = [sys.executable, "-B", str(BLOCKS.with_name("plan9_templates.py")), "search", "prefix",
                "--abi", "ABI0", "--signature"]
        for declaration, expected in [("func common(left []uint8, right []byte) int", True),
                                      ("func common([]byte, []byte) (matched int)", True),
                                      ("func common(a, b []byte) bool", False),
                                      ("func common(a, b []uint32) int", False)]:
            with self.subTest(declaration=declaration):
                result = subprocess.run(argv + [declaration], check=True, capture_output=True, text=True)
                self.assertEqual(bool(json.loads(result.stdout)["candidates"]), expected)


if __name__ == "__main__":
    unittest.main()
