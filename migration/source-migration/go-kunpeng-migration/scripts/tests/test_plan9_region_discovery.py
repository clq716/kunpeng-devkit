"""Regression tests for reviewing automatically proposed Plan 9 regions."""

from pathlib import Path
import sys
import tempfile
import unittest

from test_plan9_regions import AssemblyFixture, prefix_body


sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from plan9_region_discovery import discover_regions
from plan9_region_scope import trace_scope


def first_difference_body(*, mask=65535, advance=16, mismatch_register="BP"):
    return (
        (None, "XORQ CX, CX"),
        ("scan", "MOVOU (SI)(CX*1), X0; MOVOU (DI)(CX*1), X1; "
         f"PCMPEQB X1, X0; PMOVMSKB X0, BP; XORL ${mask}, BP; JNE mismatch"),
        ("advance", f"ADDQ ${advance}, CX; CMPQ CX, DX; JLT scan"),
        ("equal", "RET"),
        ("mismatch", f"BSFL {mismatch_register}, BP; ADDQ BP, CX; RET"),
    )


def indexed_writer_body(*, pack="VPSLLVQ Z4, Z3, Z6; VPORQ Z3, Z6, Z6; VPADDQ Z4, Z6, Z7",
                        store="VMOVDQU X7, (DX)", reachable=True, output="ADDQ $8, DX"):
    return (
        (None, "XORQ AX, AX" if reachable else "JMP done"),
        ("loop", "VPGATHERDD (AX)(Z2*4), K0, Z3" + ("; " + pack if pack else "")),
        ("write", f"{store}; {output}; CMPQ AX, BX; JLT loop"),
        ("done", "RET"),
    )


class RegionDiscoveryTest(unittest.TestCase):
    def discover(self, body):
        with tempfile.TemporaryDirectory(prefix="plan9-discovery-test-") as temp:
            fixture = AssemblyFixture(Path(temp), "kernel_amd64.s")
            function = fixture.add_function("·kernel(SB)", 0, body)
            cfg = fixture.write()
            return discover_regions(cfg, trace_scope(cfg, function["id"]))

    def test_bounded_first_difference_is_a_review_proposal(self):
        result = self.discover(first_difference_body())
        self.assertEqual(result["summary"], {"scoped_functions": 1, "proposals": 1})
        proposal, = result["proposals"]
        self.assertEqual(proposal["pattern"], "bounded-first-difference")
        self.assertEqual(proposal["status"], "needs-review")
        self.assertEqual([region["blocks"] for region in proposal["regions"]], [["b001", "b002"], ["b004"]])
        self.assertIn("BSFL", {item["op"] for item in proposal["evidence"]})
        self.assertTrue(proposal["unresolved"])
        self.assertNotIn("semantic_facts", proposal)
        self.assertEqual(proposal["id"], "bounded-first-difference:b001")

    def test_scalar_counted_loop_with_index_or_independent_pointer_steps(self):
        for pointer in (False, True):
            with self.subTest(pointer=pointer):
                proposal, = self.discover(prefix_body(pointer))["proposals"]
                self.assertEqual(proposal["pattern"], "bounded-first-difference")
                self.assertEqual(proposal["regions"][0]["role"], "scalar-compare-loop")
                self.assertIn("CMPB", {item["op"] for item in proposal["evidence"]})

    def test_prefix_needs_full_mask_matching_stride_and_mismatch_consumer(self):
        for options in ({"mask": 255}, {"advance": 8}, {"mismatch_register": "BX"}):
            with self.subTest(options=options):
                self.assertEqual(self.discover(first_difference_body(**options))["proposals"], [])

    def test_indexed_lookup_and_writer_record_separate_regions(self):
        result = self.discover(indexed_writer_body())
        proposal, = result["proposals"]
        self.assertEqual(proposal["pattern"], "indexed-lookup-and-ordered-writer")
        self.assertEqual([region["role"] for region in proposal["regions"]],
                         ["indexed-lookup", "precompute", "writer"])
        self.assertEqual([region["blocks"] for region in proposal["regions"]], [["b001"], ["b001"], ["b002"]])
        self.assertIn("VMOVDQU", {item["op"] for item in proposal["evidence"]})

    def test_lookup_value_flow_does_not_require_specific_packing_arithmetic(self):
        for pack, store in (("", "VMOVDQU X3, (DX)"), ("VPEXTRQ $0, X3, SI", "MOVQ SI, (DX)")):
            with self.subTest(pack=pack):
                result = self.discover(indexed_writer_body(pack=pack, store=store))
                proposal, = result["proposals"]
                self.assertEqual([region["role"] for region in proposal["regions"]], ["indexed-lookup", "writer"])

    def test_writer_discovery_needs_reachability_output_advance_and_related_evidence(self):
        for options in ({"reachable": False}, {"output": "ADDQ $8, SI"}, {"pack": ""},
                        {"pack": "VPXORD Z3, Z3, Z3", "store": "VMOVDQU X3, (DX)"}):
            with self.subTest(options=options):
                self.assertEqual(self.discover(indexed_writer_body(**options))["proposals"], [])


if __name__ == "__main__":
    unittest.main()
