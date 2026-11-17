import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


SCAN = Path(__file__).resolve().parents[2] / "source-migration-scan"
QUERY = SCAN / "scripts" / "query_plan9_mapping.py"
CSV = SCAN / "references" / "go-plan9-amd64-arm64-mapping.csv"


class Plan9MappingTest(unittest.TestCase):
    def run_query(self, *arguments, status=0):
        result = subprocess.run([sys.executable, "-B", str(QUERY), *map(str, arguments)],
                                cwd=SCAN.parent.parent, capture_output=True, text=True)
        self.assertEqual(result.returncode, status, result.stderr)
        return json.loads(result.stdout) if status == 0 else result.stderr

    def ids(self, *arguments):
        return [row["id"] for row in self.run_query(*arguments)["records"]]

    def test_width_abbreviations_are_indexed_as_full_mnemonics(self):
        for mnemonic in ("KMOVW", "KMOVD", "kmovq", "KADDD", "KSHIFTRQ", "KUNPCKWD"):
            with self.subTest(mnemonic=mnemonic):
                self.assertEqual(self.ids("--query", mnemonic), ["V77"])
        self.assertEqual(self.ids("--query", "KMOV"), [])

    def test_exact_lookup_does_not_include_similar_names(self):
        self.assertEqual(self.ids("--query", "MOVOU"), ["V01", "V02", "V03"])
        self.assertEqual(self.ids("--query", "MASKMOVOU"), ["V35"])
        self.assertEqual(self.ids("--query", "MASKMOVDQU"), ["V35"])
        self.assertIn("V35", self.ids("--text", "MOVOU", "--limit", 390))

    def test_batched_queries_return_each_rule_once(self):
        self.assertEqual(self.ids("--query", "KMOVQ", "--query", "MOVOU X1, X0", "--query", "KMOVW"),
                         ["V01", "V02", "V03", "V77"])

    def test_assembly_line_and_parent_relationships(self):
        self.assertIn("C24", self.ids("--query", "next: lock; xaddq BX, (AX)"))
        result = self.run_query("--query", "next: vgf2p8affineqb.bcst $0, (AX), Z1, K1, Z0 // test",
                                "--id", "V133")
        self.assertEqual([row["id"] for row in result["records"]], ["V133"])
        self.assertEqual([row["id"] for row in result["related_parents"]], ["V103", "V89"])

    def test_route_filtering_and_stats_remain_available(self):
        result = self.run_query("--query", "VPOPCNTQ", "--route", "SVE", "--route-category", "D", "--stats")
        self.assertEqual(result["corpus_stats"]["records"], 390)
        self.assertEqual(result["matched_stats"]["route_categories"]["SVE"], {"D": 1})

    def test_custom_legacy_csv_keeps_id_and_text_lookup(self):
        with tempfile.TemporaryDirectory() as directory:
            old_csv = Path(directory) / "old.csv"
            shutil.copyfile(CSV, old_csv)
            self.assertEqual(self.ids("--csv", old_csv, "--id", "V77"), ["V77"])
            self.assertEqual(self.ids("--csv", old_csv, "--query", "V77"), ["V77"])
            self.assertIn("V35", self.ids("--csv", old_csv, "--text", "MASKMOVOU", "--limit", 390))
            self.assertEqual(self.ids("--csv", old_csv, "--query", "KMOVQ",
                                      "--mnemonic-index", CSV.with_name("go-plan9-amd64-mnemonics.json")), ["V77"])

    def test_incomplete_index_is_reported(self):
        with tempfile.TemporaryDirectory() as directory:
            index = Path(directory) / "index.json"
            index.write_text(json.dumps({"schema_version": 1, "mnemonics_by_id": {"V77": ["KMOVQ"]}}),
                             encoding="utf-8")
            error = self.run_query("--query", "KMOVQ", "--mnemonic-index", index, status=2)
            self.assertIn("ID 不一致", error)


if __name__ == "__main__":
    unittest.main()
