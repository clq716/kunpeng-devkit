"""Offline regression tests for CFG-scoped Plan 9 block matching."""

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


BLOCKS = Path(__file__).resolve().parents[1] / "plan9_blocks.py"

PREFIX_FACTS = {"operation": "first-difference", "dependency": "early-exit", "element_bits": 8,
                "access": "contiguous", "bounds": "bounded", "result": "first-difference-or-length",
                "effects": "read-only"}
XOR_FACTS = {"operation": "xor", "dependency": "independent", "element_bits": 8,
             "access": "contiguous", "bounds": "bounded", "result": "store-each-element",
             "alias": "exact-or-disjoint", "effects": "output-only"}
SUM_FACTS = {"operation": "sum", "dependency": "associative-reduction", "element_bits": 64,
             "access": "contiguous", "bounds": "bounded", "result": "sum-mod-2^64", "effects": "read-only"}


def write_json(path, value):
    path.write_text(json.dumps(value), encoding="utf-8")
    return path


class AssemblyFixture:
    """Write Plan 9 source and the corresponding subset of extractor output."""

    def __init__(self, project, file):
        self.project = project
        self.file = file
        self.lines = ['#include "textflag.h"']
        self.functions = []

    def add_function(self, symbol, size, body, *, frame=0):
        self.lines.append(f"TEXT {symbol}, NOSPLIT, ${frame}-{size}")
        text_line = len(self.lines)
        blocks = []
        for index, (label, statements) in enumerate(body):
            start = len(self.lines) + 1
            if label:
                self.lines.append(f"{label}:")
            instructions = []
            for statement in statements.split("; "):
                op, _, operands = statement.partition(" ")
                self.lines.append("\t" + statement)
                instructions.append({"line": len(self.lines), "op": op, "text": statement,
                                     "args": operands.split(", ") if operands else []})
            blocks.append({"id": f"b{index:03d}", "start_line": start, "end_line": len(self.lines),
                           "labels": [label] if label else [], "instructions": instructions})

        labels = {label: block for block in blocks for label in block["labels"]}
        edges = []
        for index, block in enumerate(blocks):
            last = block["instructions"][-1]
            op = last["op"]
            base = {"from": block["id"], "line": last["line"], "to": ""}
            if op == "RET":
                edges.append({**base, "kind": "return", "opcode": op})
                continue
            if op in ("JMP", "CALL", "JE", "JGE", "JLT", "JNE"):
                target = last["args"][0]
                branch = {**base, "kind": {"JMP": "jump", "CALL": "call"}.get(op, "taken"),
                          "opcode": op, "target": target, "target_kind": "symbol"}
                if target in labels:
                    branch.update(to=labels[target]["id"], target_kind="local-label",
                                  target_line=labels[target]["start_line"])
                else:
                    branch["target"] = target.replace("<>", " < >").replace("(SB)", " ( SB )")
                edges.append(branch)
                if op == "JMP":
                    continue
            successor = blocks[index + 1]
            edges.append({**base, "to": successor["id"], "kind": "fallthrough" if op.startswith("J") else "next",
                          "target_line": successor["instructions"][0]["line"]})

        function = {"id": f"amd64:{self.file}:{symbol}", "name": symbol.removeprefix("·").split("<")[0].split("(")[0],
                    "file": self.file, "goarch": "amd64", "line": text_line, "entry": blocks[0]["id"],
                    "blocks": blocks, "edges": edges}
        self.functions.append(function)
        return function

    def write(self):
        path = self.project / self.file
        path.parent.mkdir(parents=True, exist_ok=True)
        source = "\n".join(self.lines) + "\n"
        path.write_text(source, encoding="utf-8")
        digest = hashlib.sha256(source.encode("utf-8")).hexdigest()
        return {"module": f"example.test/{self.project.name}", "goos": "linux", "goarch": "amd64",
                "status": "complete", "files": [self.file], "source_sha256": {self.file: digest},
                "functions": self.functions, "diagnostics": []}


