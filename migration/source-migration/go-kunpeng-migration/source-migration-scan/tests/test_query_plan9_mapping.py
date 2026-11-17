import csv
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "query_plan9_mapping.py"
SPEC = importlib.util.spec_from_file_location("query_plan9_mapping", SCRIPT)
mapping = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(mapping)


def record(identifier, category="D", **values):
    row = dict.fromkeys(mapping.FIELDS, "")
    row.update(id=identifier, category=category, section="测试", **values)
    return row


class QueryMappingTests(unittest.TestCase):
    def setUp(self):
        self.records = [
            record("S01", amd64_plan9="MOVQ BX, AX", conditions="只能是64位；不改变 flags。", evidence_urls="https://example.test/a\nhttps://example.test/b"),
            record("V01", "U", amd64_plan9="PSHUFB", vector_route_id="KR01", sve2_category="E", sve_category="U", neon_category="U", conditions="原父项保留通用缺口"),
            record("V96", "E", parent_id="V01", amd64_plan9="PSHUFB 有限形式", vector_route_id="KR28", sve2_category="E", sve_category="E", neon_category="E", conditions="仅在完整前提成立时", vector_route_conditions="低128位限制", sve2_route="第一步\n第二步", vector_go_version="snapshot"),
        ]

    def write_csv(self, directory):
        path = Path(directory) / "mapping.csv"
        with path.open("w", encoding="utf-8-sig", newline="") as target:
            writer = csv.DictWriter(target, fieldnames=mapping.FIELDS)
            writer.writeheader()
            writer.writerows(self.records)
        return path

    def test_bom_multiline_and_full_conditions_survive_lookup(self):
        with tempfile.TemporaryDirectory() as directory:
            loaded = mapping.load_records(self.write_csv(directory))
        self.assertEqual(loaded, self.records)
        selected = mapping.select_records(loaded, query="movq")
        result = mapping.lookup_result(loaded, selected, 10)
        self.assertEqual(result["records"], [self.records[0]])
        self.assertIn("\n", result["records"][0]["evidence_urls"])

    def test_child_filter_keeps_unfiltered_parent_and_complete_routes(self):
        selected = mapping.select_records(self.records, identifiers=["V96", "V96"], category="E")
        result = mapping.lookup_result(self.records, selected, 10)
        self.assertEqual(result["returned"], 1)
        self.assertEqual(result["related_parents"], [self.records[1]])
        self.assertEqual(result["records"], [self.records[2]])
        self.assertEqual(result["relationships"]["V01"]["child_ids"], ["V96"])

    def test_parent_lookup_lists_children_without_reclassifying_parent(self):
        selected = mapping.select_records(self.records, identifiers=["V01"])
        result = mapping.lookup_result(self.records, selected, 10)
        self.assertEqual(result["records"][0]["category"], "U")
        self.assertEqual(result["relationships"]["V01"]["child_ids"], ["V96"])
        self.assertEqual(result["related_parents"], [])

    def test_route_category_is_independent_of_main_category(self):
        selected = mapping.select_records(self.records, category="U", route="SVE2", route_category="E")
        self.assertEqual([row["id"] for row in selected], ["V01"])
        self.assertEqual(len(mapping.select_records(self.records, route="SVE")), 2)

    def test_limit_and_no_results_are_explicit(self):
        result = mapping.lookup_result(self.records, self.records, 1)
        self.assertEqual((result["total"], result["returned"], result["truncated"]), (3, 1, True))
        selected = mapping.select_records(self.records, query="absent")
        result = mapping.lookup_result(self.records, selected, 10)
        self.assertEqual((result["total"], result["returned"], result["truncated"]), (0, 0, False))

    def test_cli_unknown_id_missing_route_and_missing_file_fail(self):
        with tempfile.TemporaryDirectory() as directory:
            path = self.write_csv(directory)
            for arguments in (["--id", "V999"], ["--route-category", "E"], ["--csv", str(path) + ".missing"]):
                result = subprocess.run([sys.executable, str(SCRIPT), "--csv", str(path), *arguments], capture_output=True, text=True)
                self.assertEqual(result.returncode, 2, result.stdout)
                self.assertTrue(result.stderr)
            result = subprocess.run([sys.executable, str(SCRIPT), "--csv", str(path), "--stats"], capture_output=True, text=True, check=True)
            stats = json.loads(result.stdout)["corpus_stats"]
            self.assertEqual(stats["records"], 3)
            self.assertEqual(stats["vector_route_groups"], 2)
            self.assertEqual(stats["child_records"], 1)

    def test_bad_parent_and_duplicate_ids_fail(self):
        with tempfile.TemporaryDirectory() as directory:
            self.records[2]["parent_id"] = "missing"
            with self.assertRaisesRegex(ValueError, "父项"):
                mapping.load_records(self.write_csv(directory))
            self.records[2]["parent_id"] = "V01"
            self.records.append(dict(self.records[0]))
            with self.assertRaisesRegex(ValueError, "重复"):
                mapping.load_records(self.write_csv(directory))

    def test_bundled_corpus_default_path_and_full_fields_from_unrelated_cwd(self):
        corpus = SCRIPT.parent.parent / "references" / "go-plan9-amd64-arm64-mapping.csv"
        with corpus.open(encoding="utf-8-sig", newline="") as source:
            rows = list(csv.DictReader(source))
        self.assertTrue(rows)
        self.assertEqual(len({row["id"] for row in rows}), len(rows))
        with tempfile.TemporaryDirectory() as directory:
            result = subprocess.run(
                [sys.executable, str(SCRIPT), "--limit", str(len(rows))],
                cwd=directory, capture_output=True, text=True, check=True,
            )
        output = json.loads(result.stdout)
        self.assertEqual(output["source"], str(corpus.resolve()))
        self.assertEqual(output["records"], rows)
        self.assertEqual((output["total"], output["returned"], output["truncated"]), (len(rows), len(rows), False))

    def test_bundled_corpus_child_queries_preserve_all_real_parent_records(self):
        corpus = SCRIPT.parent.parent / "references" / "go-plan9-amd64-arm64-mapping.csv"
        with corpus.open(encoding="utf-8-sig", newline="") as source:
            rows = list(csv.DictReader(source))
        by_id = {row["id"]: row for row in rows}
        children = [row for row in rows if row["parent_id"]]
        self.assertTrue(children)
        self.assertEqual(by_id["V96"]["parent_id"], "V21")
        self.assertEqual(by_id["V21"]["category"], "E")
        with tempfile.TemporaryDirectory() as directory:
            result = subprocess.run(
                [sys.executable, str(SCRIPT), "--id", *[row["id"] for row in children], "--limit", str(len(children))],
                cwd=directory, capture_output=True, text=True, check=True,
            )
        output = json.loads(result.stdout)
        self.assertEqual(output["records"], children)
        returned = {row["id"]: row for row in output["records"] + output["related_parents"]}
        for child in children:
            parent_id = child["parent_id"]
            self.assertEqual(returned[parent_id], by_id[parent_id])
            self.assertEqual(output["relationships"][child["id"]]["parent_id"], parent_id)
            self.assertEqual(
                output["relationships"][parent_id]["child_ids"],
                [row["id"] for row in children if row["parent_id"] == parent_id],
            )


if __name__ == "__main__":
    unittest.main()
