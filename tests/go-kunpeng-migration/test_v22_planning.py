"""Replay the v20 lost-target / scalar-parent bug from its archived opportunity."""
import json
from pathlib import Path
import subprocess
import tempfile
import unittest

from test_complete_loop import HERE
from plan9_auto_plan import entry_trial_issue, execution_order, resource_spec, verify_alternative
from plan9_regional import eligibility_reviews, opportunities
from plan9_resources import model_only_composition
from plan9_runtime import RUNTIME_FILE, capabilities
from plan9_sve_execution import SCRIPTS, assembler_examples, scoped_semantics
from plan9_tasks import create_handoff, planned_features
from plan9_workspace import WorkspaceError, read_json, ref, write_json


class BoundOpportunity(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / "analysis"
        self.root.mkdir()
        self.source = Path(temporary.name) / "source"
        self.source.mkdir()
        self.regression = read_json(HERE / "v20/generation-failure.json")
        target = self.root / RUNTIME_FILE
        target.parent.mkdir()
        words = [(1 << 22) | (1 << 1), 0]
        write_json(target, {"schema_version": 1, "target": {"hwcap": words, "sve_vl_bytes": 32,
                          **capabilities(words, 32)}, "parent": {"model": {"providerID": "test", "id": "generator"}}})
        (self.source / "demo_amd64.s").write_text("TEXT ·copy(SB), 0, $0\n RET\n")
        self.hints = {"build_context": {"goos": "linux", "goarches": ["amd64", "arm64"], "tags": [],
                                       "evidence": "Integer loop in the source package"},
                      "cfg_gap": "This replay checks the handoff independently of the parser",
                      "manual_functions": [{"id": "amd64:demo_amd64.s:·copy(SB)", "file": "demo_amd64.s", "symbol": "·copy(SB)", "goarch": "amd64",
                                            "evidence": "Source declaration in demo_amd64.s"}]}

    def handoff(self, hints, filename):
        write_json(self.root / filename, hints)
        create_handoff(self.root, self.source, None, filename, "handoff.json", require_runtime=True)
        return read_json(self.root / "handoff.json")

    def test_empty_features_cannot_erase_the_target_and_parent(self):
        with self.assertRaisesRegex(WorkspaceError, "conflicts with the measured"):
            self.handoff({**self.hints, "build_context": {**self.hints["build_context"],
                "features": self.regression["features_received"]}}, "stale.json")
        graph = self.handoff(self.hints, "valid.json")
        context = graph["build_context"]
        ws = type("View", (), {"root": self.root})()
        self.assertEqual(planned_features(ws, graph), ["asimd", "sve"])
        source = {"id": self.regression["function_id"], "sve_regions": [self.regression["sve_region"]],
                  "context": {"build_context": context, "features": context["features"]},
                  "loop_candidates": [{**self.regression["loop"], "scope":"complete_loop"}]}
        directions = list(opportunities(source))
        outer, = [row for row in directions if row.get("scope") == "complete_loop"]
        self.assertEqual(outer["isa"], "sve")
        self.assertEqual(outer["next_action"], "model_generate")
        self.assertIn(self.regression["sve_region"]["region_id"], [row["region_id"] for row in directions])
        self.assertEqual(list(eligibility_reviews({**source, "sve_regions": [{
            **self.regression["sve_region"], "required_features": ["unprobed-ext"]}]}))[0]["status"],
                         "target_features_unknown")

    def test_contract_rejected_block_selects_actual_model_composition(self):
        region = {"function_id": "source", "region_id":"body", "template_id":"prefix-sve",
                  "source_lines":[1,2], "generation_route":"candidate", "isa":"sve"}
        source = {"id":"source", "instructions":{"1":"CMPB AL, BL","2":"JE commit"},
                  "templates":{"candidates":[]}, "blocks":[], "mappings":[], "executable_rules":[],
                  "context":{"features":["sve"], "cfg":{}}, "sve_regions":[region]}
        trial = {"function_id":"source", "entry":"Write", "package":"records", "inputs":[{"fixture":"input"}],
                 "first_entry":{"implementation":{"symbol":"write", "file":"work_arm64.s"}, "test":"TestWrite"}}
        result = resource_spec(None, {"path":"inspection","sha256":"snapshot"}, source, region, trial, revision=1)
        self.assertEqual(result["generation"]["mode"],"compose")
        self.assertEqual(result["regional_sve"]["template_id"], "prefix-sve")
        self.assertTrue(model_only_composition(result["regional_sve"], result["generation"]))
        empty = {"mode": "compose", "blocks": []}
        self.assertFalse(model_only_composition(result["regional_sve"], empty))
        self.assertFalse(model_only_composition({}, result["generation"]))
        self.assertFalse(model_only_composition(result["regional_sve"], {**result["generation"], "mode":"candidate"}))
        self.assertTrue(model_only_composition({"region_id":"unmatched", "template_id":None}, empty))
        self.assertEqual(result["functions"][0]["model_gaps"][0]["source_lines"], [1,2])
        verify_alternative(None, None, {"source":source}, result["regional_sve"], result["generation"])
        with self.assertRaisesRegex(WorkspaceError, "reproducible template contract"):
            verify_alternative(None, None, {"source":source}, result["regional_sve"],
                               {**result["generation"],"template_rejection":{"contract_error":"operator preferred scalar"}})

    def test_incomplete_real_entry_identifies_the_shared_missing_input(self):
        task = {"write_paths":["scan_arm64.s"]}
        trial = {"inputs":[], "first_entry":{"file":"records.go", "symbol":"Scan", "test":"TestEntry",
                 "implementation":{"file":"scan_arm64.s", "symbol":"·scan"}}}
        self.assertEqual(entry_trial_issue(trial, task), "Missing first_entry fields: overlays")
        trial["first_entry"]["overlays"] = []
        self.assertIsNone(entry_trial_issue(trial, task))

    def test_real_vector_pair_precedes_alphabetically_first_scalar_function(self):
        outer = {**self.regression["loop"], "scope":"complete_loop", "isa":"sve"}
        inner = {**self.regression["sve_region"], "isa":"sve", "generation_route":"candidate"}
        scalar = {"region_id":"loop", "isa":"scalar"}
        queued = {(name, r["region_id"], ""):(0, {}, {}, {"id":name}, r)
                  for name, r in (("aaa", scalar), ("zzz", outer), ("zzz", inner))}
        order = execution_order(None, {"runtime_context":"bound","tasks":[]}, queued)
        self.assertEqual([key[1] for key in order], [inner["region_id"],outer["region_id"],scalar["region_id"]])
        ws = type("View", (), {"root": self.root, "path": self.root.joinpath,
                                "relative": lambda _, p: str(p.relative_to(self.root))})()
        samples = self.root / "original.txt"
        samples.write_text("BenchmarkCold 2 17 ns/op\nBenchmarkHot 2 811 ns/op\n")
        baseline = self.root / "baseline.json"
        measured = [{"entry": name, "benchmark": "Benchmark" + name, "samples": ref(ws, samples)}
                    for name in ("Cold", "Hot")]
        write_json(baseline, {"results": [{"status": "measured", "workloads": measured}]})
        for key, value in tuple(queued.items()):
            if key[0] == "zzz":
                queued[("bbb", *key[1:])] = (*value[:3], {"id": "bbb"}, value[4])
        task = {"business_entries": [{"entry": "Hot", "functions": ["zzz"]},
                                      {"entry": "Cold", "functions": ["bbb"]}]}
        order = execution_order(ws, {"runtime_context":"bound", "tasks":[task], "baseline": ref(ws, baseline)}, queued)
        self.assertEqual([key[0] for key in order], ["zzz", "zzz", "bbb", "bbb", "aaa"])

    def test_model_repair_gets_operand_examples_from_the_actual_sdk(self):
        asm = self.root / "src/cmd/asm/internal/asm/testdata"
        asm.mkdir(parents=True)
        (asm / "arm64enc.s").write_text("  LSL R27, R24, R21 // verified encoding\n")
        (asm / "arm64error.s").write_text("  LSLV R1, R2, R3 // rejected syntax\n")
        excerpt = assembler_examples(self.root, 'candidate_arm64.s:128: unrecognized instruction "LSLV"')
        self.assertEqual(excerpt["LSLV"], [{"instruction":"LSL R27, R24, R21","source":"arm64enc.s","line":1}])

    def test_parent_sees_source_abi_and_its_own_effects(self):
        child = {"contract": {"semantic_facts": {"effects": {"value": "read-only", "evidence": "Child loads bytes"}}}}
        outer = {"region_id": "outer", "scope": "complete_loop", "effects": [{"kind": "write", "line": 7}]}
        actual = scoped_semantics(child, outer)
        self.assertEqual(actual["contract"]["semantic_facts"]["effects"]["source_lines"], [7])
        self.assertEqual(scoped_semantics(child, {"scope": "loop_block"}), child)
        self.assertEqual(actual["scope_conflict"]["superseded_effect_claim"]["value"], "read-only")
        files = {"entry_amd64.go": "package sampler\nfunc scan(*State) int",
                 "state.go": "package sampler\ntype State struct { data [N]Slot }\ntype Slot uint16",
                 "width_amd64.go": "package sampler\nconst ( Small=iota; N )",
                 "width_arm64.go": "package sampler\nconst N=1234",
                 "unused.go": "package sampler\ntype OtherState uint64"}
        result = subprocess.run(["go", "run", str(SCRIPTS / "plan9_go_declarations.go"), "--abi-dependencies"],
                                text=True, capture_output=True, check=True, input=json.dumps({
                                    "Symbol":"scan", "Files":files, "Goos":"linux", "Goarch":"amd64"}))
        self.assertEqual([(row["file"],row["line"]) for row in json.loads(result.stdout)],
                         [("state.go",2),("state.go",3),("width_amd64.go",2)])


if __name__ == "__main__":
    unittest.main()