def prefix_body(pointer, *, one_based=False, dead=False):
    if pointer:
        scan = (("scan", "MOVBLZX (SI), BX; CMPB BL, (DI); JNE done"),
                ("advance", "INCQ SI; INCQ DI; INCQ CX; CMPQ CX, DX; JLT scan"))
        body = ((None, "MOVQ a+0(FP), SI; MOVQ b+8(FP), DI; MOVQ n+16(FP), DX; XORQ CX, CX; TESTQ DX, DX; JE done"), *scan)
    else:
        body = ((None, "MOVQ a+0(FP), SI; MOVQ b+8(FP), DI; MOVQ n+16(FP), DX; XORQ CX, CX"),
                ("check", "CMPQ CX, DX; JGE done"),
                ("scan", "MOVBLZX (SI)(CX*1), AX; CMPB AL, (DI)(CX*1); JNE done"),
                ("advance", "INCQ CX; JMP check"))
    epilogue = ("INCQ CX; " if one_based else "") + "MOVQ CX, ret+24(FP); RET"
    return body + (("done", epilogue),) + ((("unused", "RET"),) if dead else ())


def xor_body(pointer, *, shifted=False):
    setup = "MOVQ a+0(FP), SI; MOVQ b+8(FP), DI; MOVQ dst+16(FP), R8; MOVQ n+24(FP), DX; XORQ CX, CX"
    if pointer:
        destination = "1(SI)" if shifted else "(SI)"
        loop = f"MOVBLZX (SI), AX; XORB (DI), AL; MOVB AL, {destination}; INCQ SI; INCQ DI; INCQ CX; JMP check"
    else:
        destination = "1(SI)(CX*1)" if shifted else "(R8)(CX*1)"
        loop = f"MOVBLZX (SI)(CX*1), AX; XORB (DI)(CX*1), AL; MOVB AL, {destination}; INCQ CX; JMP check"
    return ((None, setup), ("check", "CMPQ CX, DX; JGE done"), ("apply", loop), ("done", "RET"))


def sum_body(pointer, *, truncate=False):
    setup = "MOVQ a+0(FP), SI; MOVQ n+8(FP), DX; XORQ AX, AX; XORQ CX, CX"
    body = ("MOVQ (SI), BX; ADDQ BX, AX; ADDQ $8, SI" if pointer else "ADDQ (SI)(CX*8), AX")
    epilogue = ("ANDQ $65535, AX; " if truncate else "") + "MOVQ AX, ret+16(FP); RET"
    return ((None, setup), ("check", "CMPQ CX, DX; JGE done"),
            ("accumulate", body + "; INCQ CX; JMP check"), ("done", epilogue))


def region_document(cfg, function, facts, *, regions=None):
    region = {"id": "loop", "blocks": [block["id"] for block in function["blocks"]], "reuse": "eligible",
              "semantic_facts": {key: {"value": value, "evidence": f"{function['file']}:{function['line']} model review"}
                                 for key, value in facts.items()}}
    return {"schema_version": 1, "function_id": function["id"],
            "source": {"file": function["file"], "sha256": cfg["source_sha256"][function["file"]],
                       "goarch": function["goarch"]}, "regions": regions if regions is not None else [region]}


