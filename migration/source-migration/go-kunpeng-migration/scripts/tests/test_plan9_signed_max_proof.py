"""Regression cases for signed maximum proof and host-path boundaries."""

from pathlib import Path
import sys
import tempfile
import unittest

from test_plan9_regions import AssemblyFixture


sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from plan9_region_scope import trace_scope
from plan9_signed_max_proof import discover_signed_max_regions, prove_signed_max


BODY = (
    (None, "MOVQ values_base+0(FP), R8; MOVQ values_len+8(FP), R9; XORQ CX, CX; CMPQ R9, $0; JE done"),
    (None, "XORQ DI, DI; MOVLQZX (R8), CX; CMPB ·hasSIMD(SB), $0; JE loop"),
    (None, "UD2; JMP done"),
    ("loop", "MOVLQZX (R8)(DI*4), R11; CMPL R11, CX; CMOVLGT R11, CX; INCQ DI; CMPQ DI, R9; JNE loop"),
    ("done", "MOVL CX, ret+24(FP); RET"),
)


class SignedMaxProofTest(unittest.TestCase):
    def graph(self, old="", new=""):
        body = tuple((label, code.replace(old, new)) for label, code in BODY)
        with tempfile.TemporaryDirectory(prefix="plan9-i32-max-proof-") as directory:
            fixture = AssemblyFixture(Path(directory), "reducer_amd64.s")
            function = fixture.add_function("·reduce(SB)", 0, body)
            cfg = fixture.write()
        return trace_scope(cfg, function["id"])["functions"][0]

    def test_derives_signed_contract_on_the_scalar_path(self):
        graph = self.graph()
        proposal, = discover_signed_max_regions(graph)
        result = prove_signed_max(graph, proposal)
        facts = {key: fact["value"] for key, fact in result["semantic_facts"].items()}

        self.assertEqual(result["proved_scope"], "loop")
        self.assertEqual(facts["result"], "signed-maximum-or-zero")
        self.assertTrue(facts["permits_empty"])
        self.assertFalse(result["unresolved"])
        self.assertIn("source-alternate-paths", {item["code"] for item in result["host_blockers"]})
        self.assertNotIn("UD2", {item["op"] for item in result["evidence"]})

    def test_different_loop_semantics_do_not_create_a_proposal(self):
        for old, new in (("CMOVLGT", "CMOVLHI"), ("CMOVLGT", "CMOVLLT"),
                         ("CMPL R11, CX", "CMPL CX, R11"), ("DI*4", "DI*8")):
            with self.subTest(change=(old, new)):
                self.assertEqual(discover_signed_max_regions(self.graph(old, new)), [])

    def test_incompatible_entry_or_exit_keeps_proposal_unproved(self):
        for old, new in (("CMPQ R9, $0", "CMPQ R9, $1"), ("JE done", "JNE done"),
                         ("XORQ DI, DI", "MOVQ $1, DI"), ("MOVL CX, ret+24(FP)", "MOVL R11, ret+24(FP)")):
            with self.subTest(change=(old, new)):
                graph = self.graph(old, new)
                proposal, = discover_signed_max_regions(graph)
                result = prove_signed_max(graph, proposal)
                self.assertEqual(result["proved_scope"], "none")
                self.assertFalse(result["semantic_facts"])
                self.assertEqual(result["unresolved"][0]["code"], "signed-max-path")


if __name__ == "__main__":
    unittest.main()
