"""Regression tests for candidate replay and publication in an isolated Git repo."""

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

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))
sys.dont_write_bytecode = True

import plan9_patch_gate as gate
import plan9_replay as replay
import plan9_templates as templates
import plan9_verify as verify
from plan9_resources import freeze_plan, inspect
from plan9_sve_syntax import lower_sve
from plan9_tasks import PLAN_PATH, build_plan
from plan9_workspace import Workspace, WorkspaceError, read_json, ref, sha256_file, write_json
from test_plan9_regions import AssemblyFixture


SOURCE = "#include \"textflag.h\"\n"
RETURN = "TEXT ·decodeCandidate(SB), NOSPLIT, $0-8\n\tMOVD $7, R0\n\tMOVD R0, ret+0(FP)\n\tRET\n"


class SVESyntaxTest(unittest.TestCase):
    def test_widening_byte_load_keeps_word_lanes_and_register_order(self):
        instruction = "ld1b { z7.s }, p3/z, [x6, x9]"
        reference = "ld1b {z7.s}, p3/z, [x6, x9]"
        self.assertEqual(lower_sve(instruction, "go-simd"),
                         ("ZLD1B (R9)(R6), P3.Z, [Z7.S]", reference, None))
        self.assertEqual(lower_sve(instruction, "go-openeuler"),
                         ("ZLD1B (R6)(R9), P3/Z, [Z7.S]", reference, None))
        self.assertIsNone(lower_sve(instruction.replace("x9", "x18"), "go-simd"))

    def test_single_table_lookup_preserves_index_table_and_result_order(self):
        for dialect in templates.DIALECTS:
            with self.subTest(dialect=dialect):
                source = "tbl z31.h, {z0.h}, z30.h"
                self.assertEqual(lower_sve(source, dialect), ("ZTBL Z30.H, [Z0.H], Z31.H", source, None))
                self.assertIsNone(lower_sve(source.replace("z30.h", "z30.b"), dialect))
                self.assertIsNone(lower_sve(source.replace("{z0.h}", "{z0.h, z1.h}"), dialect))

    def test_break_before_first_mismatch_keeps_predicate_roles(self):
        instruction = "brkb p7.b, p3/z, p1.b"
        self.assertEqual(lower_sve(instruction, "go-simd"),
                         ("PBRKB P1.B, P3.Z, P7.B", instruction, None))
        self.assertEqual(lower_sve(instruction, "go-openeuler"),
                         ("PBRKB P1.B, P3/Z, P7.B", instruction, None))


