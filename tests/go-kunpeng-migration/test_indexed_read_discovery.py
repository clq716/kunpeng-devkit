"""A pipelined indexed transform must survive Stage 2 even with no model hint."""
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from test_complete_loop import SCRIPTS
from plan9_blocks import DEFAULT_BLOCKS
from plan9_indexed_reads import indexed_read, indexed_read_regions, scatter_address
from plan9_region_analysis import analyze_regions
from plan9_region_scope import function_scope
from plan9_regional import opportunities
from plan9_loop_scopes import local_regions
from plan9_runtime import capabilities
from plan9_tasks import PLAN_PATH, _seal_active_plan, active_plan, build_plan, create_handoff
from plan9_workspace import Workspace, WorkspaceError, read_json, ref, write_json

sys.path.insert(0, str(SCRIPTS / "tests"))
from test_plan9_regions import AssemblyFixture


class IndexedTransform(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        original, self.work = (Path(tmp.name) / name for name in ("original", "analysis"))
        original.mkdir()
        self.work.mkdir()
        fixture = AssemblyFixture(original, "transform_amd64.s")
        self.fun = fixture.add_function("·transform(SB)", 0, (
            (None, "VPGATHERDD Y7, (AX)(Y6*4), Y8; VPGATHERDQ Y1, 8(DX)(X2*4), Y3"),
            ("loop", "VPGATHERQQ (AX)(Z2*8), K2, Z3; VPSCATTERQQ Z3, K3, (DI)(Z4*8); DECQ CX; JNE loop"),
            ("done", "RET"),
            ("dead", "VGATHERDPS (BX)(Z4*4), K1, Z2; RET"),
        ))
        self.cfg = fixture.write()
        self.scope = function_scope(self.fun, [])
        write_json(self.work / "cfg.json", self.cfg)
        write_json(self.work / "hints.json", {"build_context": {
            "goos": "linux", "goarches": ["amd64"], "tags": [], "evidence": "Reachable transform instructions",
        }})
        create_handoff(self.work, original, "cfg.json", "hints.json", "handoff.json")
        self.source, = read_json(self.work / "handoff.json")["functions"]

    def test_setup_and_steady_state_with_masked_output_reach_stage4(self):
        setup, body = self.source["sve_regions"]
        self.assertEqual(setup["region_id"], "vector-indexed-read:b000")
        self.assertEqual(setup["source_lines"], [3, 4])
        self.assertEqual(body["region_id"], "indexed-lookup-and-ordered-writer:b001")
        self.assertEqual(body["source_lines"], [6, 7])
        outer, = self.source["loop_candidates"]
        child, = outer["children"]
        self.assertEqual((child["region_id"], child["source_lines"], child["isa"]),
                         ("vector-indexed-read:b001", [6], "sve"))
        write, = outer["effects"]
        self.assertEqual((write["kind"], write["line"], write["address"], write["masked"]),
                         ("write", 7, "(DI)(Z4*8)", True))
        matched = analyze_regions(read_json(DEFAULT_BLOCKS / "index.json"), self.cfg, {"functions":[self.scope]},
                                  features=["asimd", "sve"], version="1.16.15")
        observed = {**self.source, "automatic_regions": matched, "context": {"features": ["asimd", "sve"]}}
        rows = list(opportunities(observed))
        indexed = {row["region_id"]:row for row in rows}
        for region in (setup, child, body, outer):
            self.assertEqual(indexed[region["region_id"]]["isa"], "sve")
        for region in (setup, outer):
            self.assertEqual(indexed[region["region_id"]]["next_action"], "model_generate")

    def test_partial_and_complete_review_share_source_coverage(self):
        review = {"function_id": self.fun["id"], "region_id":"reviewed-setup", "source_lines":[3],
                  "evidence":"The initial table load feeds vector lanes."}
        partial = indexed_read_regions(self.scope, [review])
        self.assertEqual([row["source_lines"] for row in partial], [[3], [4], [6, 7]])
        self.assertEqual(indexed_read_regions(self.scope, partial), partial)
        full = [{**review, "source_lines":[3,4,6]}]
        self.assertEqual(indexed_read_regions(self.scope, full), full)

    def test_address_position_and_operand_class(self):
        def ins(op, *args):
            return {"op": op, "args": list(args)}
        self.assertTrue(indexed_read(ins("VGATHERQPD", "16(DI)(Z4*8)", "K2", "Z1")))
        self.assertTrue(indexed_read(ins("VGATHERDPS", "Y5", "(Y4*4)", "Y1")))
        for args in (("VPERMD", "Z1", "Z2", "Z3"), ("VPGATHERQQ", "AX", "(DI)(Z4*8)", "Z1"),
                     ("VPGATHERQQ", "(DI)(CX*8)", "K2", "Z1"), ("VPGATHERPF0QPD", "(DI)(Z4*8)", "K2", "Z1"),
                     ("VPSCATTERQQ", "Z1", "K2", "(DI)(Z4*8)")):
            self.assertFalse(indexed_read(ins(*args)))
        self.assertEqual(scatter_address(ins("VSCATTERQPD", "Z1", "K1", "-8(BX)(Z4*8)")), "-8(BX)(Z4*8)")
        self.assertIsNone(scatter_address(ins("VPSCATTERQQ", "(BX)(Z4*8)", "K1", "Z1")))
        self.assertIsNone(scatter_address(ins("VPSCATTERQQ", "Z1", "K1", "(SP)(Z4*8)")))
        self.assertEqual(indexed_read_regions({**self.scope, "goarch":"arm64"}, []), [])

    def test_old_bound_plan_is_readable_and_must_refresh_before_new_activation(self):
        original = self.work.parent / "original"
        repo = self.work / "project"
        shutil.copytree(original, repo)
        subprocess.run(["git", "init", "-q", repo], check=True)
        ws = Workspace(self.work, repo)
        ws.git("add", ".")
        ws.git("-c", "user.name=Source", "-c", "user.email=source@example.invalid", "commit", "-qm", "Source")
        base = ws.git("rev-parse", "HEAD")
        file = "transform_amd64.s"
        cfg = self.cfg
        # The fixture generator conventionally omits the symbol prefix. Mirror the native extractor here.
        cfg["functions"][0]["name"] = "·transform(SB)"
        write_json(self.work / "current-cfg.json", cfg)
        (self.work / "reports").mkdir()
        hardware = [(1 << 22) | (1 << 1), 0]
        write_json(self.work / "reports/plan9-runtime.json", {"schema_version": 1, "target": {
            "hwcap":hardware, "sve_vl_bytes":32, **capabilities(hardware, 32)},
            "parent":{"model":{"providerID":"offline","id":"test"}}})
        create_handoff(self.work, original, "current-cfg.json", "hints.json", "measured-handoff.json",
                       require_runtime=True)
        current = read_json(self.work / "measured-handoff.json")
        routes = {"path":"routes.json","sha256":"test"}
        current["source_routes"] = routes
        archived = {k:v for k,v in current.items() if k != "indexed_read_version"}
        archived["functions"] = [{k:v for k,v in source.items() if k not in ("sve_regions","loop_candidates")}
                                 for source in current["functions"]]
        write_json(self.work / "old-handoff.json", archived)
        write_json(self.work / "new-handoff.json", current)
        scanned = {"source_routes":routes,"files":{file:{"route":"plan9","oid":ws.git("rev-parse", f"{base}:{file}")}}}
        spec = {"schema_version":2,"base_commit":base,"scan":{},"handoff":ref(ws, "old-handoff.json"),
                "build_context":{**current["build_context"], "go":shutil.which("go")},
                "text_scope_policy":"all_reachable","loop_candidate_version":1,"revision":1,
                "tasks":[{"id":"batch","functions":[self.fun["id"]],"write_paths":["transform_arm64.s"]}]}
        with patch("plan9_tasks.validate_routed_scan",return_value=scanned), patch("plan9_tasks.load_routes",return_value=({},[routes])):
            historical = build_plan(ws,spec)
            ws.path(PLAN_PATH).parent.mkdir(exist_ok=True)
            write_json(ws.path(PLAN_PATH),historical)
            old, _ = active_plan(ws,required=True)
            with self.assertRaisesRegex(WorkspaceError,"missing reachable vector-indexed read"):
                _seal_active_plan(ws,{**spec,"parent_plan":old})
            reference, upgraded = _seal_active_plan(ws,{**spec,"parent_plan":old,"handoff":ref(ws,"new-handoff.json")})
            self.assertEqual((upgraded["revision"],upgraded["parent_plan"]),(2,old))
            self.assertEqual(active_plan(ws,required=True)[0],reference)

    def test_narrow_new_evidence_keeps_the_prior_compound_source_lines(self):
        prior = local_regions(self.cfg,self.scope,[])
        compound = next(row for row in prior if row["region_id"].startswith("indexed-lookup"))
        subset = [{**compound,"source_lines":[compound["source_lines"][0]]}]
        amended = local_regions(self.cfg,self.scope,subset)
        preserved = next(row for row in amended if row["region_id"]==compound["region_id"])
        self.assertEqual(preserved,compound)


if __name__ == "__main__":
    unittest.main()
