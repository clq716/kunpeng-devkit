"""Exercise the real plan, inspection and assembler with an offline OpenCode protocol fixture."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from test_complete_loop import HERE
from plan9_regional import stage4_integration
from plan9_resources import verify_loop_generation
from plan9_scan import run_scan
from plan9_sve_execution import read_attempt, start
from plan9_tasks import activate_plan, create_handoff
from plan9_workspace import Workspace, WorkspaceError, read_json, ref, verify_ref, write_json


class LoopGeneration(unittest.TestCase):
    def test_missing_parent_model_and_resume_keep_child(self):
        fixture = HERE / "loop-comparison"
        with tempfile.TemporaryDirectory(prefix="plan9-parent-generation-") as temp:
            root = Path(temp)
            repo = root / "repo"
            shutil.copytree(fixture, repo)
            subprocess.run(["git", "init", "-q", repo], check=True)
            ws = Workspace(root, repo)
            ws.git("add", ".")
            ws.git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "base")
            base, tree = ws.git("rev-parse", "HEAD"), ws.git("rev-parse", "HEAD^{tree}")
            go = str(Path(shutil.which("go")).resolve())
            context = {"goos": "linux", "goarches": ["amd64", "arm64"], "features": ["sve"], "tags": [],
                       "evidence": "Cross-assemble on the local host."}
            routes = root / "routes.json"
            write_json(routes, {"schema_version": 1, "files": [{"path": "scan_amd64.s", "route": "plan9",
                                                               "evidence": "Go TEXT source"}]})
            write_json(root / "hints.json", {"build_context": context, "source_routes": ref(ws, routes)})
            extractor = os.environ.get("PLAN9_CFG_EXTRACTOR") or shutil.which("plan9-cfg")
            self.assertTrue(extractor, "Set PLAN9_CFG_EXTRACTOR to the built skill extractor")
            with (root / "cfg.json").open("wb") as output:
                subprocess.run([extractor, "--root", fixture, "--amd64", "scan_amd64.s"], check=True, stdout=output)
            handoff = create_handoff(root, fixture, "cfg.json", "hints.json", "handoff.json")["handoff"]
            source, = read_json(verify_ref(ws, handoff))["functions"]
            scanner = root / "scanner"
            scanner.write_text("#!/usr/bin/env python3\nimport sys\nfrom pathlib import Path\n"
                               "if sys.argv[1:] == ['--version']: print('test scanner')\n"
                               "else: (Path(sys.argv[-1])/'report.html').write_text('test report')\n")
            scanner.chmod(0o755)
            scan, _ = run_scan(ws, SimpleNamespace(base_commit=base, tree=tree, routes=routes, source_types="go",
                                                    build_system="other", output="scanned", devkit=str(scanner), reuse=None))
            spec = {"schema_version": 2, "base_commit": base, "scan": scan, "handoff": handoff,
                    "build_context": {**context, "go": go}, "tasks": [
                        {"id": "records", "functions": [source["id"]], "write_paths": ["scan_arm64.s", "scan_arm64.go"]}]}
            model = root / "opencode"
            with patch.dict(os.environ, {"PLAN9_SVE_OPENCODE": str(model)}):
                first = {}
                active, plan = activate_plan(ws, spec, execution=first)
                self.assertEqual(first["errors"], [])
                parent, = [j for j in first["jobs"] if j["scope"] == "complete_loop"]
                child, = [j for j in first["jobs"] if j["template_id"] == "prefix-sve"]
                self.assertEqual((parent["status"], child["status"]), ("generation_failed", "generated"))
                attempt = read_attempt(ws, parent["receipt"])
                self.assertNotEqual(attempt["commands"][0]["exit_code"], 0)
                prompt = verify_ref(ws, attempt["job"]).with_name("request.txt").read_text()
                for field in ("complete hot loop", "caller_sources", "reusable_blocks", "executable_mappings",
                              source["symbol"], child["region_id"]):
                    self.assertIn(field, prompt)
                # Deliberately provide only the protocol response. Assembly and receipt verification are real.
                reply = {"asm": '#include "textflag.h"\nTEXT ·{{FUNCTION}}(SB), NOSPLIT, $0-0\n'
                                '    // SVE: ptrue p0.b\n    RET\n',
                         "go": "package {{PACKAGE}}\nfunc {{FUNCTION}}()\n"}
                def install(response):
                    event = json.dumps({"type": "text", "part": {"text": json.dumps(response)}})
                    model.write_text("#!/usr/bin/env python3\nimport sys\n"
                                     "if sys.argv[1:] == ['--help']:\n"
                                     "    print('  --standalone    Use a private server')\n"
                                     "else:\n    assert sys.argv[1:5] == ['--standalone','run','--format','json']\n"
                                     "    print(" + repr(event) + ")\n")
                    model.chmod(0o755)

                context = json.loads(prompt[prompt.index('{"function_id":'):])
                allowed = context["block_binding_contract"]["register_bindings"]
                self.assertIn("V0", allowed["vector"])
                self.assertNotIn("Z0", allowed["vector"])
                block = next(row for row in context["reusable_blocks"] if row["id"] == "prefix-sve")
                values = {"gpr": "R0", "label": "next", "vector": "Z0", "predicate": "P0", "uint": 1, "offset": 0}
                bindings = {k: values[v["type"]] for k, v in block["parameters"].items()}
                install({**reply, "blocks": [{"id": "scan", "template_id": block["id"], "bindings": bindings}]})
                rejected = start(ws, active, plan, retry=True)
                invalid, = [j for j in rejected["jobs"] if j["scope"] == "complete_loop"]
                self.assertEqual(invalid["status"], "generation_failed")
                install(reply)
                second = start(ws, active, plan, retry=True)
                self.assertEqual(second["status"], "generated", second["errors"])
                retried, = [j for j in second["jobs"] if j["scope"] == "complete_loop"]
                unchanged, = [j for j in second["jobs"] if j["template_id"] == "prefix-sve"]
                self.assertEqual(child["receipt"], unchanged["receipt"])
                run = read_attempt(ws, retried["receipt"])
                repair = verify_ref(ws, run["job"]).with_name("request.txt").read_text()
                correction = json.loads(repair[repair.index('{"function_id":'):])["previous_attempt"]
                self.assertEqual(correction["receipt"], invalid["receipt"])
                self.assertIn("Invalid or reserved register", correction["stderr"] + correction["stdout"])
                self.assertIn("Z0", correction["previous_model_output"])
                self.assertEqual([c["name"] for c in run["commands"]], ["model", "generate"])
                self.assertEqual(run["commands"][0]["argv"][1], "--standalone")
                self.assertEqual(run["scope"], "complete_loop")
                self.assertEqual(read_json(verify_ref(ws, run["manifest"]))["validation"]["assembly"], "passed")
                integration = stage4_integration(ws, active, plan, second)
                self.assertEqual(integration["status"], "pending")
                self.assertTrue(all(row["status"] == "pending" for row in integration["jobs"]))
                outputs = {Path(item["path"]).name: item for item in run["outputs"]}
                generated = next(verify_ref(ws, item) for name, item in outputs.items() if name.endswith(".s"))
                args = run["commands"][-1]["argv"]
                name = args[args.index("--function") + 1]
                target = "scan_arm64.s"
                (repo / target).write_text(generated.read_text().replace("·" + name + "(SB)", "·wholeKernel(SB)"))
                ws.git("add", target)
                archive = {"mode": "compose", "result_tree": ws.index_tree(repo),
                           "generator": {"manifest": run["manifest"], "outputs": outputs}}
                plan = {"generation": {"function": name}, "first_entry": {
                    "implementation": {"file": target, "symbol": "·wholeKernel"}}}
                verify_loop_generation(ws, run, archive, plan)
                (repo / target).write_text((repo / target).read_text().replace("    RET", "    MOVD $1, R1\n    RET"))
                ws.git("add", target)
                with self.assertRaisesRegex(WorkspaceError, "differs from the generated assembly"):
                    verify_loop_generation(ws, run, {**archive, "result_tree": ws.index_tree(repo)}, plan)


if __name__ == "__main__":
    unittest.main()
