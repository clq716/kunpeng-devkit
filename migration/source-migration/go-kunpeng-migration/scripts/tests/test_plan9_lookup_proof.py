import sys
import unittest
from pathlib import Path


sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from plan9_lookup_proof import parse_gather, prove_lookup  # noqa: E402


def instruction(line, op, *args):
    return {"line": line, "op": op, "args": args}


def proof(*instructions):
    graph = {"goarch": "amd64", "blocks": [{"id": "b0", "instructions": instructions}]}
    proposal = {"pattern": "indexed-lookup-and-ordered-writer", "regions": [{
        "role": "indexed-lookup", "blocks": ["b0"], "start_line": 1, "end_line": 10,
    }]}
    return prove_lookup(graph, proposal)


class TestLookupProof(unittest.TestCase):
    def test_contiguous_byte_load_and_widen_before_gather(self):
        result = proof(instruction(1, "VMOVDQU64", "(DI)", "X9"),
                       instruction(2, "VPMOVZXBD.Z", "X9", "K4", "Z9"),
                       instruction(3, "VPGATHERDD", "124(AX)(Z9*4)", "K4", "Z4"))
        self.assertEqual(result["proved_scope"], "chunk")
        self.assertEqual({key: item["value"] for key, item in result["semantic_facts"].items()},
                         {"operation": "u8-indexed-lookup", "element_bits": 32,
                          "index_bits": 8, "index_type": "unsigned"})
        self.assertEqual(result["evidence"][0]["gather"]["index_lane_bits"], 32)
        self.assertEqual(result["evidence"][0]["byte_source"]["load_line"], 1)
        self.assertEqual(result["evidence"][0]["index_maximum"], 255)
        self.assertFalse(result["unresolved"])
        self.assertEqual({item["code"] for item in result["host_blockers"]},
                         {"table-bounds", "mask-contract", "scratch-and-alias", "ordered-writer"})

    def test_register_byte_data_without_load_does_not_prove_contiguous_source(self):
        result = proof(instruction(1, "VPMOVZXBD.Z", "X9", "K4", "Z9"),
                       instruction(2, "VPGATHERDD", "(AX)(Z9*4)", "K4", "Z4"))
        self.assertEqual(result["semantic_facts"]["operation"]["value"], "indexed-lookup")
        self.assertEqual(result["semantic_facts"]["index_bits"]["value"], 32)
        self.assertEqual(result["semantic_facts"]["index_type"]["value"], "unsigned")

    def test_vex_shift_bounds_without_proving_table_bounds(self):
        result = proof(instruction(1, "VPSRLD", "$10", "Y8", "Y6"),
                       instruction(2, "VPAND", "mask<>+0(SB)", "Y6", "Y6"),
                       instruction(3, "VPGATHERDD", "Y7", "(AX)(Y6*4)", "Y9"))
        self.assertEqual(result["semantic_facts"]["index_type"]["value"], "unsigned")
        self.assertEqual(result["evidence"][0]["index_maximum"], 4194303)
        self.assertFalse("indices" in result["semantic_facts"])

    def test_unsupported_source_and_gather_shapes_do_not_create_proof(self):
        cases = [("(AX)(Z9*2)", "K4", "Z4"), ("(AX)(Z9*4)", "K0", "Z4"),
                 ("(AX)(Y9*4)", "K4", "Z4"), ("(AX)(Z9*4)", "K4", "Z9"),
                 ("Y6", "(AX)(Y6*4)", "Y9")]
        for args in cases:
            with self.subTest(args=args):
                self.assertIsNone(parse_gather(instruction(1, "VPGATHERDD", *args)))
        result = proof(instruction(1, "VPMOVZXBD.Z", "Y9", "K4", "Z9"),
                       instruction(2, "VPGATHERDD", "(AX)(Z9*4)", "K4", "Z4"))
        self.assertNotIn("index_type", result["semantic_facts"])
        self.assertEqual(result["unresolved"][0]["code"], "signed-index-range")


if __name__ == "__main__":
    unittest.main()
