"""Tests for proofs of local byte prefix operations from reachable CFGs."""

from pathlib import Path
import sys
import tempfile
import unittest

from test_plan9_regions import AssemblyFixture, prefix_body
from test_plan9_region_discovery import first_difference_body, wide_prefix_body


sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from plan9_prefix_proof import prove_prefix
from plan9_region_discovery import discover_regions
from plan9_region_scope import trace_scope


class PrefixProofTest(unittest.TestCase):
    def graph_with_lead(self, body):
        with tempfile.TemporaryDirectory(prefix="plan9-prefix-proof-") as directory:
            fixture = AssemblyFixture(Path(directory), "compare_amd64.s")
            function = fixture.add_function("·compare(SB)", 0, body)
            cfg = fixture.write()
        scope = trace_scope(cfg, function["id"])
        proposal, = discover_regions(cfg, scope)["proposals"]
        return scope["functions"][0], proposal

    def test_proves_chunk_including_cursor_updates_but_not_host(self):
        body = first_difference_body()
        guard = (None, "SUBQ $16, DX; CMPQ CX, DX; JGE equal")
        graph, proposal = self.graph_with_lead((guard, *body[1:]))

        result = prove_prefix(graph, proposal)
        self.assertEqual(result["proved_scope"], "chunk")
        self.assertEqual(result["unresolved"], [])
        self.assertEqual(result["semantic_facts"]["chunk_bytes"]["value"], 16)
        self.assertEqual(result["semantic_facts"]["result"]["value"], "first-difference-or-length")
        self.assertEqual(result["loop_guard"]["relation"], "signed <")
        self.assertEqual(result["loop_guard"]["limit_subtracts_chunk"]["op"], "SUBQ")
        self.assertEqual({item["code"] for item in result["host_blockers"]},
                         {"caller-readable-span", "host-binding"})
        self.assertEqual({item["block"] for item in result["evidence"]},
                         {"b000", "b001", "b002", "b004"})

    def test_proves_32_byte_values_without_claiming_unknown_entry(self):
        body = tuple((label, code.replace("MOVOU", "VMOVDQU").replace("X0", "Y0").replace("X1", "Y1")
                      .replace("PCMPEQB Y1, Y0", "VPCMPEQB Y1, Y0, Y0")
                      .replace("PMOVMSKB", "VPMOVMSKB"))
                     for label, code in first_difference_body(mask=0xFFFFFFFF, advance=32))
        graph, proposal = self.graph_with_lead(body)

        result = prove_prefix(graph, proposal)
        self.assertEqual(result["proved_scope"], "chunk")
        self.assertEqual(result["semantic_facts"]["chunk_bytes"]["value"], 32)
        self.assertIsNone(result["loop_guard"])
        self.assertIn("loop-guard-unproved", {item["code"] for item in result["host_blockers"]})

    def test_proves_64_byte_predicate_chunks_without_claiming_tail(self):
        graph, proposal = self.graph_with_lead(wide_prefix_body())
        result = prove_prefix(graph, proposal)

        self.assertEqual(result["proved_scope"], "chunk")
        self.assertEqual(result["semantic_facts"]["chunk_bytes"]["value"], 64)
        self.assertFalse(result["unresolved"])
        self.assertEqual(result["loop_guard"]["limit_subtracts_chunk"]["line"], graph["blocks"][0]["instructions"][0]["line"])
        self.assertEqual({item["block"] for item in result["evidence"]}, {"b000", "b001", "b002", "b005"})
        self.assertIn("shared-mismatch-exit", {item["code"] for item in result["host_blockers"]})

    def test_declines_truncating_zmm_mask_when_given_a_proposal(self):
        graph, proposal = self.graph_with_lead(wide_prefix_body())
        mismatch = next(block for block in graph["blocks"] if block["id"] == "b005")
        mismatch["instructions"][1]["op"] = "TZCNTL"

        result = prove_prefix(graph, proposal)
        self.assertEqual(result["proved_scope"], "none")
        self.assertEqual(result["unresolved"][0]["code"], "returned-index-not-proved")

    def test_declines_cursor_written_to_different_register(self):
        body = tuple((label, code.replace("ADDQ BP, CX", "ADDQ BP, R12"))
                     for label, code in first_difference_body())
        graph, proposal = self.graph_with_lead(body)

        result = prove_prefix(graph, proposal)
        self.assertEqual(result["proved_scope"], "none")
        self.assertEqual(result["unresolved"][0]["code"], "returned-index-not-proved")
        self.assertFalse(result["semantic_facts"])

    def test_declines_masks_with_unproved_register_relationship(self):
        graph, proposal = self.graph_with_lead(first_difference_body())
        compare_block = next(block for block in graph["blocks"] if block["id"] == "b001")
        compare = next(item for item in compare_block["instructions"] if item["op"] == "PCMPEQB")
        compare["args"] = ["X3", "X0"]

        result = prove_prefix(graph, proposal)
        self.assertEqual(result["proved_scope"], "none")
        self.assertEqual(result["unresolved"][0]["code"], "mask-not-proved")

    def test_counts_single_byte_for_exact_indexed_and_pointer_scans(self):
        for pointer in (False, True):
            with self.subTest(pointer=pointer):
                graph, proposal = self.graph_with_lead(prefix_body(pointer))

                result = prove_prefix(graph, proposal)
                self.assertEqual(result["proved_scope"], "chunk")
                self.assertEqual(result["unresolved"], [])
                self.assertEqual(result["semantic_facts"]["chunk_bytes"]["value"], 1)
                self.assertEqual(result["loop_guard"]["cursor"], "CX")
                self.assertTrue(result["host_blockers"])

    def test_declines_scalar_scan_with_adjusted_result(self):
        graph, proposal = self.graph_with_lead(prefix_body(False, one_based=True))

        result = prove_prefix(graph, proposal)
        self.assertEqual(result["proved_scope"], "none")
        self.assertEqual(result["unresolved"][0]["code"], "scalar-exit-not-proved")


if __name__ == "__main__":
    unittest.main()
