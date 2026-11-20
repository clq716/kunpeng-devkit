"""Run on the user's server with python3 -B -m unittest discover -s scripts/tests."""

import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import plan9_emit as emit
import plan9_pipeline as pipeline
import plan9_verify_entries as verify


class EntryVerification(unittest.TestCase):
    def test_server_measures_only_selected_subbenchmarks(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "go.mod").write_text("module benchselection\n\ngo 1.16\n")
            (root / "selection_test.go").write_text(
                'package benchselection\nimport "testing"\n'
                'func runs(b *testing.B){ for _,name:=range []string{"small-16","large","unused"}{'
                "b.Run(name,func(b *testing.B){for i:=0;i<b.N;i++{}})}}\n"
                "func BenchmarkOne(b *testing.B){runs(b)}\nfunc BenchmarkTwo(b *testing.B){runs(b)}\n"
            )
            expected = ["BenchmarkOne/small-16", "BenchmarkOne/large", "BenchmarkTwo/large"]
            logs = []
            measured = verify.measure(
                os.getenv("PLAN9_GO", "go"),
                {"package": root, "flags": ["-benchtime=1x"]},
                expected,
                root / "round.txt",
                logs,
            )
            self.assertEqual(set(measured), set(expected))
            self.assertEqual(len(logs), 2)
            self.assertTrue(all(Path(p).is_file() for p in logs))
            with self.assertRaisesRegex(ValueError, "Missing named benchmarks"):
                verify.measure(
                    os.getenv("PLAN9_GO", "go"),
                    {"package": root, "flags": ["-benchtime=1x"]},
                    ["BenchmarkOne/absent"],
                    root / "missing.txt",
                )

    def test_unapplied_report_uses_source_graph_and_excludes_fused_members(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "matches.json"
            graph = "a" * 64
            component = {
                "kind": "fusion",
                "match_id": "joined",
                "operator_id": "fusion",
                "scope": "loop",
                "instructions": ["fn/b01/i0", "fn/b01/i1", "fn/b02/i3"],
                "isa": "sve",
            }
            row = {
                "components": [component],
                "functional": "passed",
                "performance": "已采用",
                "migration": "operator",
                "tests": [
                    {"test": "TestDispatch", "dispatch": True, "status": "passed", "log": "trace.jsonl"}
                ],
                "encoding": "word",
                "cpg_sha256": graph,
            }
            base = {
                "schema_version": 1,
                "entries": [
                    {
                        "package_dir": "pkg",
                        "entry": "Add",
                        "logs": "logs",
                        "baseline": "portable",
                        "variants": {"sve": row},
                    }
                ],
            }

            def hit(ident, status):
                return {
                    "id": ident,
                    "family": ident,
                    "scope": "loop",
                    "function_id": "fn",
                    "blocks": ["b01"],
                    "requirements": ["span"] if status == "pending" else [],
                    "status": status,
                }

            doc = {
                "schema_version": 1,
                "cpg_sha256": graph,
                "matches": [
                    {**hit("joined", "matched"), "fusion": {"members": ["part"]}},
                    hit("part", "matched"),
                    hit("uninstalled", "matched"),
                    hit("unproven", "pending"),
                ],
                "gaps": [
                    {
                        "function_id": "fn",
                        "reason": "atomic side effect",
                        "status": "not_applicable",
                        "evidence": ["fn/b02/i5"],
                    }
                ],
            }
            path.write_text(json.dumps(doc))
            result = verify.with_matches(base, [path])
            rows = result["match_inventories"][0]["records"]
            self.assertEqual([r.get("match_id") for r in rows], ["uninstalled", "unproven", None])
            report = verify.report(result)
            for text in (
                "fn/b01/i0–1",
                "SVE · word",
                "TestDispatch",
                "portable",
                "已命中未接入",
                "待补匹配证据",
                "不适用",
                "无需性能测试",
                "span",
                "atomic side effect",
            ):
                self.assertIn(text, report)

    def test_selects_only_installed_operators_and_groups_by_entry(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "variant").mkdir()
            (root / "variant" / "k_arm64.s").write_text("TEXT ·unit(SB),4,$0-0\nRET\n")
            candidate = dict(
                candidate_id="sve",
                entry="Run",
                state="generated",
                encoding={"mode": "word"},
                reference="Go oracle",
                dispatch="Run chooses unit",
                outputs={"k_arm64.s": verify.sha(root / "variant/k_arm64.s")},
                components=[{"kind": "operator"}, {"kind": "fusion"}],
            )
            manifest = root / "candidate.json"
            manifest.write_text(json.dumps(candidate))
            src = {
                "id": "sve",
                "tree": "variant",
                "manifest": "candidate.json",
                "dispatch_tests": ["TestDispatch"],
            }
            fallback = {"id": "portable", "tree": "variant", "migration": "atom-only"}
            spec = {
                "schema_version": 1,
                "entries": [
                    {
                        "package_dir": ".",
                        "entry": "Run",
                        "tests": ["TestRun"],
                        "candidates": [src, fallback],
                        "baseline": {"id": "base", "tree": "variant"},
                        "benchmarks": ["BenchmarkRun"],
                    },
                    {"package_dir": ".", "entry": "Copy", "tests": ["TestCopy"], "candidates": [fallback]},
                ],
            }
            plans = verify.prepare(root, spec)
            self.assertEqual([p["performance"] for p in plans], [["sve"], []])
            (root / "variant/k_arm64.s").write_text("changed")
            with self.assertRaisesRegex(ValueError, "not installed"):
                verify.prepare(root, spec)

    def test_workload_regression_prevents_adoption(self):
        baseline = [{"small": 10.0, "large": 10.0}] * 10
        for small, large, win in [(10, 7, True), (10, 10, False), (14, 7, False)]:
            differences = verify.compare(baseline, [{"small": small, "large": large}] * 10)
            self.assertEqual(verify.dominates(differences), win)
        self.assertEqual(
            verify.RESULT.match("BenchmarkRun/length32-64   200  1.38 ns/op")[1], "BenchmarkRun/length32"
        )


class Emission(unittest.TestCase):
    def test_native_and_word_can_share_a_function(self):
        source = "TEXT ·body(SB),4,$0-0\n// SVE: incb x0\n// SVE: ptrue p0.b\nRET\n"
        args = SimpleNamespace(encoder=None, encoder_kind=None)

        def native(ins, dialect):
            if ins == "incb x0":
                return "NATIVE R0", ins, 0x0430E3E0

        def assemble(command, env, cwd, src, obj, listing):
            obj.write_bytes(b"object")
            return SimpleNamespace(returncode=0, stdout="listing", stderr="")

        with (
            patch.object(emit, "assembler_context", return_value=({}, [], {}, Path.cwd())),
            patch.object(emit, "check_assembler_version"),
            patch.object(emit, "lower_sve", side_effect=native),
            patch.object(emit, "discover_encoder", return_value={}),
            patch.object(emit, "encode_sve", return_value=([0x0430E3E0, 0x2518E3E0], {})),
            patch.object(emit, "probe_assembly", side_effect=assemble),
            patch.object(emit, "verify_sve_listing") as check,
        ):
            body, receipt = emit.lower_assembly(source, {"min_go": "1.16"}, args)
        self.assertIn("NATIVE R0", body)
        self.assertIn("WORD $0x2518e3e0", body)
        self.assertFalse(emit.sve_markers(body))
        self.assertEqual(receipt["mode"], "mixed")
        self.assertEqual(check.call_args.args[2], {2: 0x0430E3E0, 3: 0x2518E3E0})

    def test_project_assembler(self):
        args = SimpleNamespace(
            go=os.getenv("PLAN9_GO", "go"),
            encoder=os.getenv("PLAN9_ENCODER"),
            encoder_kind=None,
            build_cwd=None,
        )
        source = "TEXT ·sample(SB),4,$0-0\n// SVE: whilelo p0.b, x0, x1\nRET\n"
        body, receipt = emit.lower_assembly(source, {"min_go": "1.16"}, args)
        self.assertFalse(emit.sve_markers(body))
        self.assertEqual(len(receipt["forms"]), 1)
        expected = os.getenv("PLAN9_EXPECT_ENCODING")
        if expected:
            self.assertEqual(receipt["mode"], expected)
        with self.assertRaises(emit.Plan9Error):
            emit.lower_assembly(source.replace("RET", "BAD_GENERAL_OPCODE R0"), {"min_go": "1.16"}, args)


class Inventory(unittest.TestCase):
    def test_assets_link_to_original_ids(self):
        inv = pipeline.catalog()
        self.assertEqual(
            (len(inv["functions"]), len(inv["blocks"]), len(inv["atoms"]), len(inv["test_suites"])),
            (36, 57, 390, 22),
        )
        families = inv["operators"]["families"]
        implementations = {t["id"] for f in families.values() for t in f["templates"]}
        self.assertTrue({x["id"] for x in inv["functions"] if x["kind"] == "kernel"} <= implementations)
        self.assertTrue({x["id"] for x in inv["blocks"] if x["kind"] == "block"} <= implementations)
