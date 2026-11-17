"""Exercise the range and boundary checks on a printable-byte chunk."""

from copy import deepcopy
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from plan9_printable_proof import discover_printable_regions, prove_printable


def chunk_graph():
    texts = [
        ("MOVB $31, DL", "PINSRB $0, DX, X8", "VPBROADCASTB X8, Y8",
         "MOVB $126, DL", "PINSRB $0, DX, X9", "VPBROADCASTB X9, Y9"),
        ("CMPQ CX, $32", "JB done"),
        ("VMOVDQU (AX), Y0", "VPCMPGTB Y8, Y0, Y1", "VPCMPGTB Y9, Y0, Y0", "VPANDN Y1, Y0, Y0",
         "ADDQ $32, AX", "SUBQ $32, CX", "VPMOVMSKB Y0, DX", "XORL $0xffffffff, DX", "JNE reject"),
        ("RET",),
        ("SETEQ ret+16(FP)", "RET"),
    ]
    blocks = []
    for index, statements in enumerate(texts):
        instructions = []
        for line, text in enumerate(statements, index * 16 + 1):
            op, _, args = text.partition(" ")
            instructions.append({"op": op, "args": args.split(", ") if args else [], "line": line})
        blocks.append({"id": f"b{index:03d}", "instructions": instructions})
    edges = [(0, 1, "next"), (1, 2, "fallthrough"), (1, 3, "taken"), (2, 3, "fallthrough"), (2, 4, "taken")]
    return {"entry": "b000", "blocks": blocks, "gaps": [],
            "edges": [{"from": f"b{a:03d}", "to": f"b{b:03d}", "kind": kind} for a, b, kind in edges]}


class PrintableProofTest(unittest.TestCase):
    def test_proves_printable_range_and_keeps_host_open(self):
        graph = chunk_graph()
        proposal, = discover_printable_regions(graph)
        proof = prove_printable(graph, proposal)
        self.assertEqual(proof["proved_scope"], "chunk")
        self.assertEqual(proof["semantic_facts"]["predicate"]["value"], "printable-ascii-0x20-through-0x7e")
        self.assertTrue(proof["host_blockers"])

    def test_changed_threshold_bound_and_predecessor_do_not_get_accepted(self):
        good = chunk_graph()
        proposal, = discover_printable_regions(good)
        for block, instruction, args in [(0, 3, ["$127", "DL"]), (1, 0, ["CX", "$16"])]:
            with self.subTest(block=block, instruction=instruction):
                graph = deepcopy(good)
                graph["blocks"][block]["instructions"][instruction]["args"] = args
                self.assertEqual(prove_printable(graph, proposal)["proved_scope"], "none")
        graph = deepcopy(good)
        graph["edges"].append({"from": "b000", "to": "b002", "kind": "taken"})
        self.assertEqual(prove_printable(graph, proposal)["proved_scope"], "none")


if __name__ == "__main__":
    unittest.main()
