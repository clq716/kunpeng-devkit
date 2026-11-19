"""Semantic test selection, rendering and reuse across real candidate replay."""

import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import tempfile
import unittest


SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))
sys.dont_write_bytecode = True

import plan9_replay as replay
import plan9_verify as verify
from plan9_tests import verify_writable_fixture
from plan9_workspace import Workspace, read_json, ref, sha256_file, write_json


PREFIX_FACTS = {
    "operation": "first-difference", "element_bits": 8, "access": "contiguous", "bounds": "bounded",
    "result": "first-difference-or-length", "effects": "read-only", "dependency": "early-exit",
    "permits_empty": True,
}
XOR_FACTS = {
    "operation": "xor", "element_bits": 8, "access": "contiguous", "bounds": "bounded",
    "result": "store-each-element", "alias": "exact-or-disjoint", "effects": "output-only",
    "dependency": "independent", "permits_empty": True,
}
SUM_FACTS = {
    "operation": "sum", "element_bits": 64, "access": "contiguous", "bounds": "bounded",
    "result": "sum-mod-2^64", "effects": "read-only", "dependency": "associative-reduction",
    "permits_empty": True,
}
BUILD_ENV = {"CGO_ENABLED": "0", "GOENV": "off", "GOFLAGS": "", "GOWORK": "off"}


class SemanticTestsTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="plan9 semantic tests ")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.project = self.root / "project"
        self.project.mkdir()
        self.source = self.write("project/sum_amd64.s", """#include "textflag.h"
TEXT ·Sum(SB), NOSPLIT, $0-32
    MOVQ a_base+0(FP), SI
    MOVQ a_len+8(FP), CX
    XORQ AX, AX
    TESTQ CX, CX
    JE done
loop:
    ADDQ (SI), AX
    ADDQ $8, SI
    DECQ CX
    JNZ loop
done:
    MOVQ AX, ret+24(FP)
    RET
""")
        self.serial = 0

    def write(self, relative, text):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def next_json(self, name, value):
        self.serial += 1
        return self.write(f"{self.serial}-{name}.json", json.dumps(value))

    def command(self, argv, *, cwd=None, settings=None):
        env = {**os.environ, **BUILD_ENV, "GOTOOLCHAIN": "local", "GOPROXY": "off", "GOSUMDB": "off"}
        env.update(settings or {})
        return subprocess.run(list(map(str, argv)), cwd=cwd or self.root, env=env, text=True,
                              capture_output=True, timeout=120)

    def checked(self, argv, **kwargs):
        result = self.command(argv, **kwargs)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result.stdout

    def cli(self, *args, error=False):
        command = [sys.executable, "-B", SCRIPTS / "plan9_tests.py", *args]
        if error:
            result = self.command(command)
            self.assertNotEqual(result.returncode, 0, result.stdout)
            self.assertTrue(result.stderr or result.stdout)
            return None
        return json.loads(self.checked(command))

    def semantics(self, facts, *, region=None, symbol="Sum"):
        recorded = {key: {"value": value, "evidence": "sum_amd64.s:2 and Go contract"}
                    for key, value in facts.items()}
        return self.next_json("semantics", {
            "schema_version": 1, "function_id": f"amd64:sum_amd64.s:·{symbol}(SB)",
            "source": {"file": self.source.name, "sha256": sha256_file(self.source), "goarch": "amd64"},
            "contract": {"semantic_facts": recorded if region is None else {}},
            "regions": [] if region is None else [
                {"id": region, "reuse": "eligible", "blocks": ["b000"], "semantic_facts": recorded}
            ],
        })

    def select(self, facts, *args, region=None, symbol="Sum"):
        scope = ["--region", region] if region else []
        return self.cli("select", "--semantics", self.semantics(facts, region=region, symbol=symbol), *scope, *args)

    def render(self, selection, bindings, *, root=None, error=False):
        return self.cli("render", "--selection", self.next_json("selected", selection),
                        "--bindings", self.next_json("bindings", bindings), "--work-dir", root or self.root,
                        "--project-root", self.project, error=error)

    def bindings(self, **extra):
        return {"package": "sums", "package_dir": ".", "test_name": "TestPlan9Sum",
                "actual": "actualSum", "reference": "referenceSum",
                "reference_evidence": "An independent Go accumulator retains the low 64 bits.", **extra}

    def test_selects_three_semantic_families_and_rejects_different_arithmetic(self):
        for family, facts in (("bounded-first-difference", PREFIX_FACTS),
                              ("byte-xor", XOR_FACTS), ("u64-sum", SUM_FACTS)):
            with self.subTest(family=family):
                result = self.select(facts, region="body")
                self.assertEqual(result["family"], family)
                self.assertEqual(result["region_id"], "body")
                self.assertTrue(any(case["status"] == "generate" for case in result["cases"]))
                self.assertEqual(len({case["id"] for case in result["cases"]}), len(result["cases"]))
        saturated = self.select({**SUM_FACTS, "result": "saturating"})
        self.assertFalse(any(case["status"] == "generate" for case in saturated["cases"]))

    def test_all_structured_block_families_select_tests_from_their_contracts(self):
        root = SCRIPTS.parent / "assets" / "plan9-arm64"
        entries = read_json(root / "blocks/index.json")["templates"]
        families = {row["region_match"]["family"]: row["region_match"] for row in entries if row.get("region_match")}
        for family, match in sorted(families.items()):
            with self.subTest(family=family):
                contract = match["required"]
                selected = self.select({**contract, "permits_empty": True}, region="body")
                self.assertEqual(selected["family"], match.get("test_family", family))
                generated = [case for case in selected["cases"] if case["status"] == "generate"]
                self.assertTrue(generated)
                if contract.get("access") == "register":
                    self.assertEqual({case["length"] for case in generated}, {1})

    def test_added_suites_reject_conflicting_observable_behavior(self):
        root = SCRIPTS.parent / "assets" / "plan9-arm64"
        entries = read_json(root / "blocks/index.json")["templates"]
        families = {row["region_match"]["family"]: row["region_match"]["required"]
                    for row in entries if row.get("region_match")}
        for family, changed in (
            ("ascii-valid", {"predicate": "printable-ascii"}),
            ("byte-count-equal", {"dependency": "early-exit"}),
            ("byte-find-any2", {"result": "last-match-or-minus-one"}),
            ("f64-add-constant", {"rounding": "exact-nan-payload"}),
            ("u32-indexed-lookup", {"index_type": "signed"}),
            ("u32-indexed-lookup", {"alias": "may-overlap-input"}),
            ("u32-max", {"element_type": "signed"}),
        ):
            with self.subTest(family=family):
                result = self.select({**families[family], **changed, "permits_empty": True})
                self.assertTrue(result["cases"])
                self.assertEqual({case["status"] for case in result["cases"]}, {"inapplicable"})

    def test_legacy_token_cases_require_proved_region_layout_and_wrap(self):
        facts = {"operation": "literal-token", "element_bits": 8, "histogram": "uint32-256",
                 "token_encoding": "verified-literal-tag", "token_space": "at-least-four-bytes",
                 "memory": "ordinary-disjoint", "live_flags": "dead-or-reconstructed"}
        pending = self.select(facts, region="body")
        self.assertEqual([(case["scenario"], case["status"]) for case in pending["cases"]],
                         [("first-literal", "generate"), ("last-literal", "generate"), ("counter-wrap", "pending")])
        proven = {**facts, "counter_overflow": "wrap-u32"}
        self.assertEqual({case["status"] for case in self.select(proven, region="body")["cases"]}, {"generate"})
        self.assertEqual({case["status"] for case in self.select(proven)["cases"]}, {"inapplicable"})

    def test_region_and_function_use_their_own_return_and_alias_contracts(self):
        region = self.select(PREFIX_FACTS, region="body")
        public = self.select({**PREFIX_FACTS, "result": "first-difference-or-minus-one"})
        self.assertEqual(region["family"], public["family"])
        self.assertEqual({case["id"] for case in region["cases"] if case["status"] == "generate"},
                         {case["id"] for case in public["cases"] if case["status"] == "generate"})
        facts = {**XOR_FACTS, "shifted_overlap_guard": True}
        region = self.select(facts, region="body")
        public = self.select(facts)
        self.assertFalse(any(case["scenario"] == "shifted-overlap" and case["status"] == "generate"
                             for case in region["cases"]))
        self.assertTrue(any(case["scenario"] == "shifted-overlap" and case["status"] == "generate"
                            for case in public["cases"]))
        unproved = dict(XOR_FACTS)
        del unproved["alias"]
        cases = self.select(unproved)["cases"]
        self.assertTrue(any(case["scenario"] == "alias-left" and case["status"] == "pending" for case in cases))

    def test_uses_vector_boundaries_without_duplicate_lengths_or_unproved_empty(self):
        facts = dict(SUM_FACTS)
        del facts["permits_empty"]
        result = self.select(facts, "--vl-bytes", 32, "--vl-bytes", 32, "--max-elements", 5)
        lengths = {case["length"] for case in result["cases"] if case["status"] == "generate"}
        self.assertTrue({3, 4, 5} <= lengths, result)
        self.assertTrue(all(case["length"] <= 5 for case in result["cases"]), result)
        self.assertTrue(any(case["length"] == 0 and case["status"] == "pending" for case in result["cases"]), result)
        self.assertEqual(len({case["id"] for case in result["cases"]}), len(result["cases"]))

    def test_selection_obeys_source_length_preconditions(self):
        facts = {**PREFIX_FACTS, "min_elements": 8, "max_elements": 40, "length_multiple": 8}
        result = self.select(facts, "--vl-bytes", 32)
        lengths = {case["length"] for case in result["cases"] if case["status"] == "generate"}
        self.assertTrue(lengths)
        self.assertIn(32, lengths)
        self.assertTrue(all(8 <= length <= 40 and length % 8 == 0 for length in lengths), lengths)
        tighter = self.select(facts, "--vl-bytes", 32, "--max-elements", 7)
        self.assertFalse(any(case["status"] == "generate" for case in tighter["cases"]))

    def existing_test(self):
        return self.write("project/sum_test.go", 'package sums\nimport "testing"\n'
                          'func TestExisting(t *testing.T) { t.Run("empty", func(t *testing.T) {\n'
                          'if Sum(nil) != 0 { t.Fatal("empty sum") }\n}) }\n')

    def reuse(self, existing, cases):
        return self.next_json("reuse", {"tests": [{
            "package": ".", "name": "TestExisting/empty", "case_ids": [case["id"] for case in cases],
            "evidence": "TestExisting checks the chosen entry and expected result.",
            "inputs": [{"path": existing.name, "sha256": sha256_file(existing)}],
        }]})

    def test_mixed_reuse_freezes_existing_fixture_and_generates_only_gaps(self):
        existing = self.existing_test()
        first = self.select(SUM_FACTS)
        zero = next(case for case in first["cases"] if case["length"] == 0 and case["status"] == "generate")
        selection = self.select(SUM_FACTS, "--reuse", self.reuse(existing, [zero]))
        self.assertEqual(next(case["status"] for case in selection["cases"] if case["id"] == zero["id"]), "reuse")
        output = self.render(selection, self.bindings())
        self.assertEqual(output["status"], "rendered")
        self.assertIn("TestExisting/empty", output["differential_tests"])
        self.assertNotIn("TestPlan9Sum/" + zero["id"], output["differential_tests"])
        self.assertIn(existing.name, {item["target"] for item in output["inputs"]})
        self.assertNotIn(existing.name, {item["target"] for item in output["overlays"]})
        self.assertTrue(any(name.startswith("TestPlan9Sum/") for name in output["differential_tests"]))
        existing.write_text("package sums\n", encoding="utf-8")
        fresh = self.root / "stale"
        fresh.mkdir()
        self.render(selection, self.bindings(), root=fresh, error=True)

    def test_all_reused_tests_need_no_generated_file_or_reference_adapter(self):
        existing = self.existing_test()
        first = self.select(SUM_FACTS, "--max-elements", 0)
        legal = [case for case in first["cases"] if case["status"] == "generate"]
        self.assertTrue(legal)
        self.assertTrue(all(case["length"] == 0 for case in legal))
        selection = self.select(SUM_FACTS, "--max-elements", 0, "--reuse", self.reuse(existing, legal))
        output = self.render(selection, {"package_dir": "."})
        self.assertEqual(output["status"], "rendered")
        self.assertEqual(output["differential_tests"], ["TestExisting/empty"])
        self.assertEqual(output["overlays"], [])
        self.assertEqual([item["target"] for item in output["inputs"]], [existing.name])

    def test_reused_subtest_and_generated_parent_cannot_redeclare_go_test(self):
        existing = self.existing_test()
        first = self.select(SUM_FACTS)
        zero = next(case for case in first["cases"] if case["length"] == 0 and case["status"] == "generate")
        selection = self.select(SUM_FACTS, "--reuse", self.reuse(existing, [zero]))
        self.render(selection, self.bindings(test_name="TestExisting"), error=True)

    def test_reuse_of_a_writing_test_requires_independent_storage_evidence(self):
        case = next(row for row in self.select(XOR_FACTS)["cases"] if row["status"] == "generate")
        reuse = self.reuse(self.existing_test(), [case])
        before = self.select(XOR_FACTS, "--reuse", reuse)
        self.assertEqual(next(row["status"] for row in before["cases"] if row["id"] == case["id"]), "generate")
        record = read_json(reuse)
        record["tests"][0]["independent_storage_evidence"] = "sum_test.go:3 allocates each output from the seed"
        after = self.select(XOR_FACTS, "--reuse", self.next_json("independent", record))
        self.assertEqual(next(row["status"] for row in after["cases"] if row["id"] == case["id"]), "reuse")

    def test_handwritten_case_uses_and_authenticates_the_shared_storage_guard(self):
        ws = self.candidate_repo()
        selection = self.select({"operation": "update-cursor", "element_bits": 32, "effects": "writes-state"})
        self.assertEqual(selection["status"], "no_applicable_suite")
        case = {"id": "resume-one", "scenario": "resume", "length": 8, "seed": 10}
        manifest = self.render(selection, self.bindings(writable_cases=[case]))
        record = ref(ws, self.root / manifest["manifest"])
        entry = {"test": "TestPlan9Sum/resume-one", "overlays": manifest["overlays"]}
        self.assertEqual(verify_writable_fixture(ws, record, entry), selection["function_id"])
        for invalid in ({**entry, "test": "TestPlan9Sum"}, {**entry, "overlays": []}):
            with self.assertRaises(verify.WorkspaceError):
                verify_writable_fixture(ws, record, invalid)
        # Even a new digest for an unprotected hand-written replacement cannot satisfy the pilot.
        fake = dict(entry["overlays"][0], source=ref(ws, self.write("other.go", "package sums\n")))
        manifest["overlays"] = [fake]
        forged = ref(ws, self.next_json("forged", manifest))
        with self.assertRaisesRegex(verify.WorkspaceError, "exact generated writable harness"):
            verify_writable_fixture(ws, forged, {**entry, "overlays": [fake]})

    def test_missing_reference_does_not_render_an_assertion(self):
        selection = self.select(SUM_FACTS)
        bindings = self.bindings()
        del bindings["reference_evidence"]
        output = self.render(selection, bindings)
        self.assertEqual(output["status"], "pending")
        self.assertFalse(output.get("overlays"))
        self.assertFalse(output.get("differential_tests"))

    def test_render_preserves_existing_project_target(self):
        selection = self.select(SUM_FACTS)
        output = self.render(selection, self.bindings())
        [overlay] = output["overlays"]
        existing = self.write(Path("project") / overlay["target"], "// Existing test.\n")
        original = existing.read_bytes()
        fresh = self.root / "collision"
        fresh.mkdir()
        self.render(selection, self.bindings(), root=fresh, error=True)
        self.assertEqual(existing.read_bytes(), original)

    def test_render_keeps_identical_test_content_for_identical_bindings(self):
        selection = self.select(SUM_FACTS)
        first = self.root / "render-one"
        second = self.root / "render-two"
        first.mkdir()
        second.mkdir()
        one = self.render(selection, self.bindings(), root=first)
        two = self.render(selection, self.bindings(), root=second)
        repeated = self.render(selection, self.bindings(), root=first)
        self.assertEqual(one, repeated)
        self.assertEqual(one["differential_tests"], two["differential_tests"])
        self.assertEqual(len(one["overlays"]), len(two["overlays"]))
        for expected, actual in zip(one["overlays"], two["overlays"]):
            self.assertEqual(expected["target"], actual["target"])
            self.assertEqual((first / expected["source"]["path"]).read_bytes(),
                             (second / actual["source"]["path"]).read_bytes())

    def test_additional_vl_cases_have_disjoint_test_ids_and_overlay_targets(self):
        original = self.select(SUM_FACTS, "--vl-bytes", 16)
        first = self.render(original, self.bindings())
        delta = self.select(SUM_FACTS, "--vl-bytes", 64, "--append-to", self.root / first["manifest"])
        old_cases = {case["id"] for case in original["cases"] if case["status"] == "generate"}
        new_cases = {case["id"] for case in delta["cases"] if case["status"] == "generate"}
        self.assertTrue(new_cases)
        self.assertTrue(old_cases.isdisjoint(new_cases))
        self.assertTrue({7, 8, 9} <= {case["length"] for case in delta["cases"] if case["status"] == "generate"})

        extra = self.render(delta, self.bindings(test_name="TestPlan9SumVL64"))
        initial_targets = {item["target"] for item in first["inputs"]}
        self.assertTrue(initial_targets.isdisjoint(item["target"] for item in extra["inputs"]))
        self.assertTrue(set(first["differential_tests"]).isdisjoint(extra["differential_tests"]))
        self.assertEqual(len(extra["differential_tests"]), len(new_cases))

    def arm64_test_binary(self, go, source, name):
        binary = self.root / (name + ".arm64.test")
        self.checked([go, "test", "-c", "-o", binary, "."], cwd=source,
                     settings={"GOARCH": "arm64", "GOOS": "linux"})
        self.assertTrue(verify.arm64_binary(binary))
        if sys.platform == "linux" and platform.machine().lower() in ("arm64", "aarch64"):
            return [binary]
        runner = os.environ.get("PLAN9_TEST_QEMU") or shutil.which("qemu-aarch64")
        return [runner, binary] if runner else []

    def test_rendered_scan_and_write_cases_observe_actual_behavior(self):
        go = shutil.which("go")
        if not go:
            self.skipTest("Go toolchain required")
        ws = self.candidate_repo()
        self.write("project/adapters_test.go", """package sums

import "fmt"

func prefixBlock(n int, scenario string, seed int64) interface{} {
    a, b := make([]byte, n), make([]byte, n)
    for i := range a {
        a[i], b[i] = byte(seed + int64(i)), byte(seed + int64(i))
    }
    if scenario == "first-difference" {
        b[0] ^= 1
    } else if scenario == "last-difference" {
        b[n-1] ^= 1
    }
    for i := range a {
        if a[i] != b[i] {
            return i
        }
    }
    return n
}

func prefixPublic(n int, scenario string, seed int64) interface{} {
    index := prefixBlock(n, scenario, seed).(int)
    if index == n {
        return -1
    }
    return index
}

func prefixBlockOracle(n int, scenario string, seed int64) interface{} {
    switch scenario {
    case "first-difference":
        return 0
    case "last-difference":
        return n - 1
    }
    return n
}

func prefixPublicOracle(n int, scenario string, seed int64) interface{} {
    if scenario == "empty" || scenario == "all-equal" {
        return -1
    }
    return prefixBlockOracle(n, scenario, seed)
}

type xorObservation struct {
    Left, Right, Output []byte
}

func xorCase(n int, scenario string, seed int64) (xorObservation, []byte, []byte, []byte) {
    left, right, output := make([]byte, n+3), make([]byte, n+3), make([]byte, n+3)
    for i := range left {
        left[i], right[i], output[i] = byte(seed+int64(i)), byte(i*3), 0xA5
    }
    dst := output[1 : n+1]
    switch scenario {
    case "alias-left":
        dst = left[1 : n+1]
    case "alias-right":
        dst = right[1 : n+1]
    case "shifted-overlap":
        dst = left[2 : n+2]
    }
    return xorObservation{left, right, output}, dst, left[1 : n+1], right[1 : n+1]
}

func actualXor(n int, scenario string, seed int64) (func() interface{}, []interface{}) {
    saved, dst, a, b := xorCase(n, scenario, seed)
    return func() interface{} {
        for i := len(dst) - 1; i >= 0; i-- {
            dst[i] = a[i] ^ b[i]
        }
        if scenario == "disjoint" && len(dst) == 1 {
            fmt.Println(`PLAN9_FIRST_ENTRY {"entry":"Xor","implementation":"xorCore","candidate_calls":1,"checked_cases":1}`)
        }
        return saved
    }, []interface{}{saved.Left, saved.Right, saved.Output}
}

func referenceXor(n int, scenario string, seed int64) (func() interface{}, []interface{}) {
    saved, dst, a, b := xorCase(n, scenario, seed)
    return func() interface{} {
        a = append([]byte(nil), a...)
        b = append([]byte(nil), b...)
        for i := range dst {
            dst[i] = a[i] ^ b[i]
        }
        return saved
    }, []interface{}{saved.Left, saved.Right, saved.Output}
}
""")
        cases = (
            (self.select(PREFIX_FACTS, region="core", symbol="Prefix"), "TestPrefixBlock", "prefixBlock", "prefixBlockOracle"),
            (self.select({**PREFIX_FACTS, "result": "first-difference-or-minus-one"}, symbol="Prefix"),
             "TestPrefixPublic", "prefixPublic", "prefixPublicOracle"),
            (self.select({**XOR_FACTS, "shifted_overlap_guard": True}, symbol="Xor"),
             "TestXor", "actualXor", "referenceXor"),
            (self.select(PREFIX_FACTS, symbol="Wrong"), "TestWrongPrefix", "prefixPublic", "prefixBlockOracle"),
        )
        successful = []
        for selection, name, actual, reference in cases:
            rendered = self.render(selection, self.bindings(test_name=name, actual=actual, reference=reference))
            self.assertEqual(rendered["status"], "rendered")
            verify.add_overlays(ws, self.project, {"overlays": rendered["overlays"]})
            if name != "TestWrongPrefix":
                successful.extend(rendered["differential_tests"])
        runtime = self.arm64_test_binary(go, self.project, "semantic-behavior")
        if runtime:
            command = [go, "tool", "test2json", "-p", "example.test/sums", *runtime, "-test.v"]
            output = self.checked([*command, "-test.run=^(TestPrefixBlock|TestPrefixPublic|TestXor)$"], cwd=self.project)
            log = self.write("semantic-behavior.log", output)
            tests, passed = verify.test_results(log, successful)
            self.assertTrue(passed, tests)
            from plan9_first_entry import observed
            event = observed(log, {"test": "TestXor/xor-disjoint-n1", "symbol": "Xor",
                                   "implementation": {"symbol": "xorCore"}, "writable_fixture": True})
            self.assertEqual(event["checked_cases"], 1)
            missing, passed = verify.test_results(log, ["TestWrongPrefix/prefix-empty-n0"])
            self.assertFalse(passed)
            self.assertEqual(missing, {"TestWrongPrefix/prefix-empty-n0": "missing"})
            wrong = self.command([*command, "-test.run=^TestWrongPrefix$/^prefix-empty-n0$"], cwd=self.project)
            self.assertNotEqual(wrong.returncode, 0, wrong.stdout + wrong.stderr)
            self.assertIn("scenario=empty length=0 seed=1", wrong.stdout)

    def test_writable_adapters_reject_shared_capacity_before_either_side_runs(self):
        go = shutil.which("go")
        if not go:
            self.skipTest("Go toolchain required")
        selection = self.select(XOR_FACTS, "--max-elements", 1)
        fixtures = self.root / "harness"
        self.write("harness/go.mod", "module harness\n\ngo 1.16\n")
        self.write("harness/adapters_test.go", """package sums
import "os"

var arena [5]uint32

func prepare(storage []uint32, value uint32) (func() interface{}, []interface{}) {
    if os.Getenv("PLAN9_FIXTURE_INITIAL") == "different" {
        return func() interface{} { panic("ran before checking initial state") }, []interface{}{[]uint32{value}}
    }
    if scope := os.Getenv("PLAN9_FIXTURE_TAIL"); scope != "" {
        buf := make([]byte, 8)
        visible := buf
        if scope == "private" { visible = buf[:3] }
        return func() interface{} {
            copy(buf, "abc")
            if value != 37 { copy(buf[3:], "xxxxx") }
            return buf[:3]
        }, []interface{}{visible}
    }
    return func() interface{} {
        if os.Getenv("PLAN9_FIXTURE_SHARE") == "yes" { panic("ran after a shared setup") }
        return append(storage, value)
    }, []interface{}{storage, storage[:0]}
}

func oracle(int, string, int64) (func() interface{}, []interface{}) {
    return prepare(arena[1:1:4], 37)
}
func actual(int, string, int64) (func() interface{}, []interface{}) {
    if os.Getenv("PLAN9_FIXTURE_SHARE") == "yes" { return prepare(arena[2:2:5], 37) }
    var value uint32 = 37
    if os.Getenv("PLAN9_FIXTURE_WRONG") == "yes" { value++ }
    return prepare(make([]uint32, 0, 3), value)
}
""")
        binding = self.bindings(test_name="TestWriter", reference="oracle", actual="actual")
        self.render(selection, {**binding, "writable_slices": False}, error=True)
        output = self.render(selection, binding)
        self.assertTrue(output["writable_slices"])
        overlay, = output["overlays"]
        # Only the harness needs exercising. Its storage checks also run on the build host.
        shutil.copyfile(self.root / overlay["source"]["path"], fixtures / "writer_test.go")
        command = [go, "test", "-count=1", "-run", "^TestWriter$/^xor-disjoint-n1$"]
        self.checked(command, cwd=fixtures, settings={"PLAN9_FIXTURE_SHARE": "no", "PLAN9_FIXTURE_WRONG": "no"})
        for settings, message in (({"PLAN9_FIXTURE_SHARE": "yes"}, "share writable backing storage"),
                                  ({"PLAN9_FIXTURE_INITIAL": "different", "PLAN9_FIXTURE_WRONG": "yes"}, "before call"),
                                  ({"PLAN9_FIXTURE_SHARE": "no", "PLAN9_FIXTURE_WRONG": "yes"}, "scenario=disjoint")):
            failed = self.command(command, cwd=fixtures, settings=settings)
            self.assertNotEqual(failed.returncode, 0, failed.stdout + failed.stderr)
            self.assertIn(message, failed.stdout)
        env = {"PLAN9_FIXTURE_SHARE": "no", "PLAN9_FIXTURE_WRONG": "yes"}
        failed = self.command(command, cwd=fixtures, settings={**env, "PLAN9_FIXTURE_TAIL": "visible"})
        self.assertNotEqual(failed.returncode, 0, failed.stdout + failed.stderr)
        self.assertIn("visible element 3 differs", failed.stdout)
        self.checked(command, cwd=fixtures, settings={**env, "PLAN9_FIXTURE_TAIL": "private"})

    def test_first_entry_with_only_a_map_or_pointer_checks_real_state(self):
        from plan9_first_entry import observed

        go = shutil.which("go")
        if not go:
            self.skipTest("Go toolchain required")
        ws = self.candidate_repo()
        selection = self.select({"operation": "update-state", "element_bits": 64, "effects": "writes-state"})
        kinds = ("map", "pointer", "nested")
        cases = [{"id": kind, "scenario": kind, "length": 1, "seed": 0} for kind in kinds]
        manifest = self.render(selection, self.bindings(writable_cases=cases, writable_state=True))
        record = ref(ws, self.root / manifest["manifest"])
        fixtures = self.root / "harness"
        self.write("harness/go.mod", "module harness\n\ngo 1.16\n")
        self.write("harness/adapters_test.go", """package sums
import ("fmt"; "os")

type state struct { Count *int; Next *state }
var commonMap = map[string]int{}
var commonInt int

func prepare(candidate bool, kind string) (func() interface{}, []interface{}) {
    delta := 1
    if candidate && os.Getenv("MODE") == "wrong" { delta++ }
    m, p := map[string]int{}, new(int)
    shared := os.Getenv("MODE") == "shared"
    if shared { m, p = commonMap, &commonInt }
    var root interface{}
    switch kind {
    case "map": root = m
    case "pointer": root = p
    case "nested":
        node := &state{Count:p}
        node.Next = node
        root = map[string]*state{"node": node}
    }
    return func() interface{} {
        if shared { panic("ran with aliased inputs") }
        if kind == "map" { m["key"] += delta } else { *p += delta }
        if candidate {
            fmt.Println(`PLAN9_FIRST_ENTRY {"entry":"Update","implementation":"updateCore","candidate_calls":1,"checked_cases":1}`)
        }
        return true // The observable difference is entirely in the registered writable state.
    }, []interface{}{root}
}
func actualSum(n int, kind string, seed int64) (func() interface{}, []interface{}) { return prepare(true,kind) }
func referenceSum(n int, kind string, seed int64) (func() interface{}, []interface{}) { return prepare(false,kind) }
""")
        overlay, = manifest["overlays"]
        shutil.copyfile(self.root / overlay["source"]["path"], fixtures / "state_test.go")
        binary = fixtures / "state.test"
        self.checked([go, "test", "-c", "-o", binary], cwd=fixtures)
        for kind in kinds:
            name = f"TestPlan9Sum/{kind}"
            entry = {"test": name, "overlays": [overlay], "symbol": "Update",
                     "implementation": {"symbol": "updateCore"}, "writable_fixture": record}
            self.assertEqual(verify_writable_fixture(ws, record, entry), selection["function_id"])
            command = [binary, "-test.v", f"-test.run=^TestPlan9Sum$/^{kind}$"]
            log = self.checked([go, "tool", "test2json", "-p", "harness", *command], cwd=fixtures,
                               settings={"MODE": "ok"})
            self.assertEqual(observed(self.write(f"state-{kind}.log", log), entry)["checked_cases"], 1)
            for mode, message in (("shared", "share writable backing storage"), ("wrong", "after call")):
                with self.subTest(kind=kind, mode=mode):
                    failed = self.command(command, cwd=fixtures, settings={"MODE": mode})
                    self.assertNotEqual(failed.returncode, 0)
                    self.assertIn(message, failed.stdout)
                    self.assertNotIn("PLAN9_WRITABLE_OK", failed.stdout)

    def test_archived_slice_fixture_uses_its_original_harness(self):
        from plan9_tests import digest, json_bytes, load_assets

        ws = self.candidate_repo()
        catalog, current, _ = load_assets()
        legacy = {k: v for k, v in current.items() if k != "writable_states.go.tmpl"}
        legacy_sha = digest(json_bytes({"cases": catalog, "templates": legacy}))
        selection = {**self.select(XOR_FACTS, "--max-elements", 1), "assets_sha256": legacy_sha}
        manifest = self.render(selection, self.bindings())
        record = ref(ws, self.root / manifest["manifest"])
        entry = {"test": manifest["differential_tests"][0], "overlays": manifest["overlays"]}
        self.assertEqual(verify_writable_fixture(ws, record, entry), selection["function_id"])
        appended = self.select(XOR_FACTS, "--max-elements", 1, "--append-to", self.root / manifest["manifest"])
        self.assertNotEqual(appended["assets_sha256"], legacy_sha)
        self.assertEqual(appended["prior_case_ids"], [])

    def candidate_repo(self):
        self.checked(["git", "init", "-q", self.project])
        ws = Workspace(self.root, self.project)
        ws.git("config", "core.autocrlf", "false")
        ws.git("config", "user.name", "Plan 9 test")
        ws.git("config", "user.email", "plan9@example.invalid")
        self.write("project/go.mod", "module example.test/sums\n\ngo 1.16\n")
        self.write("project/doc.go", "package sums\n")
        self.write("project/sum_amd64.go", "package sums\nfunc Sum(a []uint64) uint64\n")
        ws.git("add", "-A")
        ws.git("commit", "-qm", "base")
        return ws

    def composition_args(self):
        self.write("inputs/sum.s", '#include "textflag.h"\nTEXT ·{{FUNCTION}}(SB), NOSPLIT, $0-32\n'
                   '\tMOVD a_base+0(FP), R0\n\tMOVD a_len+8(FP), R1\n'
                   '// BLOCK: sum\n\tMOVD R2, ret+24(FP)\n\tRET\n')
        self.write("inputs/sum.go", "package {{PACKAGE}}\nfunc {{FUNCTION}}(a []uint64) uint64\n")
        contract = read_json(SCRIPTS.parent / "assets/plan9-arm64/blocks/index.json")
        block = next(entry for entry in contract["templates"] if entry["id"] == "u64-sum-scalar")
        recipe = self.write("inputs/compose.json", json.dumps({
            "schema_version": 1, "route": "plan9", "asm_source": "sum.s", "go_source": "sum.go",
            "blocks": [{"id": "sum", "template_id": block["id"],
                        "bindings": {"a": "R0", "n": "R1", "sum": "R2", "index": "R3", "value": "R4", "label": "sum"},
                        "conditions_checked": {name: "Validated modulo uint64 sums and bounds in fixture."
                                               for name in block["conditions"]},
                        "live_registers": [], "live_flags": False}],
        }))
        return ["--recipe", str(recipe)]

    def build_candidate(self, ws, mode, extra, go, base, test_output):
        base_tree = ws.commit_tree(base)
        ws.git("read-tree", "--reset", "-u", base_tree)
        destination = self.root / (mode + "-emitted")
        arguments = [*extra, "--phase", "4", "--package", "sums", "--function", "Sum"]
        script = "plan9_templates.py" if mode == "instantiate" else "plan9_blocks.py"
        self.checked([sys.executable, "-B", SCRIPTS / script, mode, *arguments, "--go", go,
                      "--build-cwd", self.project, "--output", destination], cwd=self.project)
        [manifest] = destination.glob("*_plan9_manifest.json")
        for name in read_json(manifest)["outputs"]:
            shutil.copyfile(destination / name, self.project / name)
        ws.git("add", "-A")
        if mode == "compose":
            arguments[1] = "inputs/compose.json"
        spec = self.root / (mode + "-record.json")
        write_json(spec, {
            "schema_version": 1, "candidate_id": mode, "revision": 1, "parent_revision": None,
            "source_file": self.source.name, "symbol": "Sum", "base_commit": base,
            "parent_tree": base_tree, "result_tree": ws.index_tree(self.project), "mode": mode,
            "go": go, "generator": {"manifest": ws.relative(manifest), "arguments": arguments},
            "differential_tests": test_output["differential_tests"], "inputs": test_output["inputs"],
            "build_env": BUILD_ENV,
        })
        replay.record(ws, spec)
        recipe = self.root / "reports/plan9-candidates" / mode / "1/replay.json"
        reproduced = replay.replay(ws, recipe, mode + "-replayed")
        return Path(reproduced["source"]), read_json(recipe)

    def test_same_generated_fixture_validates_whole_and_composed_candidates(self):
        executable = shutil.which("go")
        if not executable:
            self.skipTest("Go toolchain required")
        go = str(Path(executable).resolve())
        ws = self.candidate_repo()
        base = ws.git("rev-parse", "HEAD")
        helper = self.write("inputs/sum_fixture_test.go", """package sums

func sumInputs(n int, scenario string, seed int64) []uint64 {
    data := make([]uint64, n)
    switch scenario {
    case "wrap":
        data[0], data[n-1] = ^uint64(0), 7
    case "extrema":
        data[n-1] = ^uint64(0)
    default:
        for i := range data {
            data[i] = uint64(seed) + uint64(i)
        }
    }
    return data
}

func actualSum(n int, scenario string, seed int64) interface{} {
    return Sum(sumInputs(n, scenario, seed))
}

func referenceSum(n int, scenario string, seed int64) interface{} {
    var result uint64
    for _, item := range sumInputs(n, scenario, seed) {
        result += item
    }
    return result
}

var benchmarkSumResult uint64

func prepareSumBenchmark(n int, seed int64) (func(), func()) {
    data := sumInputs(n, "values", seed)
    return func() { benchmarkSumResult = Sum(data) }, nil
}
""")
        selection = self.select(SUM_FACTS, "--vl-bytes", 32)
        bindings = self.bindings(
            adapters=[{"path": ws.relative(helper), "target": helper.name}],
            benchmark={"name": "BenchmarkPlan9Sum", "prepare": "prepareSumBenchmark",
                       "workloads": [{"id": "short", "length": 8, "seed": 1}]},
        )
        rendered = self.render(selection, bindings)
        self.assertEqual(rendered["status"], "rendered")
        self.assertTrue(rendered["differential_tests"])
        self.assertIn(helper.name, {overlay["target"] for overlay in rendered["overlays"]})

        for mode, arguments in (("instantiate", ["words-sum-u64-scalar"]), ("compose", self.composition_args())):
            with self.subTest(mode=mode):
                source, receipt = self.build_candidate(ws, mode, arguments, go, base, rendered)
                archived_inputs = {item["target"]: item["archived"] for item in receipt["validation_inputs"]}
                # Use frozen bytes for the exact same overlays that a delivery check receives.
                overlays = [{"target": item["target"], "source": archived_inputs[item["target"]]}
                            for item in rendered["overlays"]]
                verify.add_overlays(ws, source, {"overlays": overlays})
                verify.verify_inputs(ws, source, {"candidates": [receipt], "required_checks": []},
                                     {"overlays": overlays, "checks": {}})
                runtime = self.arm64_test_binary(go, source, mode)
                if runtime:
                    command = [go, "tool", "test2json", "-p", "example.test/sums", *runtime, "-test.v"]
                    output = self.checked(command, cwd=source)
                    log = self.write(mode + "-test.log", output)
                    tests, passed = verify.test_results(log, rendered["differential_tests"])
                    self.assertTrue(passed, tests)
                    benchmark = self.checked([*runtime, "-test.run=^$", "-test.bench=^BenchmarkPlan9Sum$",
                                              "-test.benchtime=1x"], cwd=source)
                    self.assertIn("BenchmarkPlan9Sum/short", benchmark)


if __name__ == "__main__":
    unittest.main()
