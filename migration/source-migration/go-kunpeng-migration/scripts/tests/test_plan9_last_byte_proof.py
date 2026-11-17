import copy
from pathlib import Path
import sys
import unittest


sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from plan9_last_byte_proof import discover_last_byte_regions, prove_last_byte  # noqa: E402


def make_graph():
    specs = [
        ("setup", [("MOVD", "AX", "X0"), ("VPBROADCASTB", "X0", "Y0"),
                   ("MOVD", "CX", "X1"), ("VPBROADCASTB", "X1", "Y1"), ("LEAQ", "-32(SI)(BX*1)", "DI")]),
        ("head", [("CMPQ", "DI", "SI"), ("JBE", "tail")]),
        ("scan", [("VMOVDQU", "(DI)", "Y2"), ("VPCMPEQB", "Y0", "Y2", "Y3"),
                  ("VPCMPEQB", "Y1", "Y2", "Y4"), ("VPOR", "Y3", "Y4", "Y3"),
                  ("VPMOVMSKB", "Y3", "DX"), ("BSRL", "DX", "DX"), ("JNZ", "found")]),
        ("step", [("SUBQ", "$32", "DI"), ("JMP", "head")]),
        ("tail", [("RET",)]),
        ("found", [("RET",)]),
    ]
    blocks = [{"id": name, "instructions": [{"line": start * 10 + i, "op": op, "args": args}
                                            for i, (op, *args) in enumerate(items)]}
              for start, (name, items) in enumerate(specs, 1)]
    edges = [{"from": start, "to": end, "kind": kind} for start, end, kind in (
        ("setup", "head", "next"), ("head", "scan", "fallthrough"), ("head", "tail", "taken"),
        ("scan", "found", "taken"), ("scan", "step", "fallthrough"), ("step", "head", "jump"),
    )]
    loop = {"header": "head", "blocks": ["head", "scan", "step"], "back_edges": [edges[5]], "entries": [edges[0]]}
    return {"goarch": "amd64", "blocks": blocks, "edges": edges, "loop_hints": [loop]}


class TestLastByteProof(unittest.TestCase):
    def test_reverse_chunk_with_two_broadcasts(self):
        graph = make_graph()
        proposal, = discover_last_byte_regions(graph)
        result = prove_last_byte(graph, proposal)
        self.assertEqual(result["proved_scope"], "chunk")
        self.assertEqual(result["semantic_facts"]["result"]["value"], "last-match-or-minus-one")
        self.assertEqual({item["code"] for item in result["host_blockers"]},
                         {"chunk-range", "state-and-result", "other-paths"})

    def test_forward_search_and_invalid_lane_data_do_not_match(self):
        graph = make_graph()
        for name, block, index, field, value in (
                ("select-lowest", 2, 5, "op", "BSFL"),
                ("advance-forward", 3, 0, "op", "ADDQ"),
                ("unproven-splat", 0, 3, "args", ["X0", "Y7"]),
                ("clobber-needle", 2, 1, "args", ["Y0", "Y2", "Y1"]),
                ("clobber-cursor", 2, 5, "args", ["DX", "DI"]),
                ("zero-mask-branch", 2, 6, "op", "JZ"),
        ):
            with self.subTest(name=name):
                changed = copy.deepcopy(graph)
                changed["blocks"][block]["instructions"][index][field] = value
                self.assertFalse(discover_last_byte_regions(changed))


if __name__ == "__main__":
    unittest.main()
