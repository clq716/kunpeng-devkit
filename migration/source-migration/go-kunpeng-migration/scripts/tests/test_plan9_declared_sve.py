"""SVE discoveries survive inspection changes even without a CFG or catalog match."""

import hashlib
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import plan9_replay as replay
from plan9_first_entry import run as run_first_entry
from plan9_scan import run_scan
from plan9_resources import declared_sve_regions, freeze_plan, inspect, semantic_sve_regions, symbol_text
from plan9_regional import delivery_review, worklist
from plan9_tasks import PLAN_PATH, activate_plan, build_plan, check_sve_revision, create_handoff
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

    def handoff(self, item, **fields):
        write_json(self.root / "hints.json", {"build_context": self.context, "cfg_gap": "Source review fixture",
                   "manual_functions": [self.source], "sve_regions": [item], **fields})
        return create_handoff(self.root, self.original, None, "hints.json", "handoff.json")["handoff"]

    @unittest.skipUnless(shutil.which("go"), "Go required for declaration and template inspection")
    def test_automatic_whole_templates_use_frozen_signature_and_semantics(self):
        from plan9_sve_execution import inspect_missing, root_directory
        from plan9_templates import DEFAULT_ASSETS, load_index, search

        symbol = "·transform(SB)"
        self.name = self.name.replace("·copy(SB)", symbol)
        self.source.update(id=self.name, symbol=symbol)
        self.text = self.text.replace("·copy(SB)", symbol).replace("MOVOU X0, (DI)", "PXOR X1, X0")
        (self.original / self.filename).write_text(self.text)
        (self.repo / self.filename).write_text(self.text)
        self.context.update(features=["asimd", "sve"], env={"GOFLAGS": "-tags=chosen", "CGO_ENABLED": "0"})
        # Both declarations have the same name and different ABI shapes.
        # Only the one selected for the source build may constrain the search.
        go_decl = "func transform(output, left, right []uint8)"
        for path, tag, decl in [("entry.go", "chosen", go_decl),
                                ("alternate.go", "!chosen", "func transform(values []byte) uint64")]:
            (self.repo / path).write_text(f"//go:build {tag}\n// +build {tag}\n\npackage kernel\n{decl}\n")
        (self.repo / "assets.go").write_text('package kernel\nimport _ "embed"\n//go:embed data.txt\nvar data string\n')
        (self.repo / "data.txt").write_text("frozen embedded package asset")
        self.ws.git("add", "-A")
        self.ws.git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "xor")
        self.base = self.ws.git("rev-parse", "HEAD")
        decl = {**self.declaration, "function_id": self.name, "evidence": "bytes xor 对可写输出逐字节处理"}
        plan = self.activate(self.handoff(decl))
        active = ref(self.ws, PLAN_PATH)
        root = root_directory(self.ws, active)
        root.mkdir(parents=True)
        # The live Go file differs from the pinned source used in Stage 4.
        (self.repo / "entry.go").write_text("package kernel\nfunc transform() int\n")
        (self.repo / "data.txt").unlink()
        inspect_missing(self.ws, active, plan, "copy", plan["functions"], root, {})
        receipt, = (root / "inspections").iterdir()
        observation, = read_json(verify_ref(self.ws, read_json(receipt)))["functions"]
        self.assertEqual(observation["context"]["declaration"]["file"], "entry.go")
        self.assertEqual(observation["context"]["signature"], go_decl)
        self.assertNotIn(symbol, observation["context"]["query"])
        candidates = [row["id"] for row in observation["templates"]["candidates"]]
        self.assertEqual(set(candidates[:2]), {"bytes-xor-neon", "bytes-xor-sve"})
        self.assertNotIn("bytes-hamming-neon", candidates)

        with self.assertRaisesRegex(WorkspaceError, "signature conflicts"):
            self.inspect("wrong-shape", query="bytes xor", signature="func transform(values []byte) uint64")
        index = load_index(DEFAULT_ASSETS)
        for query in ("bytes xor", symbol + " bytes xor"):
            hits = search(index, SimpleNamespace(query=query, signature=go_decl))["candidates"]
            self.assertEqual({row["id"] for row in hits}, {"bytes-xor-neon", "bytes-xor-sve"})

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
        command = [sys.executable, "-B", str(Path(__file__).resolve().parents[1] / "plan9_tasks.py"),
                   "--work-dir", self.root, "check", "--repo", self.repo]
        legacy = subprocess.run(command, text=True, capture_output=True)
        self.assertEqual(legacy.returncode, 1)
        self.assertIn("parent_plan", legacy.stderr)
        archived = subprocess.run([*command, "--plan", PLAN_PATH], text=True, capture_output=True, check=True)
        self.assertEqual(json.loads(archived.stdout)["status"], "plan_valid")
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

    @unittest.skipUnless(shutil.which("go") and shutil.which("clang"), "Go and clang required for SVE assembly")
    def test_whole_kernel_review_generate_archive_and_replay(self):
        self.exercise_whole_kernel(False)

    @unittest.skipUnless(shutil.which("go") and shutil.which("clang"), "Go and clang required for SVE assembly")
    def test_bodyless_public_entry_and_changed_archive_context(self):
        self.exercise_whole_kernel(True)

    def exercise_whole_kernel(self, direct):
        implementation = "Sum" if direct else "sumKernel"
        asm = implementation.lower() + "_arm64.s"
        go_source = implementation.lower() + "_arm64.go"
        arm = platform.machine().lower() in {"arm64", "aarch64"}
        qemu = os.environ.get("PLAN9_TEST_QEMU") or shutil.which("qemu-aarch64")
        if not arm and not qemu:
            self.skipTest("Requires native ARM64 or qemu-aarch64 (PLAN9_TEST_QEMU)")
        template = "words-sum-u64-sve"
        self.name = "amd64:copy_amd64.s:·sum(SB)"
        self.source.update(id=self.name, symbol="·sum(SB)")
        self.text = ("#include \"textflag.h\"\nTEXT ·sum(SB), NOSPLIT, $0-32\n"
                     " MOVQ a_base+0(FP), SI\n MOVQ a_len+8(FP), CX\n XORQ AX, AX\n"
                     "loop:\n TESTQ CX,CX\n JEQ done\n ADDQ (SI), AX\n ADDQ $8, SI\n DECQ CX\n JMP loop\n"
                     "done:\n MOVQ AX, ret+24(FP)\n RET\n")
        for root in (self.repo, self.original):
            (root / self.filename).write_text(self.text)
        (self.repo / "go.mod").write_text("module example.test/sum\n\ngo 1.16\n")
        self.ws.git("add", ".")
        self.ws.git("-c", "user.name=Fixture", "-c", "user.email=t@example.invalid", "commit", "-qm", "sum")
        self.base = self.ws.git("rev-parse", "HEAD")
        routes = self.root / "routes.json"
        write_json(routes, {"schema_version": 1, "files": [
            {"path": self.filename, "route": "plan9", "evidence": "Ordinary ABI0 Go assembly"}]})
        handoff = self.handoff({**self.declaration, "function_id": self.name, "region_id": "add", "source_lines": [9]},
                               source_routes=ref(self.ws, routes))
        # Stand in for the external DevKit scanner; task activation and all downstream gates are real.
        scanner = self.root / "scanner.py"
        scanner.write_text("#!/usr/bin/env python3\nfrom pathlib import Path\nimport sys\n"
                           "if sys.argv[1:] == ['--version']: print('test scanner')\n"
                           "else: (Path(sys.argv[-1]) / 'report.html').write_text('Fixture scan')\n")
        scanner.chmod(0o755)
        scan, _ = run_scan(self.ws, SimpleNamespace(base_commit=self.base, tree=self.ws.commit_tree(self.base),
                           routes=routes, source_types="go", build_system="other", output="scan", devkit=str(scanner),
                           reuse=None))
        go = str(Path(shutil.which("go")).resolve())
        self.go_version = subprocess.check_output([go, "version"], text=True).split()[2]
        # Fail a real subprocess for the unmatched 'add' region, independently of local model credentials.
        model = patch.dict(os.environ, {"PLAN9_SVE_OPENCODE": str(self.root / "offline-model")})
        model.start()
        self.addCleanup(model.stop)
        context = {k: v for k, v in self.context.items() if k != "features"}
        tree = self.ws.commit_tree(self.base)
        write_json(self.root / "baseline.json", {"schema_version": 1, "base_commit": self.base, "scan": scan,
                   "scanned_tree": tree, "results": [{"role": "original", "measured_tree": tree,
                   "status": "unavailable", "reason": "Test fixture has no runnable original ARM64 entry"}]})
        write_json(self.root / "performance.json", {"schema_version": 1, "workloads": [{
            "id": "sum", "entry": "Sum", "input_sha256": hashlib.sha256(b"1234").hexdigest(),
            "conditions": "fixed words", "role": "representative", "critical": True, "default_check": "default",
            "benchmark": "BenchmarkSum", "unit": "bytes", "work_per_op": 8}]})
        spec = {"schema_version": 2, "base_commit": self.base, "scan": scan,
            "baseline": ref(self.ws, "baseline.json"), "performance_scope": ref(self.ws, "performance.json"),
            "build_context": {**context, "go": go}, "handoff": handoff, "scope_review": "Source-based test",
            "tasks": [{"id": "copy", "functions": [self.name],
                       "write_paths": [asm, go_source, "entry_arm64.go"]}]}
        write_json(self.root / "stage4.json", spec)
        tasks = [sys.executable, "-B", str(Path(__file__).resolve().parents[1] / "plan9_tasks.py"),
                 "--work-dir", self.root]
        result = subprocess.run([*tasks, "plan", "--repo", self.repo, "--spec", "stage4.json"],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 1, result)
        self.assertTrue(result.stdout, result.stderr)
        activation = json.loads(result.stdout)
        self.assertEqual(activation["status"], "generation_failed")
        pinned = activation["plan"]
        plan = read_json(verify_ref(self.ws, pinned))
        self.assertEqual(plan["build_context"]["features"], ["sve"])
        failed, = activation["sve_execution"]["jobs"]
        self.assertEqual((failed["region_id"], failed["status"]), ("add", "generation_failed"))
        attempt = read_json(verify_ref(self.ws, failed["receipt"]))
        self.assertTrue(verify_ref(self.ws, attempt["commands"][-1]["stderr"]).stat().st_size)
        resumed = {}
        self.assertEqual(activate_plan(self.ws, spec, execution=resumed), (pinned, plan))
        self.assertEqual(resumed["jobs"][0]["receipt"], failed["receipt"])
        with self.assertRaisesRegex(WorkspaceError, "confirmed target features"):
            activate_plan(self.ws, {**spec, "parent_plan": pinned, "build_context": {**spec["build_context"], "features": []}})
        self.assertEqual(plan["first_entry_version"], 1)
        initial = self.inspect("keyword", query=template)
        def active_check():
            checked = subprocess.run([*tasks, "check", "--repo", self.repo], capture_output=True, text=True)
            self.assertEqual(checked.returncode, 1, (checked.stdout, checked.stderr))
            return json.loads(checked.stdout)
        contracts = active_check()["stage4_integration"]["reviews"]
        self.assertEqual({row["next_action"] for row in contracts if row["template_id"] == template},
                         {"review_template_contract"})
        queue, = worklist(self.ws, initial["path"])["functions"]
        self.assertEqual(queue["review"][0]["next_action"], "review_template_contract")
        index = self.ws.commit_tree(self.base)
        def review(name, contract, query=template):
            path = self.root / f"semantics-{name}.json"
            write_json(path, {"schema_version": 1, "function_id": self.name, "source": {
                "file": self.filename, "goarch": "amd64", "sha256": hashlib.sha256(self.text.encode()).hexdigest()},
                "contract": {"templates": {template: contract}}, "regions": []})
            return self.inspect(name, query=query, semantics=ref(self.ws, path))
        review("performance-only", {"status": "inapplicable", "reason": "The scalar baseline is already fast"})
        self.assertEqual(worklist(self.ws, initial["path"])["functions"][0]["review"][0]["contract_status"], "pending")
        failed = {"status": "inapplicable", "mismatch": "effects", "reason": "Fixture review claims saturating addition"}
        review("mismatch", failed)
        self.assertNotIn(template, [row["template_id"] for row in active_check()["stage4_integration"]["reviews"]])
        original, = worklist(self.ws, initial["path"])["functions"]
        self.assertFalse(original["review"])
        self.assertEqual([row["region_id"] for row in original["candidates"]], ["add"])
        observed = review("matched", {"status": "matched", "signature": "one []uint64 argument and uint64 result",
                          "boundary": "reads exactly len(a), including zero", "effects": "wraparound sum, no writes"},
                          query="opaque entry without a keyword hit")
        discovered, = read_json(verify_ref(self.ws, observed))["functions"]
        self.assertEqual([row["id"] for row in discovered["templates"]["candidates"]], [template])
        def whole_integration():
            result = active_check()
            self.assertEqual(result["status"], "pending")  # The independent unmatched region remains open.
            return next(row for row in result["stage4_integration"]["jobs"] if row["template_id"] == template)
        first = whole_integration()
        self.assertEqual((first["generation"], first["next_action"]), ("generated", "integrate_and_run_first_entry"))
        review("later-veto", failed)
        fresh = self.inspect("fresh")
        original, = worklist(self.ws, fresh["path"])["functions"]
        whole, = [row for row in original["candidates"] if row.get("scope") == "whole_function"]
        self.assertEqual(whole["generation_route"], "instantiate")
        region = {key: whole[key] for key in ("function_id", "region_id", "template_id")}
        region["entry"] = "Sum"
        rows = delivery_review(self.ws, {"vector_reviews": [{"function_id": self.name, "inspection": fresh,
                               "regions": []}]}, pinned, plan, [pinned], {self.name}, {}, [])
        self.assertEqual(next(r["next_action"] for r in rows if r["template_id"] == template), "instantiate")
        tests = self.root / "sum_test.go"
        call = ("func callSum(a []uint64, vector bool) uint64 { useVector = vector; return Sum(a) }"
                if direct else "func callSum(a []uint64, vector bool) uint64 { return Sum(a,vector) }")
        tests.write_text('package sum\nimport "testing"\n' + call + '\nfunc TestSum(t *testing.T) {\n'
                         ' before := calls; checked := 0\n'
                         ' for _, n := range []int{0, 1, 15, 16, 33, 1025} {\n'
                         '  a := make([]uint64,n); for i := range a { a[i] = uint64(i+1) }\n'
                         '  if got, want := callSum(a,true), callSum(a,false); got != want || got != uint64(n*(n+1)/2) { t.Fatal(n, got, want) }; checked++\n }\n'
                         ' t.Logf(`PLAN9_FIRST_ENTRY {"entry":"Sum","implementation":"·' + implementation + '",'
                         '"candidate_calls":%d,"checked_cases":%d}`, calls-before, checked)\n}\n')
        spec = self.root / "freeze.json"
        chosen = {"status": "use", "id": template, "reason": "Matches the reviewed reduction"}
        covered = [{"status": "inapplicable", "reason": "Whole kernel covers the complete source range"}]
        settings = {"candidate_id": "sum-sve", "revision": 1, "inspection": observed,
                    "generation": {"mode": "instantiate", "template_id": template, "function": implementation, "package": "sum"},
                    "functions": [{"id": self.name, "resources": {"templates": [chosen], "blocks": covered,
                                    "mappings": covered}, "model_gaps": []}],
                    "differential_tests": ["TestSum"], "inputs": [ref(self.ws, tests)],
                    "first_entry": {"file": "entry_arm64.go", "symbol": "Sum", "test": "TestSum",
                                    "implementation": {"file": "sumkernel_arm64.s", "symbol": "·sumKernel"},
                                    "overlays": [{"source": ref(self.ws, tests), "target": tests.name}]}}
        if direct:
            settings["first_entry"].update(kind="assembly_declaration", file=go_source,
                                           implementation={"file": asm, "symbol": "·Sum"})
        write_json(spec, settings)
        with self.assertRaisesRegex(WorkspaceError, "business entry"):
            freeze_plan(self.ws, spec)
        spec = self.root / "freeze-whole.json"
        write_json(spec, {**settings, "regional_sve": region})
        frozen = freeze_plan(self.ws, spec)["resource_plan"]
        arguments = [template, "--phase", "4", "--package", "sum", "--function", implementation,
                     "--feature", "sve", "--go-version", self.go_version, "--scope", "sum"]
        if not direct:
            decisions = self.root / "decisions.json"
            write_json(decisions, {"stage": 3, "word": {"allowed": True, "scopes": ["sum"]}})
            arguments.extend(["--decisions", str(decisions)])
        go = plan["build_context"]["go"]
        script = Path(__file__).resolve().parents[1] / "plan9_templates.py"
        dest = self.root / "generated"
        subprocess.run([sys.executable, "-B", str(script), "instantiate", *arguments, "--resource-plan",
                        str(self.root / frozen["path"]), "--output", dest, "--encoder", shutil.which("clang"),
                        "--build-cwd", self.repo, "--go", go], check=True, capture_output=True)
        manifest, = dest.glob("*manifest.json")
        encoding = read_json(manifest)["encoding"]
        self.assertTrue(encoding["probe"]["required_forms"])
        if direct and encoding["mode"] == "word":
            self.assertEqual(encoding["probe"]["status"], "unsupported")
            self.assertEqual(read_json(manifest)["word_authorization"]["policy"], "automatic_sve")
        for file in read_json(manifest)["outputs"]:
            shutil.copyfile(dest / file, self.repo / file)
        uses = {"function_id": self.name, "category": "templates", "id": template}
        if direct:
            # Both routes belong to the exported assembly symbol. Only its vector arm increments calls.
            (self.repo / "entry_arm64.go").write_text("package sum\nvar calls uint64\nvar useVector bool\n")
            source_path = self.repo / asm
            source = source_path.read_text()
            route = """    MOVBU ·useVector(SB), R5
    CBNZ R5, vector
    MOVD a_base+0(FP), R0
    MOVD a_len+8(FP), R1
    MOVD ZR, R3
scalar:
    CBZ R1, done
    MOVD.P 8(R0), R4
    ADD R4, R3
    SUB $1, R1
    B scalar
vector:
    MOVD ·calls(SB), R5
    ADD $1, R5
    MOVD R5, ·calls(SB)
"""
            source_path.write_text(source.replace("$0-32\n", "$0-32\n" + route))
            uses["integration"] = {"generated": ref(self.ws, dest / asm), "reason": "Direct assembly dispatch",
                                   "difference": "Add the scalar path and count actual calls to the vector path"}
            declaration = "func Sum(a []uint64) (ret uint64)"
            number = (self.repo / go_source).read_text().splitlines().index(declaration) + 1
            entry = {"file": go_source, "symbol": "Sum", "kind": "assembly_declaration",
                     "first_line": number, "last_line": number, "sha256": hashlib.sha256(declaration.encode()).hexdigest()}
        else:
            wrapper = ("func Sum(a []uint64, vector bool) uint64 {\n"
                       " if vector { calls++; return sumKernel(a) }; var n uint64; for _, v := range a { n += v }; return n\n}")
            (self.repo / "entry_arm64.go").write_text("package sum\nvar calls int\n" + wrapper + "\n")
            entry = {"file": "entry_arm64.go", "symbol": "Sum", "first_line": 3, "last_line": 5,
                     "sha256": hashlib.sha256(wrapper.encode()).hexdigest()}
        self.ws.git("add", ".")
        tree = self.ws.index_tree(self.repo)
        start, lines = symbol_text((self.repo / asm).read_text(), implementation)
        target = {"file": asm, "symbol": implementation, "first_line": start, "last_line": start + len(lines) - 1,
                  "sha256": hashlib.sha256("\n".join(lines).encode()).hexdigest()}
        use = self.root / "use.json"
        write_json(use, {"plan_sha256": frozen["sha256"], "result_tree": tree, "model_gaps": [], "uses": [{**uses, "target": target}],
            "entries": [{"function_id": self.name, "target": entry, "differential_tests": ["TestSum"],
                         "dispatch_tests": ["TestSum"]}]})
        receipt = run_first_entry(self.ws, frozen["path"], tree, "first-entry", qemu if not arm else None)
        passed = receipt["first_entry_receipt"]
        trial = read_json(verify_ref(self.ws, passed))
        self.assertEqual((trial["observation"]["candidate_calls"], trial["observation"]["checked_cases"]), (6, 6))
        spec = self.root / "archive.json"
        write_json(spec, {"schema_version": 1, "candidate_id": "sum-sve", "revision": 1, "mode": "instantiate",
                   "symbol": "·sum(SB)", "source_file": self.filename, "base_commit": self.base, "parent_tree": index,
                   "result_tree": tree, "resource_plan": frozen, "first_entry_receipt": passed, "resource_use": ref(self.ws, use), "go": go,
                   "inputs": [tests.name], "differential_tests": ["TestSum"], "generator": {"arguments": arguments,
                   "manifest": self.ws.relative(manifest), "encoder": shutil.which("clang")}})
        replay.record(self.ws, spec)
        receipt = self.root / "reports/plan9-candidates/sum-sve/1/replay.json"
        self.assertEqual(replay.replay(self.ws, receipt, "restored")["result_tree"], tree)
        whole = whole_integration()
        self.assertEqual(whole["status"], "integrated", whole)
        self.assertEqual((whole["first_entry_receipt"], whole["archive"]), (passed, ref(self.ws, receipt)))
        if direct:
            from plan9_resources import delivery_resources
            from plan9_regional import check_delivery_context
            checks = [{"id": kind, "kind": kind, "candidate_id": "sum-sve", "revision": 1, "tests": ["TestSum"]}
                      for kind in ("differential", "dispatch")]
            selection = {"base_commit": self.base, "required_checks": checks, "excluded": [],
                         "vector_reviews": [{"function_id": self.name, "inspection": observed, "regions": [
                             {**region, "candidate_id": "sum-sve", "revision": 1}]}]}
            usage = delivery_resources(self.ws, selection, {("sum-sve", 1): read_json(receipt)}, result_tree=tree)
            row, = [r for r in usage["regional_sve"] if r.get("template_id") == template]
            self.assertEqual((row["status"], row["entry_target"]), ("selected", entry))
            check_delivery_context(self.ws, [whole], usage)
            request = read_json(self.root / "request-matched.json")
            for name, changes in (("flags", {"asmflags": ["-D", "FRESH"]}), ("parent", {"parent_tree": tree})):
                changed = self.root / (name + ".json")
                write_json(changed, {**request, **changes})
                new_ref = inspect(self.ws, changed, self.root / ("inspection-" + name + ".json"))["inspection"]
                current = whole_integration()
                self.assertEqual((current["inspection"], current["status"]), (new_ref, "pending"))
                with self.assertRaisesRegex(WorkspaceError, "currently inspected tree and toolchain"):
                    check_delivery_context(self.ws, [current], usage)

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
        self.assertEqual(observed["automatic_regions"]["summary"]["discovered_regions"], 1)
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