class SVEProbeTest(unittest.TestCase):
    source = 'TEXT ·example(SB), NOSPLIT, $0-0\n// SVE: whilelo p0.b, x3, x2\nRET\n'
    item = {"min_go": "1.16"}
    context = ({"version": "go version go1.26.10 linux/amd64", "asmflags": ["-D=EXAMPLE"]}, [], {}, Path("."))

    def test_cross_release_assembler_is_rejected_before_candidate_generation(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root)
            (path / "asm").touch()
            settings = {"GOROOT": root, "GOTOOLDIR": root, "GOEXPERIMENT": "", "GOARM64": "", "GOFLAGS": ""}
            with patch.object(templates, "run", side_effect=[
                    "go version go1.16.15 linux/amd64", json.dumps(settings), "asm version go1.26.10"]):
                with self.assertRaisesRegex(templates.Plan9Error, "go1.16.15.*go1.26.10"):
                    templates.assembler_context(SimpleNamespace(go=sys.executable, build_cwd=root))

    def generate(self, replies, *, source=None, encoding="auto", scope="example:scan", decisions=None, features=("sve",)):
        args = SimpleNamespace(phase=4, route="plan9", encoding=encoding, scope=scope, decisions=decisions,
                               encoder=None, encoder_kind=None, cache_dir=None, go_version="go1.26.10", feature=features)
        with patch.object(templates, "probe_assembly", side_effect=replies):
            return templates.encode_assembly(source or self.source, self.item, args, "fixture", self.context)

    @staticmethod
    def result(returncode=0, *, stdout="", stderr=""):
        return SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)

    @staticmethod
    def native_listing(word="60 1c 22 25"):
        return ("<unlinkable>.example STEXT size=8\n"
                "\t0x0000 00000 (candidate_arm64.s:2)\tPWHILELO R2, R3, P0.B\n"
                f"\t0x0000 {word} c0 03 5f d6\n")

    def rejected(self, instruction="PWHILELO"):
        return self.result(1, stderr=f'candidate_arm64.s:2: unrecognized instruction "{instruction}"\n'
                           'asm: assembly of candidate_arm64.s failed\n')

    def test_native_uses_verified_bytes_and_refuses_explicit_word(self):
        replies = [self.result(), self.result(stdout=self.native_listing())]
        output, encoding, authorization = self.generate(replies)
        self.assertIn("PWHILELO R2, R3, P0.B", output)
        self.assertEqual(encoding["mode"], "native")
        probe = encoding["probe"]
        self.assertEqual(probe["source_sha256"], templates.digest(self.source))
        self.assertEqual(probe["required_forms"], [{"line": 2, "instruction": "whilelo p0.b, x3, x2"}])
        self.assertEqual(probe["control"], {"status": "passed"})
        self.assertEqual(probe["attempts"][0]["status"], "supported")
        self.assertIsNone(authorization)
        with self.assertRaises(templates.Plan9Error) as error:
            self.generate(replies, encoding="word")
        self.assertEqual(error.exception.code, "word_unnecessary")

    def test_rejected_native_forms_automatically_emit_word_only_for_a_confirmed_sve_target(self):
        replies = [self.result(), self.rejected(), self.rejected("WHILELO")]
        with patch.object(templates, "discover_encoder", return_value={}), \
                patch.object(templates, "encode_sve", return_value=([0x25221c60], {})):
            output, encoding, policy = self.generate(replies, scope=None)
        self.assertIn("WORD $0x25221c60 // SVE: whilelo p0.b, x3, x2", output)
        self.assertEqual(encoding["probe"]["status"], "unsupported")
        self.assertEqual(policy, {"policy": "automatic_sve", "target_feature": "sve", "scope": None})
        for features in (None, ("asimd",)):
            with self.subTest(features=features), self.assertRaises(templates.Plan9Error) as error:
                self.generate(replies, features=features)
            self.assertEqual(error.exception.code, "target_sve_unconfirmed")
        with tempfile.TemporaryDirectory() as directory:
            other = Path(directory) / "non-word.json"
            write_json(other, {"stage": 3, "other": True})
            with patch.object(templates, "discover_encoder", return_value={}), \
                    patch.object(templates, "encode_sve", return_value=([0x25221c60], {})):
                _, _, policy = self.generate(replies, decisions=other, scope=None)
            self.assertEqual(policy["policy"], "automatic_sve")
            refusal = Path(directory) / "decisions.json"
            write_json(refusal, {"stage": 3, "word": {"allowed": False}})
            with self.assertRaises(templates.Plan9Error) as error:
                self.generate(replies, decisions=refusal)
            self.assertEqual(error.exception.code, "word_not_authorized")

    def test_word_requires_actual_rejection_and_exact_scope(self):
        replies = [self.result(), self.rejected(), self.rejected("WHILELO")]
        with tempfile.TemporaryDirectory(prefix="plan9-word-scope-") as temporary:
            decisions = Path(temporary) / "decisions.json"
            write_json(decisions, {"stage": 3, "word": {"allowed": True, "scopes": ["example:other"]}})
            with self.assertRaises(templates.Plan9Error) as error:
                self.generate(replies, decisions=decisions)
            self.assertEqual(error.exception.code, "word_not_authorized")
            self.assertEqual(error.exception.details["probe"]["status"], "unsupported")
            self.assertEqual(error.exception.details["probe"]["attempts"][0]["rejected_forms"],
                             [{"line": 2, "instruction": "whilelo p0.b, x3, x2"}])
            decisions = Path(temporary) / "authorized.json"
            write_json(decisions, {"stage": 3, "word": {"allowed": True, "scopes": ["example:scan"]}})
            with patch.object(templates, "discover_encoder", return_value={}), \
                    patch.object(templates, "encode_sve", return_value=([0x25221c60], {})):
                output, encoding, authorization = self.generate(replies, decisions=decisions)
            self.assertIn("WORD $0x25221c60 // SVE: whilelo p0.b, x3, x2", output)
            self.assertEqual([item["status"] for item in encoding["probe"]["attempts"]], ["unsupported", "unsupported"])
            self.assertEqual(authorization["scope"], "example:scan")

    def test_unmapped_control_and_wrong_bytes_never_fall_back_to_word(self):
        # CNTB is valid SVE, but this operand form has no reviewed dialect mapping.
        unmapped = self.source.replace("RET", "// SVE: cntb x7\nRET")
        cases = (
            ("needs_model_native_lowering", [self.result(), self.rejected(), self.result()],
             unmapped, "passed", ["unsupported", "incomplete"]),
            ("probe_error", [self.result(1, stderr="unknown package flag")], self.source, "failed", []),
            ("probe_encoding_mismatch", [self.result(), self.result(stdout=self.native_listing("00 00 00 00")),
                                        self.rejected("WHILELO")], self.source, "passed", ["error", "unsupported"]),
        )
        for code, replies, source, control, attempts in cases:
            with self.subTest(code=code), patch.object(templates, "word_authorization") as authorize:
                with self.assertRaises(templates.Plan9Error) as error:
                    self.generate(replies, source=source, encoding="word")
                self.assertEqual(error.exception.code, code)
                self.assertEqual(error.exception.details["probe"]["control"]["status"], control)
                self.assertEqual([item["status"] for item in error.exception.details["probe"]["attempts"]], attempts)
                authorize.assert_not_called()


