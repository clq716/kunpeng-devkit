"""Regression test for multiple CFG instructions on one macro source line."""

from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from plan9_blocks import DEFAULT_BLOCKS, DEFAULT_CSV, load_catalog
from plan9_corpus import mapping_scanner, mapping_summary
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


if __name__ == "__main__":
    unittest.main()
