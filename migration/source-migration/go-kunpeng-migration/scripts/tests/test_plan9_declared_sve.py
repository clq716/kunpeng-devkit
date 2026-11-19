"""SVE discoveries survive inspection changes even without a CFG or catalog match."""

import hashlib
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from plan9_resources import declared_sve_regions, inspect, semantic_sve_regions
from plan9_regional import delivery_review, worklist
from plan9_tasks import PLAN_PATH, build_plan, check_sve_revision, create_handoff
from plan9_workspace import Workspace, WorkspaceError, read_json, ref, verify_ref, write_json
from test_plan9_regions import AssemblyFixture
from test_plan9_region_discovery import indexed_writer_body


class DeclaredSVE(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.original = Path(tmp.name) / "original"
        self.original.mkdir()
        self.root = Path(tmp.name) / "work"
        self.repo = self.root / "project"
        self.repo.mkdir(parents=True)
        self.filename = "copy_amd64.s"
        self.text = "TEXT ·copy(SB), 0, $0\n\tMOVOU (SI), X0\n\tMOVOU X0, (DI)\n\tRET\nTEXT ·other(SB), 0, $0\n\tRET\n"
        (self.original / self.filename).write_text(self.text)
        (self.repo / self.filename).write_text(self.text)
        subprocess.run(["git", "init", "-q", self.repo], check=True)
        self.ws = Workspace(self.root, self.repo)
        self.ws.git("add", self.filename)
        self.ws.git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "base")
        self.base = self.ws.git("rev-parse", "HEAD")
        self.name = "amd64:copy_amd64.s:·copy(SB)"
        self.source = {"id": self.name, "file": self.filename, "symbol": "·copy(SB)", "goarch": "amd64",
                       "evidence": "copy entry line 1"}
        self.context = {"goos": "linux", "goarches": ["amd64", "arm64"], "tags": [],
                        "features": ["sve"], "evidence": "Fixture target"}
        self.declaration = {"function_id": self.name, "region_id": "copy-out", "source_lines": [3],
                            "evidence": "Contiguous stores of bounded output"}

    def handoff(self, item):
        write_json(self.root / "hints.json", {"build_context": self.context, "cfg_gap": "Source review fixture",
                   "manual_functions": [self.source], "sve_regions": [item]})
        return create_handoff(self.root, self.original, None, "hints.json", "handoff.json")["handoff"]

    def test_handoff_checks_instruction_belongs_to_the_same_function(self):
        with self.assertRaisesRegex(WorkspaceError, "instruction lines"):
            self.handoff({**self.declaration, "source_lines": [6]})

    def test_semantic_sve_match_is_detected_without_an_explicit_direction(self):
        current = {"regions": [{"id": "scan", "source_lines": [2], "semantic_facts": {
            "operation": {"value": "compare", "evidence": "Source dataflow in line 2"}}}]}
        match = {"regions": [{"region_id": "scan", "families": [{"family": "compare", "variants": [
            {"isa": "sve", "template_id": "compare-sve", "prerequisites": ["region_contract_unverified"]}]}]}]}
        rows = semantic_sve_regions(current, match, {"id": self.name, "instructions": {"2": "MOVOU (SI), X0"}})
        self.assertEqual([(r["region_id"], r["template_id"], r["source_lines"]) for r in rows],
                         [("scan", "compare-sve", [2])])

    def activate(self, handoff):
        go = str(Path(shutil.which("go")).resolve())
        self.go_version = subprocess.check_output([go, "version"], text=True).split()[2]
        scan = {"base_commit": self.base, "exit_code": 0}
        for field in ("log", "report"):
            path = self.root / field
            path.write_text("Fixture scan result")
            scan[field] = ref(self.ws, path)
        plan = build_plan(self.ws, {"schema_version": 1, "base_commit": self.base, "build_context": {
            **self.context, "go": go}, "scope_review": "Source based", "handoff": handoff,
            "scan": scan, "tasks": [
                {"id": "copy", "functions": [self.name], "write_paths": ["copy_arm64.s"]}]})
        (self.root / PLAN_PATH).parent.mkdir()
        write_json(self.root / PLAN_PATH, plan)
        return plan

    def inspect(self, name, **fields):
        function = {"id": self.name, "query": "copy", "region_queries": ["copy"], "cfg_gap": "No CFG", **fields}
        request = self.root / f"request-{name}.json"
        write_json(request, {"schema_version": 1, "task_id": "copy", "task_plan": ref(self.ws, PLAN_PATH),
                   "functions": [function], "go_version": self.go_version, "parent_tree": self.ws.commit_tree(self.base)})
        return inspect(self.ws, request, self.root / f"inspection-{name}.json")["inspection"]

    @unittest.skipUnless(shutil.which("go"), "Go required for real resource inspection")
    def test_stage_two_and_later_semantic_regions_survive_fresh_inspection(self):
        plan = self.activate(self.handoff(self.declaration))
        semantic = {"schema_version": 1, "function_id": self.name, "source": {
            "file": self.filename, "goarch": "amd64", "sha256": hashlib.sha256(self.text.encode()).hexdigest()},
            "regions": [{"id": "bounded-load", "source_lines": [2], "sve": "Predicate the final bounded load"}]}
        write_json(self.root / "semantics.json", semantic)
        for i in range(3):
            snapshot = self.inspect(i, **({"semantics": ref(self.ws, "semantics.json")} if i == 1 else {}))
            rows = read_json(verify_ref(self.ws, snapshot))["functions"][0]["sve_regions"]
            expected = {"copy-out"} if i == 0 else {"copy-out", "bounded-load"}
            self.assertEqual({row["region_id"] for row in rows}, expected)
        source, = plan["functions"]
        with self.assertRaisesRegex(WorkspaceError, "active task plan"):
            declared_sve_regions(self.ws, self.base, source, discoveries=[{**self.declaration, "region_id": "stale"}],
                                 references=[ref(self.ws, "semantics.json")], task_plan=ref(self.ws, "hints.json"))
        self.assertEqual(len(declared_sve_regions(self.ws, self.base, source)), 2)
        original, = worklist(self.ws, "inspection-0.json")["functions"]
        self.assertEqual({(r["region_id"], r["next_action"]) for r in original["candidates"]},
                         {("copy-out", "model_generate"), ("bounded-load", "model_generate")})
        with self.assertRaisesRegex(WorkspaceError, "Retain detected SVE"):
            check_sve_revision(plan, {**plan, "functions": [{**source, "sve_regions": []}]})
        with self.assertRaisesRegex(WorkspaceError, "Retain detected SVE"):
            check_sve_revision(plan, {**plan, "tasks": []})

    @unittest.skipUnless(shutil.which("go"), "Go required for real resource inspection")
    def test_cfg_discovery_survives_source_line_endings_and_scalar_only_review(self):
        fixture = AssemblyFixture(self.repo, self.filename)
        body = [(label, insns.replace("VPGATHERDD (AX)(Z2*4), K0, Z3", "VPGATHERQQ (AX)(Z2*8), K1, Z3"))
                for label, insns in indexed_writer_body()]
        function = fixture.add_function("·copy(SB)", 0, body)
        function["name"] = self.source["symbol"]
        write_json(self.root / "cfg.json", fixture.write())
        src = self.repo / self.filename
        shutil.copyfile(src, self.original / self.filename)
        self.ws.git("add", self.filename)
        self.ws.git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "gather")
        self.base = self.ws.git("rev-parse", "HEAD")
        write_json(self.root / "hints.json", {"build_context": self.context})
        handoff = create_handoff(self.root, self.original, "cfg.json", "hints.json", "handoff.json")["handoff"]
        plan = self.activate(handoff)
        first = self.inspect(0)
        first_row, = worklist(self.ws, first["path"])["functions"][0]["candidates"]
        self.assertEqual(first_row["next_action"], "model_generate")
        src.write_bytes(src.read_bytes().replace(b"\n", b"\r\n"))
        later = self.inspect(1)
        observed, = read_json(verify_ref(self.ws, later))["functions"]
        self.assertIsNone(observed["automatic_regions"])
        saved, = worklist(self.ws, later["path"])["functions"][0]["candidates"]
        self.assertEqual((saved["region_id"], saved["next_action"]), (first_row["region_id"], "model_generate"))
        self.assertTrue(saved["source_lines"])
        self.assertEqual(saved["cfg"], ref(self.ws, "cfg.json"))
        planned = ref(self.ws, PLAN_PATH)
        reviews = [{"function_id": self.name, "inspection": later, "regions": [], "reason": "Scalar build passed"}]
        pending, = delivery_review(self.ws, {"vector_reviews": reviews}, planned, plan, [planned], {self.name}, {}, [])
        self.assertEqual((pending["status"], pending["next_stage"]), ("not_generated", 4))
        with self.assertRaisesRegex(WorkspaceError, "Keep the function"):
            check_sve_revision(plan, {**plan, "tasks": []}, self.ws)
