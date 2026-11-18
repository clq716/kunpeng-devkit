"""Regression test for multiple CFG instructions on one macro source line."""

from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from plan9_blocks import DEFAULT_BLOCKS, DEFAULT_CSV, load_catalog
from plan9_corpus import mapping_scanner, mapping_summary
from plan9_resources import inspect_mappings, scoped_instructions
from query_plan9_mapping import MNEMONIC_INDEX_NAME, load_mnemonic_index


class CorpusMappingTest(unittest.TestCase):
    def test_preserves_each_expanded_form_and_its_position(self):
        catalog, corpus = load_catalog(DEFAULT_BLOCKS)
        mnemonics = load_mnemonic_index(DEFAULT_CSV.with_name(MNEMONIC_INDEX_NAME), corpus)
        scan = mapping_scanner(catalog, corpus, mnemonics,
                               {"comparison_go": "1.27.4", "target_features": ["crc32"]})
        scope = {"goarch": "amd64", "blocks": [{"id": "b000", "instructions": [
            {"line": 17, "text": "CRC32L AX, BX"},
            {"line": 17, "text": "SHRXQ CX, DX, R8"},
        ]}]}
        result = mapping_summary(scope, scan)
        self.assertEqual(result["expanded_instructions"], 2)
        self.assertEqual(result["corpus_hit_instructions"], 2)
        self.assertEqual(result["source_instruction_lines"], 1)
        self.assertEqual(result["corpus_hit_lines"], 1)
        self.assertEqual({rule["id"] for rule in result["rules"]}, {"crc32c-word", "shift-right-u64"})
        self.assertEqual({(form["line"], form["ordinal"]) for rule in result["rules"] for form in rule["source_forms"]},
                         {(17, 0), (17, 1)})


class CandidateMappingTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.catalog, cls.corpus = load_catalog(DEFAULT_BLOCKS)
        cls.mnemonics = load_mnemonic_index(DEFAULT_CSV.with_name(MNEMONIC_INDEX_NAME), cls.corpus)

    @staticmethod
    def block(*instructions):
        return {"instructions": [{"line": line, "text": text} for line, text in instructions]}

    def inspect(self, blocks, *, complete_order=True, observed=None):
        if observed is None:
            observed = scoped_instructions({}, {"blocks": blocks, "gaps": []})
        return inspect_mappings(
            {"goarch": "amd64", "instructions": {str(line): text for line, text in observed.items()}},
            self.catalog, self.corpus, self.mnemonics, ["crc32"], "1.27.4",
            source_blocks=blocks, complete_order=complete_order,
        )

    def test_increment_requires_nonprefixed_instruction_in_complete_cfg(self):
        cases = [
            ("ordinary", [self.block((5, "ADDL $1, (AX)"))], True, None, True),
            ("same line", [self.block((5, "LOCK"), (5, "ADDL $1, (AX)"))], True, None, False),
            ("preceding line", [self.block((4, "LOCK"), (5, "ADDL $1, (AX)"))], True, None, False),
            ("partial CFG", [self.block((5, "ADDL $1, (AX)"))], False, None, False),
            ("missing CFG", [], False, {5: "ADDL $1, (AX)"}, False),
            ("prefix in full snapshot", [self.block((4, "LOCK")), self.block((5, "ADDL $1, (AX)"))],
             True, {5: "ADDL $1, (AX)"}, False),
        ]
        for name, blocks, complete, observed, executable in cases:
            with self.subTest(name=name):
                mappings, rules = self.inspect(blocks, complete_order=complete, observed=observed)
                self.assertIn("S145", {value for form in mappings[0]["forms"] for value in form["record_ids"]})
                self.assertEqual(any(rule["id"] == "increment-u32" for rule in rules), executable)

    def test_line_based_mappings_do_not_claim_a_partial_expansion(self):
        for name, instructions, executable in (
            ("single instruction", [(5, "CRC32L AX, BX")], True),
            ("multiple expanded instructions", [(5, "NOP"), (5, "CRC32L AX, BX")], False),
        ):
            with self.subTest(name=name):
                mappings, rules = self.inspect([self.block(*instructions)])
                self.assertIn("V45", {value for form in mappings[0]["forms"] for value in form["record_ids"]})
                self.assertEqual(any(rule["id"] == "crc32c-word" for rule in rules), executable)


if __name__ == "__main__":
    unittest.main()
