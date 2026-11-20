"""Exercise the real plan, inspection and assembler with an offline OpenCode protocol fixture."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from test_complete_loop import HERE
from generation_trials import trial
from plan9_runtime import capabilities
from plan9_generation_queue import background, incomplete_queue
from plan9_regional import stage4_integration
from plan9_resources import verify_loop_generation
from plan9_scan import run_scan
from plan9_stage41 import specialist_contract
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
            hwcap = [(1 << 22) | (1 << 1) | (1 << 7), 0]
            runtime = root / "reports/plan9-runtime.json"
            runtime.parent.mkdir()
            write_json(runtime, {"schema_version": 1, "target": {"machine": "aarch64", "system": "Linux",
                "hwcap": hwcap, "sve_vl_bytes": 32,
                **capabilities(hwcap, 32)}, "parent": {"session": "ses_parent",
                "model": {"providerID": "example", "id": "code"}, "messages": ["msg_parent"]}})
            context = {"goos": "linux", "goarches": ["amd64", "arm64"], "tags": [],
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
            recorded = read_json(verify_ref(ws, handoff))
            source, = recorded["functions"]
            self.assertEqual(recorded["runtime_context"], ref(ws, runtime))
            self.assertIn("sve", recorded["build_context"]["features"])
            pilot = trial(ws, source["id"], package="recordscan", entry_file="records.go",
                          entry="Scan", target="scan_arm64.s")
            scanner = root / "scanner"
            scanner.write_text("#!/usr/bin/env python3\nimport sys\nfrom pathlib import Path\n"
                               "if sys.argv[1:] == ['--version']: print('test scanner')\n"
                               "else: (Path(sys.argv[-1])/'report.html').write_text('test report')\n")
            scanner.chmod(0o755)
            scan, _ = run_scan(ws, SimpleNamespace(base_commit=base, tree=tree, routes=routes, source_types="go",
                                                    build_system="other", output="scanned", devkit=str(scanner), reuse=None))
            spec = {"schema_version": 2, "base_commit": base, "scan": scan, "handoff": handoff,
                    "build_context": {**context, "go": go}, "tasks": [
                        {"id": "records", "functions": [source["id"]], "write_paths": ["scan_arm64.s", "scan_arm64.go"],
                         "business_entries": [{"file":"records.go","symbol":"Scan","entry":"Scan","functions":[source["id"]]}],
                         "entry_trials": [pilot]}]}
            model = root / "opencode"
            model.write_text("#!/usr/bin/env python3\nimport json,sys\n"
                             "if sys.argv[1:] == ['--help']: print('  --standalone    Run locally')\n"
                             "else: print('No candidate sources'); sys.exit(1)\n")
            model.chmod(0o755)
            with patch.dict(os.environ, {"PLAN9_SVE_OPENCODE": str(model)}):
                first = {}
                active, plan = activate_plan(ws, spec, execution=first, background=True)
                self.assertEqual(first["status"], "generation_pending")
                same = background(ws, active, plan)
                self.assertEqual(first["queue"]["log"], same["queue"]["log"])
                deadline = time.monotonic() + 60
                while (running := incomplete_queue(ws, active)) and time.monotonic() < deadline:
                    self.assertNotEqual(running["queue"]["state"], "interrupted", running)
                    time.sleep(0.05)
                self.assertIsNone(incomplete_queue(ws, active))
                first = background(ws, active, plan)
                self.assertNotIn("queue", first)
                self.assertEqual(first["errors"], [])
                self.assertTrue(first["jobs"], first["reviews"])
                parent, = [j for j in first["jobs"] if j["scope"] == "complete_loop"]
                child, = [j for j in first["jobs"] if j["template_id"] == "prefix-sve"]
                self.assertEqual((parent["status"], child["status"]), ("generation_failed", "generated"))
                # A deterministic child and a model-generated parent both belong to Stage 4.1.
                specialist = plan["sve_specialist"]
                contract = specialist_contract(ws, specialist)
                self.assertEqual(contract["phase"], "4.1")
                self.assertEqual(contract["path"], "simd-sve-migration/SKILL.md")
                child_record = read_attempt(ws, child["receipt"])
                self.assertEqual([step["name"] for step in child_record["commands"]], ["generate"])
                for job in first["jobs"]:
                    if job["isa"] == "sve":
                        self.assertEqual(job["sve_specialist"], specialist)
                        self.assertEqual(read_attempt(ws, job["receipt"])["sve_specialist"], specialist)
                    else:
                        self.assertNotIn("sve_specialist", job)
                import plan9_sve_execution as runner
                # The scheduler corrects an attested source failure once and retains the failed receipt.
                first_bad = {**parent, "model_execution":{"session":"actual-child"}}
                with (patch.object(runner, "job", side_effect=[first_bad, {"status":"generated"}]) as submit,
                      patch.object(runner, "read_attempt", return_value={"commands":[{"name":"generate"}]})):
                    self.assertEqual(runner.execute_plan(ws, parent["resource_plan"])["status"], "generated")
                    self.assertEqual(submit.call_args.kwargs["retry_after"], parent["receipt"])
                with (patch.object(runner, "job", return_value=first_bad) as submit,
                      patch.object(runner, "read_attempt", return_value={"previous_attempt":parent["receipt"]})):
                    self.assertEqual(runner.execute_plan(ws, parent["resource_plan"]), first_bad)
                    submit.assert_called_once()
                history = (ws.root / "reports/source_changes.txt").read_text()
                for task in (parent, child):
                    self.assertEqual(history.count("resource-plan " + task["resource_plan"]["sha256"]), 1)
                attempt = read_attempt(ws, parent["receipt"])
                self.assertNotEqual(attempt["commands"][0]["exit_code"], 0)
                prompt = verify_ref(ws, attempt["job"]).with_name("request.txt").read_text()
                measured = json.loads(prompt.rsplit("\n", 1)[1])["measured_runtime"]
                self.assertEqual(attempt["model_request_schema"], 3)
                self.assertEqual(measured["model"], "example/code")
                self.assertEqual(measured["sve_vl_bytes"], 32)
                self.assertEqual(measured["hwcap"], hwcap)
                self.assertEqual(measured["probe"], ref(ws, runtime))
                self.assertIn("crc32", measured["features"])
                self.assertIn("sve2", measured["unsupported_features"])
                for field in ("complete hot loop", "caller_sources", "reusable_blocks", "executable_mappings",
                              source["symbol"], child["region_id"]):
                    self.assertIn(field, prompt)
                # Deliberately provide only the protocol response. Assembly and receipt verification are real.
                reply = {"asm": '#include "textflag.h"\nTEXT ·{{FUNCTION}}(SB), NOSPLIT, $0-0\n'
                                '    // SVE: ptrue p0.b\n    RET\n',
                         "go": "package {{PACKAGE}}\nfunc {{FUNCTION}}()\n"}
                def install(response):
                    event = json.dumps({"type": "text", "sessionID": "ses_child",
                                        "part": {"messageID":"msg_child", "text": json.dumps(response)}})
                    identity = {"providerID":"example", "id":"code"}
                    export = json.dumps({"info":{"id":"ses_child","model":identity},
                                         "messages":[{"id":"msg_child","type":"assistant","model":identity}]})
                    model.write_text("#!/usr/bin/env python3\nimport sys\n"
                                     "if sys.argv[1:] == ['--help']:\n"
                                     "    print('  --standalone    Use a private server')\n"
                                     "elif 'export' in sys.argv: print(" + repr(export) + ")\n"
                                     "else:\n    assert sys.argv[1:7] == ['--standalone','run','--format','json','--model','example/code']\n"
                                     "    print(" + repr(event) + ")\n")
                    model.chmod(0o755)

                context = json.loads(prompt.rsplit("\n", 1)[1])
                self.assertEqual(context["region"]["isa"], "sve")
                self.assertEqual(context["sve_specialist"], contract)
                self.assertEqual(ref(ws, runtime), plan["runtime_context"])
                request_plan = read_json(verify_ref(ws, context["resource_plan"]))
                self.assertEqual(request_plan["runtime_context"], ref(ws, runtime))
                self.assertEqual(request_plan["regional_sve"]["scope"], "complete_loop")
                self.assertTrue(request_plan["functions"][0]["model_gaps"])
                # A syntactically valid scalar reply cannot implement the sealed SVE direction.
                scalar = {**reply, "asm": reply["asm"].replace("// SVE: ptrue p0.b", "// " + "scalar " * 4096)}
                install(scalar)
                second = start(ws, active, plan, retry=True)
                retried, = [j for j in second["jobs"] if j["scope"] == "complete_loop"]
                self.assertEqual(retried["status"], "generation_failed")
                self.assertNotEqual(parent["receipt"], retried["receipt"])
                unchanged, = [j for j in second["jobs"] if j["template_id"] == "prefix-sve"]
                self.assertEqual(child["receipt"], unchanged["receipt"])
                run = read_attempt(ws, retried["receipt"])
                repair = verify_ref(ws, run["job"]).with_name("request.txt").read_text()
                self.assertEqual(json.loads(repair.rsplit("\n",1)[1])["previous_attempt"]["receipt"], parent["receipt"])
                self.assertEqual(run["commands"][0]["argv"][1:7], ["--standalone","run","--format","json","--model","example/code"])
                self.assertEqual(run["scope"], "complete_loop")
                self.assertEqual(stage4_integration(ws, active, plan, second)["status"], "pending")
                # A correctly assembled object is still not an integrated result.
                source_name = source["symbol"].removeprefix("·").removesuffix("(SB)")
                returned = {key: text.replace("{{FUNCTION}}", source_name) for key, text in reply.items()}
                install(returned)
                third = start(ws, active, plan, retry=True)
                success, = [j for j in third["jobs"] if j["scope"] == "complete_loop"]
                generated = read_attempt(ws, success["receipt"])
                request = verify_ref(ws, generated["model_request"]).read_text()
                previous = json.loads(request.rsplit("\n", 1)[1])["previous_attempt"]
                self.assertEqual(json.loads(previous["previous_model_output"]), scalar)
                self.assertEqual(previous["model_stdout"], run["commands"][0]["stdout"])
                self.assertEqual(success["status"], "generated", generated.get("error"))
                self.assertEqual([c["name"] for c in generated["commands"]], ["model", "generate"])
                self.assertEqual(stage4_integration(ws, active, plan, third)["status"], "pending")
                self.assertEqual(generated["runtime_context"], ref(ws, runtime))
                self.assertEqual(json.loads(request.rsplit("\n", 1)[1])["sve_specialist"], contract)
                self.assertEqual(generated["model_execution"]["model"], {"providerID":"example", "id":"code"})
                from plan9_sve_execution import require_measured_model_request
                require_measured_model_request(ws, success["receipt"], ref(ws, runtime))
                require_measured_model_request(ws, child["receipt"], ref(ws, runtime))
                with self.assertRaisesRegex(WorkspaceError, "required measured runtime"):
                    require_measured_model_request(ws, success["receipt"], {})
                frozen = read_json(verify_ref(ws, generated["resource_plan"]))
                proof = read_json(verify_ref(ws, generated["manifest"]))["callable"]
                self.assertEqual(proof["returned_symbol"], source_name)
                self.assertEqual(proof["function"], frozen["generation"]["function"])
                self.assertTrue(proof["object_text"].endswith("." + proof["function"]))
                outputs = {Path(item["path"]).name: item for item in generated["outputs"]}
                assembly = next(verify_ref(ws, item).read_text() for path,item in outputs.items() if path.endswith(".s"))
                target = repo / frozen["first_entry"]["implementation"]["file"]
                target.write_text(assembly)
                ws.git("add", target.name)
                archive = {"candidate_id": frozen["candidate_id"], "revision":frozen["revision"],
                           "resources":{"plan":generated["resource_plan"]}, "mode":"compose", "result_tree":ws.index_tree(repo),
                           "generator":{"manifest":generated["manifest"], "outputs":outputs}}
                verify_loop_generation(ws, generated, archive, frozen)
                target.write_text(assembly.replace("    RET","    MOVD $1, R1\n    RET"))
                ws.git("add", target.name)
                with self.assertRaisesRegex(WorkspaceError, "differs from the generated assembly"):
                    verify_loop_generation(ws, generated, {**archive, "result_tree":ws.index_tree(repo)}, frozen)

                # Rehashing an edited request cannot turn a generic model response into a
                # specialist result. Exercise the production receipt reader on those bytes.
                request_path = verify_ref(ws, generated["model_request"])
                header, body = request.rsplit("\n", 1)
                delegated = json.loads(body)
                del delegated["sve_specialist"]
                request_path.write_text(header + "\n" + json.dumps(delegated, ensure_ascii=False))
                receipt_path = ws.path(success["receipt"]["path"])
                receipt_path.write_text(json.dumps({**generated, "model_request": ref(ws, request_path)}))
                with self.assertRaises(WorkspaceError):
                    read_attempt(ws, ref(ws, receipt_path))



if __name__ == "__main__":
    unittest.main()
