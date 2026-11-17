"""Proof controls for eight-byte x86 prefix comparisons."""

from copy import deepcopy
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

from test_plan9_regions import AssemblyFixture

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from plan9_region_scope import trace_scope
from plan9_word_prefix_proof import discover_word_prefix_regions, prove_word_prefix


class WordPrefixProofTest(unittest.TestCase):
    def graph(self, *, test=False, unequal=False, two_loads=False):
        left = "MOVQ (AX)(SI*1), BX"
        right = "MOVQ (CX)(SI*1), R8; XORQ R8, BX" if two_loads else "XORQ (CX)(SI*1), BX"
        compare = "; ".join((left, right, "TESTQ BX, BX")) if test else "; ".join((left, right))
        adjust = ("TZCNTQ BX, BX; SARQ $0x03, BX; LEAL (SI)(BX*1), SI; JMP done" if unequal else
                  "BSFQ BX, BX; SHRL $0x03, BX; LEAL (SI)(BX*1), SI; JMP done")
        matched = ("equal", "LEAL -8(DX), DX; LEAL 8(SI), SI; JMP done")
        mismatched = ("mismatch", adjust)
        branch = "JNE mismatch" if unequal else "JE equal"
        successors = (matched, mismatched) if unequal else (mismatched, matched)
        body = (("compare", f"{compare}; {branch}"), *successors, ("done", "RET"))
        with TemporaryDirectory() as directory:
            fixture = AssemblyFixture(Path(directory), "prefix_amd64.s")
            function = fixture.add_function("·bytes(SB)", 0, body)
            cfg = fixture.write()
        return trace_scope(cfg, function["id"])["functions"][0]

    def test_proves_both_branch_polarities_and_xor_zero_tests(self):
        for options in ({}, {"test": True}, {"unequal": True}, {"two_loads": True, "test": True}):
            with self.subTest(options=options):
                graph = self.graph(**options)
                proposal, = discover_word_prefix_regions(graph)
                proof = prove_word_prefix(graph, proposal)
                self.assertEqual(proof["proved_scope"], "chunk")
                self.assertEqual(proof["unresolved"], [])
                self.assertEqual(proof["chunk"]["cursor_bits"], 32)
                self.assertEqual(proof["semantic_facts"]["chunk_bytes"]["value"], 8)
                self.assertEqual(proof["semantic_facts"]["result"]["value"], "first-difference-or-length")
                self.assertEqual({blocker["code"] for blocker in proof["host_blockers"]},
                                 {"caller-readable-span", "host-binding"})

    def test_rejects_wrong_flags_inputs_shift_and_stride_even_for_existing_proposal(self):
        graph = self.graph(test=True)
        proposal, = discover_word_prefix_regions(graph)
        mutations = [
            (0, 0, {"args": ["(AX)(SI*1)", "CX"]}),   # Clobbers the other input base.
            (0, 1, {"args": ["(CX)(SI*2)", "BX"]}),  # Scaled index differs.
            (0, 2, {"args": ["BX", "AX"]}),            # TEST needs the full XOR result.
            (0, 3, {"op": "JNE"}),                    # BSF would run on a zero XOR.
            (1, 0, {"op": "BSFL"}),                   # Cannot see high word bits.
            (1, 1, {"args": ["$2", "BX"]}),           # Wrong bit-to-byte conversion.
            (2, 1, {"args": ["4(SI)", "SI"]}),        # Wrong equal-path increment.
        ]
        for block, index, change in mutations:
            with self.subTest(block=block, index=index, change=change):
                modified = deepcopy(graph)
                modified["blocks"][block]["instructions"][index].update(change)
                self.assertEqual(discover_word_prefix_regions(modified), [])
                self.assertEqual(prove_word_prefix(modified, proposal)["proved_scope"], "none")

    def test_rejects_extraction_gap_in_the_proved_slice(self):
        graph = self.graph()
        gap_line = graph["blocks"][0]["instructions"][1]["line"]
        graph["gaps"] = [{"file": graph["file"], "line": gap_line, "code": "unsupported-include"}]
        self.assertEqual(discover_word_prefix_regions(graph), [])


if __name__ == "__main__":
    unittest.main()