class Plan9RegionTest(unittest.TestCase):
    def setUp(self):
        workspace = tempfile.TemporaryDirectory(prefix="plan9 region test ")
        self.addCleanup(workspace.cleanup)
        self.root = Path(workspace.name)

    def run_blocks(self, command, cfg, function, *arguments, error=None):
        result = subprocess.run([sys.executable, "-B", str(BLOCKS), command, "--cfg", str(cfg),
                                 "--function", function["id"], *map(str, arguments)],
                                cwd=self.root, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 2 if error else 0, result.stderr or result.stdout)
        if error:
            self.assertIn(error, json.loads(result.stderr)["message"])
            return None
        return json.loads(result.stdout)

    def make_project(self, name, body, size, facts, symbol="·Kernel(SB)"):
        fixture = AssemblyFixture(self.root / name, "internal/kernel_amd64.s")
        function = fixture.add_function(symbol, size, body)
        cfg = fixture.write()
        document = region_document(cfg, function, facts)
        return write_json(self.root / f"{name}.cfg.json", cfg), function, document

    def match(self, cfg, function, document, *arguments):
        regions = write_json(self.root / "regions.json", document)
        return self.run_blocks("match", cfg, function, "--regions", regions, *arguments)

    def test_cross_project_shapes_match_and_explicit_contradictions_do_not(self):
        families = (("bounded-first-difference", PREFIX_FACTS, 32, prefix_body, "one_based",
                     {"result": "offset-plus-one"}, "prefix"),
                    ("byte-xor", XOR_FACTS, 32, xor_body, "shifted",
                     {"alias": "partial-overlap", "dependency": "loop-carried"}, "byte-xor"),
                    ("u64-sum", SUM_FACTS, 24, sum_body, "truncate", {"result": "sum-mod-2^16"}, "u64-sum"))
        for family, facts, size, body, option, mismatch, template in families:
            for pointer in (False, True):
                form = "pointer" if pointer else "indexed"
                for negative in (False, True):
                    with self.subTest(family=family, form=form, negative=negative):
                        name = f"{family}-{form}-{'negative' if negative else 'positive'}"
                        cfg, function, region = self.make_project(name, body(pointer, **{option: negative}), size,
                                                                  facts | (mismatch if negative else {}))
                        result = self.match(cfg, function, region, "--features", "asimd", "sve", "--go-version", "1.24.6")
                        record, = result["regions"]
                        self.assertEqual(record["status"], "unmatched" if negative else "matched", record)
                        candidate = next(item for item in record["families"] if item["family"] == family)
                        self.assertEqual(result["summary"]["reusable_regions"], 1)
                        self.assertEqual(result["summary"]["matched_regions"], 0 if negative else 1)
                        self.assertEqual(result["summary"]["match_rate"], 0 if negative else 1)
                        if negative:
                            self.assertTrue(candidate["mismatches"], candidate)
                            self.assertFalse(any(v["status"] == "candidate" for v in candidate["variants"]))
                        else:
                            self.assertEqual({v["template_id"] for v in candidate["variants"] if v["status"] == "candidate"},
                                             {f"{template}-{isa}" for isa in ("scalar", "neon", "sve")})

    def test_packed_writer_only_widens_for_discardable_tail(self):
        facts = {"operation": "commit-packed-bits", "element_bits": 64, "bit_order": "lsb-first",
                 "output_order": "little-endian", "commit_policy": "all-whole-bytes",
                 "result": "committed-bytes-and-residual"}
        body = ((None, "MOVQ dst+0(FP), DI; MOVQ word+8(FP), AX; MOVB AL, (DI); RET"),)
        for tail, eligible in ((None, {"bitbuf-commit-le-exact"}), ("caller-visible", {"bitbuf-commit-le-exact"}),
                               ("private-discardable", {"bitbuf-commit-le-exact", "bitbuf-commit-le64"})):
            with self.subTest(tail=tail):
                reviewed = {**facts, "trailing_writes": tail} if tail else facts
                cfg, function, document = self.make_project("writer-" + str(tail), body, 16, reviewed)
                match = self.match(cfg, function, document, "--go-version", "1.16.15")
                region, = match["regions"]
                self.assertEqual({variant["template_id"] for family in region["families"]
                                  for variant in family["variants"] if variant["status"] == "candidate"}, eligible)

    def test_unknown_features_keep_vector_variants_pending(self):
        cfg, function, region = self.make_project("unknown-target", prefix_body(False), 32, PREFIX_FACTS)
        result = self.match(cfg, function, region, "--go-version", "1.24.6")
        record, = result["regions"]
        self.assertEqual(record["status"], "matched")
        prefix = next(item for item in record["families"] if item["family"] == "bounded-first-difference")
        self.assertEqual({v["template_id"]: v["status"] for v in prefix["variants"]},
                         {"prefix-scalar": "candidate", "prefix-neon": "pending", "prefix-sve": "pending"})

        result = self.match(cfg, function, region, "--features", "asimd", "--go-version", "1.24.6")
        prefix = next(item for item in result["regions"][0]["families"] if item["family"] == "bounded-first-difference")
        self.assertEqual({v["template_id"]: v["status"] for v in prefix["variants"]},
                         {"prefix-scalar": "candidate", "prefix-neon": "candidate", "prefix-sve": "inapplicable"})

    def test_missing_alias_fact_keeps_source_match_pending(self):
        cfg, function, document = self.make_project("unknown-alias", xor_body(False), 32, XOR_FACTS)
        del document["regions"][0]["semantic_facts"]["alias"]
        result = self.match(cfg, function, document, "--features", "asimd", "sve", "--go-version", "1.24.6")
        record, = result["regions"]
        xor, = record["families"]
        self.assertEqual((record["status"], xor["family"], xor["missing"]), ("pending", "byte-xor", ["alias"]))
        self.assertTrue(xor["variants"])
        self.assertTrue(all(v["status"] == "pending" for v in xor["variants"]))

    def test_region_identity_must_match_cfg_fingerprint(self):
        cfg, function, document = self.make_project("changed-source", prefix_body(False), 32, PREFIX_FACTS)
        document["source"]["sha256"] = "0" * 64
        regions = write_json(self.root / "stale.json", document)
        self.run_blocks("match", cfg, function, "--regions", regions, error="source identity differs from CFG")

    def test_candidate_requires_reviewed_match_and_confirmed_sve(self):
        cfg, function, document = self.make_project("candidate", prefix_body(False), 32, PREFIX_FACTS)
        output = self.root / "candidate-output"
        region = document["regions"][0]
        for reuse, feature, code in (("pending", "sve", "region_not_matched"),
                                     ("eligible", "asimd", "sve_kernel_not_matched")):
            with self.subTest(reuse=reuse, feature=feature):
                region["reuse"] = reuse
                record = write_json(self.root / "candidate-region.json", document)
                result = subprocess.run(
                    [sys.executable, "-B", str(BLOCKS), "candidate", "--cfg", str(cfg),
                     "--source-function", function["id"], "--regions", str(record), "--region", "loop",
                     "--function", "scanCandidate", "--package", "kernels", "--output", str(output),
                     "--phase", "4", "--go-version", "1.16.15", "--feature", feature],
                    cwd=self.root, capture_output=True, text=True, timeout=30)
                self.assertEqual(result.returncode, 2, result.stderr or result.stdout)
                self.assertEqual(json.loads(result.stderr)["code"], code)
                self.assertFalse(output.exists())

    def test_candidate_assembles_with_the_locked_package_parameters(self):
        go, clang = shutil.which("go"), shutil.which("clang")
        if not go or not clang:
            self.skipTest("Go toolchain and clang are required for the SVE assembly integration check")
        cfg, function, document = self.make_project("candidate", prefix_body(False), 32, PREFIX_FACTS)
        record = write_json(self.root / "candidate-region.json", document)
        decisions = write_json(self.root / "decisions.json", {
            "stage": 3, "word": {"allowed": True, "scopes": ["fixture:prefix"]},
        })
        package = self.root / "target-package"
        output = self.root / "candidate-output"
        package.mkdir()
        env = {**os.environ, "GOTOOLCHAIN": "local", "GOENV": "off", "GOFLAGS": "", "GOWORK": "off"}
        version = subprocess.check_output([go, "version"], env=env, cwd=package, text=True).split()[2]
        command = [sys.executable, "-B", str(BLOCKS), "candidate", "--cfg", str(cfg), "--source-function",
                   function["id"], "--regions", str(record), "--region", "loop", "--function", "scanCandidate",
                   "--package", "kernels", "--output", str(output), "--phase", "4", "--go-version", version,
                   "--go", go, "--build-cwd", str(package), "--asmflag=-D=FIXTURE_CANDIDATE", "--feature=sve",
                   "--encoding=auto", "--decisions", str(decisions), "--scope=fixture:prefix", "--encoder", clang,
                   "--encoder-kind=clang"]
        rejected = subprocess.run([*command, "--template-id=i32-max-sve"], cwd=self.root, env=env,
                                  capture_output=True, text=True, timeout=30)
        self.assertEqual(rejected.returncode, 2, rejected.stderr or rejected.stdout)
        self.assertEqual(json.loads(rejected.stderr)["code"], "sve_kernel_not_matched")
        self.assertFalse(output.exists())

        accepted = subprocess.run([*command, "--template-id=prefix-sve"], cwd=self.root, env=env,
                                  capture_output=True, text=True, timeout=30)
        self.assertEqual(accepted.returncode, 0, accepted.stderr or accepted.stdout)
        manifest = json.loads((output / "scancandidate_plan9_manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["blocks"][0]["template_id"], "prefix-sve")
        self.assertEqual(manifest["validation"]["assembly"], "passed")
        probe = manifest["encoding"]["probe"]
        self.assertEqual(probe["control"]["status"], "passed")
        self.assertEqual(probe["go"], manifest["go"])
        self.assertEqual(probe["go"]["build_cwd"], str(package))
        self.assertEqual(probe["go"]["asmflags"], ["-D=FIXTURE_CANDIDATE"])
        asm = (output / "scancandidate_arm64.s").read_text(encoding="utf-8")
        if manifest["encoding"]["mode"] == "word":
            self.assertEqual(probe["status"], "unsupported")
            self.assertEqual(asm.count("WORD $0x"), len(probe["required_forms"]))
            self.assertEqual(manifest["word_authorization"]["scope"], "fixture:prefix")
        else:
            self.assertEqual(probe["status"], "supported")
            self.assertNotIn("WORD $0x", asm)

    def test_unreachable_blocks_are_not_reusable_or_loop_hints(self):
        cfg, function, document = self.make_project("dead-scan", prefix_body(False, dead=True), 32, PREFIX_FACTS)
        dead = function["blocks"][-1]["id"]
        live, = document["regions"]
        live["blocks"].remove(dead)
        document["regions"].append({**live, "id": "unused", "blocks": [dead]})
        scope = self.run_blocks("scope", cfg, function)
        selected, = scope["functions"]
        self.assertNotIn(dead, selected["reachable_blocks"])
        self.assertTrue(selected["loop_hints"])
        self.assertTrue(all(dead not in hint["blocks"] for hint in selected["loop_hints"]))
        result = self.match(cfg, function, document)
        self.assertEqual({item["region_id"]: item["status"] for item in result["regions"]},
                         {"loop": "matched", "unused": "out_of_scope"})
        self.assertEqual(result["summary"]["reusable_regions"], 1)

    def test_direct_cross_text_only_extends_scope_when_requested(self):
        fixture = AssemblyFixture(self.root / "direct", "internal/entry_amd64.s")
        entry = fixture.add_function("·Entry(SB)", 32, (
            (None, "MOVQ a+0(FP), AX; MOVQ AX, 0(SP); MOVQ b+8(FP), AX; MOVQ AX, 8(SP); "
                   "MOVQ n+16(FP), AX; MOVQ AX, 16(SP); CALL scanHelper<>(SB)"),
            (None, "MOVQ 24(SP), AX; MOVQ AX, ret+24(FP); RET"),
        ), frame=32)
        helper = fixture.add_function("scanHelper<>(SB)", 32, prefix_body(True))
        fixture.add_function("·ColdAlsoHasALoop(SB)", 32, prefix_body(False))
        cfg = fixture.write()
        cfg_path = write_json(self.root / "direct.cfg.json", cfg)
        document = write_json(self.root / "helper.json", region_document(cfg, helper, PREFIX_FACTS))

        normal = self.run_blocks("scope", cfg_path, entry)
        self.assertEqual({item["id"] for item in normal["functions"]}, {entry["id"]})
        self.assertEqual(normal["direct_edges"][0]["unresolved_reason"], "direct-follow-disabled")
        expanded = self.run_blocks("scope", cfg_path, entry, "--follow-direct")
        self.assertEqual({item["id"] for item in expanded["functions"]}, {entry["id"], helper["id"]})
        self.assertEqual(expanded["direct_edges"][0]["to_function"], helper["id"])

        root_record = write_json(self.root / "entry.json", region_document(cfg, entry, {}, regions=[]))
        self.run_blocks("match", cfg_path, entry, "--regions", root_record, "--regions", document,
                        error="outside the selected CFG scope")
        result = self.run_blocks("match", cfg_path, entry, "--follow-direct", "--regions", root_record,
                                 "--regions", document)
        matched, = result["regions"]
        self.assertEqual((matched["function_id"], matched["status"]), (helper["id"], "matched"))


if __name__ == "__main__":
    unittest.main()