class WorkflowTest(unittest.TestCase):
    def setUp(self):
        go = shutil.which("go")
        if not go:
            self.skipTest("Go toolchain required")
        self.go = str(Path(go).resolve())
        temp = tempfile.TemporaryDirectory(prefix="plan9 workflow ")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.repo = self.root / "project"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q", self.repo], check=True)
        self.ws = Workspace(self.root, self.repo)
        self.ws.git("config", "core.autocrlf", "false")
        self.ws.git("config", "user.name", "Plan 9 test")
        self.ws.git("config", "user.email", "plan9@example.invalid")
        self.write("project/go.mod", "module example.com/flate\n\ngo 1.16\n")
        self.write("project/decode_amd64.s", SOURCE)
        self.write("project/dispatch.go", 'package flate\nfunc selected() string { return "go" }\n')
        self.tests = self.write("inputs/decode_test.go", "package flate\nimport \"testing\"\n"
                                "func TestDecode(t *testing.T) { t.Run(\"multiblock\", func(t *testing.T) {"
                                "if selected() != \"go\" { t.Fatal(\"wrong decoded output\") } }) }\n")
        self.ws.git("add", "-A")
        self.ws.git("commit", "-qm", "base")
        self.base = self.ws.git("rev-parse", "HEAD")
        self.base_tree = self.ws.commit_tree(self.base)

    def test_managed_generator_inherits_the_frozen_explicit_word_constraint(self):
        from plan9_resources import bind_word_constraint, workspace_word_constraint

        denied = self.write("reports/plan9_decisions.json", '{"stage":3,"word":{"allowed":false}}')
        plan = {"features": ["sve"], "word_constraint": workspace_word_constraint(self.ws)}
        args = SimpleNamespace(scope=None, decisions=None, feature=["sve"])
        bind_word_constraint(self.ws, plan, args)
        self.assertEqual(Path(args.decisions), denied)
        with self.assertRaises(templates.Plan9Error) as caught:
            templates.word_policy(args.decisions, args, {})
        self.assertEqual(caught.exception.code, "word_not_authorized")
        args.decisions = str(self.write("allow.json", '{"stage":3,"word":{"allowed":true,"scopes":["sum"]}}'))
        with self.assertRaisesRegex(WorkspaceError, "frozen"):
            bind_word_constraint(self.ws, plan, args)
        denied.unlink()
        with self.assertRaisesRegex(WorkspaceError, "changed"):
            bind_word_constraint(self.ws, plan, args)

    def write(self, path, value):
        path = self.root / path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(value, encoding="utf-8")
        return path

    def stage(self):
        self.ws.git("add", "-A")
        return self.ws.index_tree(self.repo)

    def recorded(self, identifier, result, *, revision=1, parent=None, **extras):
        spec = {
            "schema_version": 1, "candidate_id": identifier, "revision": revision,
            "parent_revision": revision - 1 or None, "source_file": "decode_amd64.s",
            "symbol": "decode", "base_commit": self.base, "parent_tree": parent or self.base_tree,
            "result_tree": result, "mode": "patch", "go": self.go,
            "differential_tests": ["TestDecode/multiblock"],
            "inputs": [{"path": self.ws.relative(self.tests), "target": "decode_test.go"}],
            "build_env": {"CGO_ENABLED": "0", "GOENV": "off", "GOFLAGS": "", "GOWORK": "off"},
            **extras,
        }
        description = self.root / f"{identifier}-{revision}.json"
        write_json(description, spec)
        replay.record(self.ws, description)
        return self.root / "reports" / "plan9-candidates" / identifier / str(revision) / "replay.json"

    def generate(self, tool, mode, arguments):
        destination = self.root / "generated"
        command = [
            sys.executable, str(SCRIPTS / tool), mode, *arguments,
            "--go", self.go, "--build-cwd", str(self.repo), "--output", str(destination),
        ]
        subprocess.run(command, cwd=self.repo, check=True, capture_output=True,
                       env={**os.environ, "GOFLAGS": "", "GOENV": "off", "GOWORK": "off",
                            "CGO_ENABLED": "0", "PYTHONDONTWRITEBYTECODE": "1", "GOTOOLCHAIN": "local"})
        manifest, = destination.glob("*_plan9_manifest.json")
        for filename in read_json(manifest)["outputs"]:
            shutil.copyfile(destination / filename, self.repo / filename)
        return manifest

    def replay_twice(self, recipe):
        first = self.root / "first copy"
        second = self.root / "second copy"
        replay.replay(self.ws, recipe, first)
        replay.replay(self.ws, recipe, second)
        for path in (first / "generated").iterdir():
            if path.suffix in (".s", ".go"):
                self.assertEqual(path.read_bytes(), (second / "generated" / path.name).read_bytes())
        return first, second

    def test_template_replay_with_locked_context(self):
        arguments = ["words-reverse64-neon", "--phase", "4", "--package", "flate",
                     "--function", "Reverse64", "--feature", "asimd"]
        manifest = self.generate("plan9_templates.py", "instantiate", arguments)
        recipe = self.recorded("template", self.stage(), mode="instantiate",
                               generator={"manifest": self.ws.relative(manifest), "arguments": arguments})
        self.replay_twice(recipe)
        goarm64 = read_json(recipe)["toolchain"]["goarm64"]
        if goarm64:
            different = "v8.1" if goarm64 != "v8.1" else "v8.0"
            with patch.dict(os.environ, {"GOARM64": different}), self.assertRaisesRegex(WorkspaceError, "differ"):
                replay.replay(self.ws, recipe, "bad-toolchain")

    def test_composition_replay_and_changed_host(self):
        self.write("inputs/host.s", SOURCE + "TEXT ·{{FUNCTION}}(SB), NOSPLIT, $0-24\n"
                   "\tMOVD value+0(FP), R0\n\tMOVD count+8(FP), R1\n"
                   "// BLOCK: shift\n\tMOVD R2, ret+16(FP)\n\tRET\n")
        self.write("inputs/host.go", "package {{PACKAGE}}\nfunc {{FUNCTION}}(value, count uint64) uint64\n")
        original = self.root / "inputs" / "compose.json"
        write_json(original, {
            "schema_version": 1, "route": "plan9", "asm_source": "host.s", "go_source": "host.go",
            "blocks": [{
                "id": "shift", "template_id": "shift-right-u64",
                "bindings": {"value": "R0", "count": "R1", "result": "R2"},
                "conditions_checked": {"bmi2_shift": "Read from the two unsigned inputs."},
                "live_registers": [], "live_flags": True,
            }],
        })
        arguments = ["--phase", "4", "--package", "flate", "--function", "Shift",
                     "--recipe", str(original)]
        manifest = self.generate("plan9_blocks.py", "compose", arguments)
        arguments[-1] = "inputs/compose.json"
        recipe = self.recorded("compose", self.stage(), mode="compose",
                               generator={"manifest": self.ws.relative(manifest), "arguments": arguments})
        self.replay_twice(recipe)
        archived_host = recipe.parent / "compose" / "host.s"
        archived_host.write_text(SOURCE)
        with self.assertRaisesRegex(WorkspaceError, "digest mismatch"):
            replay.replay(self.ws, recipe, "changed-host")

    def test_template_free_regional_compose_probes_records_and_replays(self):
        clang = shutil.which("clang")
        if not clang:
            self.skipTest("clang required for verified WORD generation")
        fixture = AssemblyFixture(self.repo, "decode_amd64.s")
        function = fixture.add_function("·decode(SB)", 8, [(None, "MOVQ $1, ret+0(FP); RET")])
        profile = fixture.write()
        source = {"file": fixture.file, "goarch": "amd64", "sha256": profile["source_sha256"][fixture.file]}
        self.ws.git("add", "-A")
        self.ws.git("commit", "-qm", "source function")
        self.base = self.ws.git("rev-parse", "HEAD")
        self.base_tree = self.ws.commit_tree(self.base)
        cfg = self.root / "cfg.json"
        write_json(cfg, profile)
        context = {"go": self.go, "goos": "linux", "goarches": ["amd64", "arm64"],
                   "tags": [], "features": ["sve"], "evidence": "Isolated encoding test target"}
        handoff = self.root / "handoff.json"
        write_json(handoff, {"schema_version": 1, "cfg_status": "complete", "build_context": context,
                             "cfg": ref(self.ws, cfg), "functions": [
                                 {"id": function["id"], "file": fixture.file, "goarch": "amd64",
                                  "symbol": "·decode(SB)", "source_sha256": source["sha256"]},
                             ]})
        scan = {"base_commit": self.base, "exit_code": 0, **{
            name: ref(self.ws, self.write("scan." + name, "Isolated scan fixture\n")) for name in ("log", "report")
        }}
        task_plan = self.root / PLAN_PATH
        task_plan.parent.mkdir()
        write_json(task_plan, build_plan(self.ws, {
            "schema_version": 1, "base_commit": self.base, "scan": scan,
            "handoff": ref(self.ws, handoff), "build_context": context, "tasks": [
                {"id": "decode", "functions": [function["id"]],
                 "write_paths": ["decodekernel_arm64.go", "decodekernel_arm64.s"]},
            ],
        }))
        region = "byte-table-lookup"
        semantics = self.root / "semantics.json"
        write_json(semantics, {
            "schema_version": 1, "function_id": function["id"], "source": source,
            "contract": {"semantic_facts": {"effects": {"value": "pure", "evidence": "Result uses only registers"}}},
            "regions": [{"id": region, "blocks": [function["entry"]], "reuse": "pending",
                         "sve": "The bounded lookup can execute a single SVE table operation", "semantic_facts": {"operation": {
                             "value": "local-table-lookup", "evidence": "Known first table value",
                         }}}],
        })
        version = subprocess.check_output([self.go, "version"], text=True).split()[2]
        spec = self.root / "inspect.json"
        write_json(spec, {
            "schema_version": 1, "task_plan": ref(self.ws, task_plan), "task_id": "decode",
            "parent_tree": self.base_tree, "go_version": version, "functions": [
                {"id": function["id"], "query": "first byte of a bounded table", "semantics": ref(self.ws, semantics)},
            ],
        })
        observed = inspect(self.ws, spec, "inspection.json")["inspection"]
        plan_spec = self.root / "resource-plan.json"
        regional = {"function_id": function["id"], "region_id": region, "entry": "decode"}
        self.tests.write_text('package flate\nimport "testing"\nfunc TestDecode(t *testing.T) {'
                              't.Run("multiblock",func(t *testing.T){ before := calls; '
                              'if decode()!=1 { t.Fatal("wrong table value") }; '
                              't.Logf(`PLAN9_FIRST_ENTRY {"entry":"decode","implementation":"decodeKernel",'
                              '"candidate_calls":%d,"checked_cases":1}`,calls-before) }) }\n')
        request = {
            "inspection": observed, "candidate_id": "regional", "revision": 1,
            "generation": {"mode": "compose", "blocks": [], "package": "flate", "function": "decodeKernel"},
            "functions": [{"id": function["id"], "resources": {
                kind: [{"status": "inapplicable", "reason": "Source count has no matching resource"}]
                for kind in ("templates", "blocks", "mappings")
            }, "model_gaps": [{"source_lines": [3, 4], "reason": "Use the first SVE table value"}]}],
            "differential_tests": ["TestDecode/multiblock"], "inputs": [ref(self.ws, self.tests)],
        }
        request["first_entry"] = {"file": "decodekernel_arm64.go", "symbol": "decode",
                                  "implementation": {"file": "decodekernel_arm64.s", "symbol": "decodeKernel"},
                                  "test": "TestDecode/multiblock",
                                  "overlays": [{"source": ref(self.ws, self.tests), "target": "decode_test.go"}]}
        write_json(plan_spec, request)
        with self.assertRaisesRegex(WorkspaceError, "selected blocks"):
            freeze_plan(self.ws, plan_spec)
        patch_spec = self.root / "patch-resource-plan.json"
        write_json(patch_spec, {**request, "regional_sve": regional, "generation": {"mode": "patch"}})
        with self.assertRaisesRegex(WorkspaceError, "Use compose"):
            freeze_plan(self.ws, patch_spec)
        plan_spec = self.root / "regional-resource-plan.json"
        write_json(plan_spec, {**request, "regional_sve": regional})
        plan = freeze_plan(self.ws, plan_spec)["resource_plan"]

        host = self.write("inputs/host.s", SOURCE + "TEXT ·{{FUNCTION}}(SB), NOSPLIT, $0-8\n"
                          "\tVMOVI $1, V1.B16\n\tVMOVI $0, V2.B16\n"
                          "// SVE: tbl z0.b, {z1.b}, z2.b\n"
                          "\tVMOV V0.B[0], R0\n\tMOVD R0, ret+0(FP)\n\tRET\n")
        original = host.read_text(encoding="utf-8")
        self.write("inputs/host.go", "package {{PACKAGE}}\nfunc {{FUNCTION}}() uint64\n"
                   "\nvar calls int\nfunc decode() uint64 {\n\tv := decodeKernel(); calls++; return v\n}\n")
        recipe_path = self.root / "inputs" / "compose.json"
        write_json(recipe_path, {"schema_version": 1, "route": "plan9", "asm_source": "host.s",
                                 "go_source": "host.go", "blocks": []})
        arguments = ["--phase", "4", "--package", "flate", "--function", "decodeKernel",
                     "--feature", "sve", "--go-version", version, "--recipe", str(recipe_path)]
        generate_args = [*arguments, "--resource-plan", str(self.root / plan["path"]), "--encoder", clang]
        host.write_text("\n".join(line for line in original.splitlines() if "// SVE:" not in line) + "\n",
                        encoding="utf-8")
        with self.assertRaises(subprocess.CalledProcessError) as error:
            self.generate("plan9_blocks.py", "compose", generate_args)
        self.assertIn(b"requires SVE source markers", error.exception.stderr)
        host.write_text(original, encoding="utf-8")
        generated = self.generate("plan9_blocks.py", "compose", generate_args)
        manifest = read_json(generated)
        self.assertEqual(manifest["blocks"], [])
        self.assertEqual(manifest["resource_plan"]["sha256"], plan["sha256"])
        self.assertEqual(manifest["encoding"]["probe"]["control"]["status"], "passed")
        self.assertEqual(manifest["encoding"]["probe"]["required_forms"],
                         [{"line": 5, "instruction": "tbl z0.b, {z1.b}, z2.b"}])
        output = self.repo / "decodekernel_arm64.s"
        assembly = output.read_text(encoding="utf-8")
        self.assertIn("// SVE: tbl z0.b, {z1.b}, z2.b", assembly)
        if manifest["encoding"]["mode"] == "word":
            self.assertEqual(manifest["encoding"]["probe"]["status"], "unsupported")
            self.assertIn("WORD $0x05223020", assembly)
            self.assertEqual(manifest["word_authorization"]["policy"], "automatic_sve")
        else:
            self.assertEqual(manifest["encoding"]["probe"]["status"], "supported")
            self.assertIn("ZTBL Z2.B, [Z1.B], Z0.B", assembly)
        tree = self.stage()
        actual = self.root / "use.json"
        target = {"file": output.name, "symbol": "decodeKernel", "first_line": 2,
                  "last_line": len(assembly.splitlines()),
                  "sha256": templates.digest("\n".join(assembly.splitlines()[1:]))}
        write_json(actual, {"plan_sha256": plan["sha256"], "result_tree": tree, "uses": [],
                            "model_gaps": [{"function_id": function["id"], "index": 0,
                                            "reason": "SVE table lookup with no template", "target": target}]})
        from plan9_first_entry import run
        import platform
        qemu = os.environ.get("PLAN9_TEST_QEMU") or shutil.which("qemu-aarch64")
        if not qemu and platform.machine().lower() not in {"arm64", "aarch64"}:
            self.skipTest("First-entry differential requires ARM64 or qemu-aarch64")
        with replay.build_environment({"CGO_ENABLED": "0", "GOENV": "off", "GOFLAGS": "", "GOWORK": "off"}):
            pilot = run(self.ws, plan["path"], tree, "pilot", qemu)
        archive = self.recorded("regional", tree, mode="compose", symbol="·decode(SB)",
                                first_entry_receipt=pilot["first_entry_receipt"],
                                resource_plan=plan, resource_use=ref(self.ws, actual),
                                generator={"manifest": self.ws.relative(generated),
                                           "arguments": arguments, "encoder": clang})
        result = replay.replay(self.ws, archive, "restored")
        self.assertEqual(result["generator"]["status"], "regenerated")
        self.assertEqual(result["result_tree"], tree)

    def test_verification_rejects_go_source_overlay(self):
        builds = [{"id": name, "kind": name} for name in ("amd64_build", "arm64_build")]
        proposal = self.prepare("overlay", [], [], [], builds, [])
        spec = self.root / "overlay-spec.json"
        write_json(spec, {
            "schema_version": 1, "go": {"path": self.go, "sha256": sha256_file(self.go)},
            "env": {"GOENV": "off", "GOWORK": "off", "GOFLAGS": "-overlay=alternate.json"},
            "checks": {check["id"]: {"args": ["./..."]} for check in builds},
        })
        result = verify.verify(self.ws, proposal, spec, "overlay-receipt.json")
        self.assertEqual(result["status"], "fail")
        self.assertIn("overlay", result["error"])

    def test_failed_decode_cannot_enter_a_verified_fallback_patch(self):
        self.write("project/decode_arm64.s", SOURCE + RETURN)
        self.write("project/decode_arm64.go", "package flate\nfunc decodeCandidate() int\n")
        self.write("project/dispatch.go", 'package flate\nfunc selected() string { return "asm" }\n')
        bad_tree = self.stage()
        bad = self.recorded("decode-arm64", bad_tree)
        replay.replay(self.ws, bad, "restore-failed")
        self.assertEqual(self.ws.index_tree("restore-failed/source"), bad_tree)

        self.write("project/decode_arm64.s", SOURCE + RETURN.replace("$7", "$8"))
        repaired_tree = self.stage()
        repaired = self.recorded("decode-arm64", repaired_tree, revision=2)
        replay.replay(self.ws, repaired, "restore-repair")
        self.assertEqual(self.ws.index_tree("restore-repair/source"), repaired_tree)

        builds = [{"id": name, "kind": name} for name in ("amd64_build", "arm64_build")]
        candidate_checks = []
        for kind in ("differential", "dispatch", "coverage", "performance"):
            check = {"id": kind, "kind": kind, "candidate_id": "decode-arm64", "revision": 2}
            if kind in ("differential", "dispatch"):
                check["tests"] = ["TestDecode/multiblock"]
            candidate_checks.append(check)
        first_exclusion = {"candidate_id": "decode-arm64", "revision": 1, "reason": "earlier revision"}
        failed_proposal = self.prepare("failed", [], [ref(self.ws, repaired)], [first_exclusion],
                                       builds + [{"id": "asmdecl", "kind": "asmdecl"}] + candidate_checks,
                                       ["decode_arm64.go", "decode_arm64.s", "dispatch.go"])
        failed = self.run_verification("failed", failed_proposal, self.tests)
        failure = next(check for check in read_json(failed)["checks"] if check["id"] == "differential")
        self.assertEqual(failure["status"], "fail")
        self.assertIn("wrong decoded output", (self.root / failure["log"]["path"]).read_text())
        performance = next(check for check in read_json(failed)["checks"] if check["id"] == "performance")
        self.assertEqual(performance["status"], "blocked")
        with self.assertRaises(WorkspaceError):
            gate.publish(self.ws, SimpleNamespace(proposal=failed_proposal, verification=failed))
        self.assertFalse((self.root / "reports" / "migration.patch").exists())

        self.ws.git("read-tree", "--reset", "-u", self.base_tree)
        self.write("project/dispatch.go", 'package flate\nfunc selected() string { return "go" }\n'
                   'func version() string { return "arm64-ready" }\n')
        fallback = self.stage()
        common = self.root / "common.patch"
        common.write_bytes(self.ws.git_bytes("diff", "--no-renames", self.base_tree, fallback))
        good = self.prepare(
            "good", [{"id": "portable", "parent_tree": self.base_tree, "result_tree": fallback,
                      "patch": ref(self.ws, common)}], [],
            [first_exclusion, {"candidate_id": "decode-arm64", "revision": 2, "reason": "multiblock differential failed",
              "evidence": ref(self.ws, failed)}],
            builds + [{"id": "fallback", "kind": "fallback", "candidate_id": "decode-arm64",
                       "tests": ["TestDecode/multiblock"]}],
            ["dispatch.go"],
        )
        passed = self.run_verification("good", good, self.tests)
        receipt = read_json(passed)
        self.assertEqual(receipt["status"], "pass", receipt)
        with self.assertRaises(WorkspaceError):
            gate.publish(self.ws, SimpleNamespace(proposal=good, verification=failed))
        prepared = self.root / read_json(good)["checkout"] / "dispatch.go"
        saved = prepared.read_bytes()
        prepared.write_bytes(saved.replace(b'"go"', b'"asm"'))
        with self.assertRaisesRegex(WorkspaceError, "differs"):
            gate.publish(self.ws, SimpleNamespace(proposal=good, verification=passed))
        prepared.write_bytes(saved)
        published = gate.publish(self.ws, SimpleNamespace(proposal=good, verification=passed))
        self.assertEqual(published["status"], "published")
        delivered = self.ws.checkout(self.base_tree, "delivered")
        self.ws.apply_patch(delivered, self.root / published["patch"]["path"])
        self.assertEqual(self.ws.index_tree(delivered), fallback)
        self.assertNotIn("decode_arm64", (self.root / published["patch"]["path"]).read_text())
        self.assertTrue(bad.is_file())
        self.assertTrue(repaired.is_file())

        self.write("project/dispatch.go", saved.decode().replace("arm64-ready", "arm64-next"))
        changed_tree = self.stage()
        changed_patch = self.root / "changed.patch"
        changed_patch.write_bytes(self.ws.git_bytes("diff", self.base_tree, changed_tree))
        changed = read_json(self.root / "good-selection.json")
        changed["common"][0].update(result_tree=changed_tree, patch=ref(self.ws, changed_patch))
        new_selection = self.root / "new-selection.json"
        write_json(new_selection, changed)
        new = gate.prepare(self.ws, SimpleNamespace(selection=new_selection, output="new-tree"))
        with self.assertRaisesRegex(WorkspaceError, "exact proposal"):
            gate.publish(self.ws, SimpleNamespace(proposal=new["proposal"]["path"], verification=passed))

    def prepare(self, name, common, candidates, excluded, checks, paths):
        selection = self.root / f"{name}-selection.json"
        write_json(selection, {"schema_version": 1, "base_commit": self.base, "common": common,
                               "candidates": candidates, "excluded": excluded, "required_checks": checks,
                               "paths": paths})
        result = gate.prepare(self.ws, SimpleNamespace(selection=selection, output=f"{name}-tree"))
        return self.root / result["proposal"]["path"]

    def run_verification(self, name, proposal, tests):
        checks = {}
        driver = self.write("inputs/driver.py", "from pathlib import Path\nimport sys\n"
                            "Path(sys.argv[2], 'summary.txt').write_text('fixture')\n")
        for check in read_json(proposal)["required_checks"]:
            kind = check["kind"]
            if kind.endswith("_build") or kind == "asmdecl":
                checks[check["id"]] = {"args": ["./..."]}
            elif kind in ("coverage", "performance"):
                checks[check["id"]] = {"package": ".", "argv": [sys.executable, str(driver),
                                      "@BINARY@", "@EVIDENCE_DIR@"], "artifacts": ["summary.txt"],
                                      "inputs": [ref(self.ws, driver)]}
            else:
                checks[check["id"]] = {"package": "."}
        spec = self.root / f"{name}-verify.json"
        write_json(spec, {"schema_version": 1, "go": {"path": self.go, "sha256": sha256_file(self.go)},
                          "env": {"GOENV": "off", "GOWORK": "off", "GOFLAGS": "", "CGO_ENABLED": "0"},
                          "overlays": [{"target": "decode_test.go", "source": ref(self.ws, tests)}], "checks": checks})
        output = self.root / f"{name}-receipt.json"
        run_command = verify.run_command
        host_is_arm64 = verify.platform.machine().lower() in ("arm64", "aarch64")

        def simulate_arm_execution(argv, cwd, env, log, timeout):
            if not host_is_arm64 and argv[1:3] == ["tool", "test2json"]:
                # Cross-build the actual arm64 executable, then exercise the same fixture's
                # Go assertion on the host. This tests admission, not native ISA behavior.
                argv = [self.go, "test", "-json", "-count=1", "."]
                env = {**env, "GOARCH": "amd64"}
            return run_command(argv, cwd, env, log, timeout)

        with patch.object(verify.platform, "machine", return_value="aarch64"), \
                patch.object(verify, "run_command", side_effect=simulate_arm_execution):
            verify.verify(self.ws, proposal, spec, output)
        return output


if __name__ == "__main__":
    unittest.main()
