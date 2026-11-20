"""The original source declarations survive both sides of the Stage 2/4 handoff."""
import copy
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from test_complete_loop import SCRIPTS
from plan9_tasks import build_plan, check_cfg_coverage, create_handoff
from plan9_runtime import capabilities
from plan9_workspace import Workspace, WorkspaceError, read_json, ref, write_json


class HandoffCFGCoverage(unittest.TestCase):
    def setUp(self):
        context = tempfile.TemporaryDirectory()
        self.addCleanup(context.cleanup)
        self.root = Path(context.name) / "work"
        self.source = self.root.parent / "source"
        self.source.mkdir()
        (self.root / "asm_graph").mkdir(parents=True)
        (self.root / "reports").mkdir()
        self.file = "stream_amd64.s"
        self.source.joinpath(self.file).write_text(
            "/*\nTEXT ·commentOnly(SB), 0, $0\n*/\n"
            "TEXT ·match(SB), 0, $0\n RET\nTEXT ·emit(SB), 0, $0\n RET\n"
            "TEXT ·drain(SB), 0, $0\n RET\n"
            "#define NEVER_USED(name) \\\n TEXT name(SB), 0, $0\n")
        self.source.joinpath("codec_amd64.s").write_text("TEXT ·pack(SB), 0, $0\n RET\n")
        self.source.joinpath("foreign.s").write_text("TEXT ·nativeOnly(SB), 0, $0\n RET\n")
        self.ctx = {"goos": "linux", "goarches": ["amd64","arm64"], "tags": [], "evidence": "module build"}
        files = [self.file, "codec_amd64.s"]
        self.rows = [
            {"id": f"amd64:{file}:·{name}(SB)", "file": file, "goarch": "amd64", "name": name,
             "line": line, "entry": "b000", "blocks": [{"id": "b000", "start_line": line+1, "end_line": line+1,
             "instructions": [{"line": line+1, "op": "RET", "operands": []}]}],
             "edges": [], "gaps": []}
            for file, name, line in [(self.file,"match",4),(self.file,"emit",6),(self.file,"drain",8),
                                     ("codec_amd64.s","pack",1)]]
        self.graph = {"status":"complete", "functions":self.rows, "files":files, "diagnostics":[],
                      "source_sha256":{name:hashlib.sha256((self.source/name).read_bytes()).hexdigest() for name in files}}
        self.routes = self.save("routes.json", {"schema_version":1,"files":[
            {"path":n,"route":"plan9","evidence":"ordinary Plan 9"} for n in files] +
            [{"path":"foreign.s","route":"cgo-gas","evidence":"external assembler"}]})
        words = [1 << 22, 0]
        self.save("reports/plan9-runtime.json", {"schema_version":1, "target":{
            "hwcap":words,"sve_vl_bytes":32,**capabilities(words,32)}, "parent":{"model":{"providerID":"example","id":"code"}}})
        self.source_rows = {r["id"]:{**r,"symbol":r["name"]} for r in self.rows}

    def save(self, name, value):
        path = self.root / name
        write_json(path,value)
        return {"path":name,"sha256":hashlib.sha256(path.read_bytes()).hexdigest()}

    def check(self, graph, rows, excluded=()):
        check_cfg_coverage(self.root,graph,rows,excluded,self.ctx,self.routes,
                           lambda name:(self.source/name).read_bytes())

    def test_source_inventory_catches_whole_files_and_sibling_symbols_even_without_original_graph(self):
        filtered = {**self.graph,"functions":self.rows[:1],"files":[self.file],
                    "source_sha256":{self.file:self.graph["source_sha256"][self.file]}}
        only_match = {self.rows[0]["id"]:self.source_rows[self.rows[0]["id"]]}
        with self.assertRaises(WorkspaceError) as caught:
            self.check(filtered,only_match)
        for name in ("emit","drain","pack"):
            self.assertIn("·"+name+"(SB)",str(caught.exception))
        self.assertNotIn("nativeOnly",str(caught.exception))
        self.assertNotIn("commentOnly",str(caught.exception))
        self.assertNotIn("name(SB)",str(caught.exception))
        self.check(self.graph,self.source_rows)

    def test_a_filtered_graph_and_manual_names_cannot_produce_complete_handoff(self):
        self.save("asm_graph/cfg.json",self.graph)
        self.save("filtered.json",{**self.graph,"functions":self.rows[:1]})
        self.save("hints.json",{"build_context":self.ctx,"source_routes":self.routes,"manual_functions":[
            {"id":self.rows[1]["id"],"symbol":"emit","file":self.file,"goarch":"amd64","evidence":"literal TEXT"}]})
        with self.assertRaisesRegex(WorkspaceError,"Restore the extracted CFG"):
            create_handoff(self.root,self.source,"filtered.json","hints.json","handoff.json",require_runtime=True)
        self.assertFalse((self.root/"handoff.json").exists())

    def test_unchanged_proved_exclusions_and_linked_external_graphs_have_their_own_routes(self):
        routed = [{**self.rows[0],"id":"amd64:"+n+":·elsewhere(SB)","file":n}
                  for n in ("foreign.s", "/sdk/asm_amd64.s")]
        self.save("asm_graph/cfg.json",{**self.graph,"functions":self.rows+routed})
        self.check({**self.graph,"functions":self.rows[:2]},self.source_rows,[r["id"] for r in self.rows[2:]])
        changed=copy.deepcopy(self.graph)
        changed["functions"][0]["blocks"][0]["instructions"][0]["op"]="NOP"
        with self.assertRaisesRegex(WorkspaceError,"match"):
            self.check(changed,self.source_rows)
        empty=copy.deepcopy(self.graph)
        empty["functions"][0]["blocks"][0]["instructions"]=[]
        with self.assertRaisesRegex(WorkspaceError,"match"):
            self.check(empty,self.source_rows)

    def test_current_activation_replays_coverage_while_an_old_filtered_plan_remains_readable(self):
        repo = self.root / "project"
        shutil.copytree(self.source, repo)
        subprocess.run(["git","init","-q",repo],check=True)
        ws = Workspace(self.root, repo)
        ws.git("add",".")
        ws.git("-c","user.name=Source","-c","user.email=source@example.invalid","commit","-qm","Source")
        base = ws.git("rev-parse","HEAD")
        # Use the extractor's native spelling in this full integration fixture.
        rows = [{**r,"name":"·"+r["name"]+"(SB)"} for r in self.rows]
        complete = {**self.graph,"functions":rows}
        self.save("asm_graph/cfg.json",complete)
        self.save("current.json",{**complete,"note":"view of an immutable extraction"})
        self.save("hints.json",{"build_context":self.ctx,"source_routes":self.routes})
        create_handoff(self.root,self.source,"current.json","hints.json","new.json",require_runtime=True)
        handoff = read_json(self.root/"new.json")
        self.assertTrue(ws.path(handoff["cfg_extraction"]["path"]).is_file())
        spec = {"schema_version":2,"revision":1,"base_commit":base,"scan":{},"handoff":ref(ws,"new.json"),
                "build_context":{**handoff["build_context"],"go":shutil.which("go")},
                "text_scope_policy":"all_reachable","tasks":[{"id":"x","functions":[r["id"] for r in rows],
                                                            "write_paths":["stream_arm64.s"]}]}
        scan = {"source_routes":self.routes,"files":{r["file"]:{"route":"plan9","oid":ws.git("rev-parse",f"{base}:{r['file']}")} for r in rows}}
        with patch("plan9_tasks.validate_routed_scan",return_value=scan):
            build_plan(ws,spec,allow_legacy=False)
            archived = {k:v for k,v in handoff.items() if k not in ("cfg_coverage_version","cfg_extraction")}
            archived["cfg"] = self.save("filtered.json",{**complete,"functions":rows[:1]})
            archived["functions"] = handoff["functions"][:1]
            old = {**spec,"handoff":self.save("old.json",archived),"tasks":[{**spec["tasks"][0],"functions":[rows[0]["id"]]}]}
            build_plan(ws,old)
            with self.assertRaisesRegex(WorkspaceError,"Restore the extracted CFG"):
                build_plan(ws,old,allow_legacy=False)
            (self.root/"asm_graph/cfg.json").write_text(json.dumps({**complete,"functions":rows[:1]}))
            build_plan(ws,spec)


if __name__=="__main__":
    unittest.main()
