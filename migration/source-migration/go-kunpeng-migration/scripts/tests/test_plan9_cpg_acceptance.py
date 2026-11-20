#!/usr/bin/env python3
"""Exercise real project graphs and candidates on a Kunpeng server.

  python3 test_plan9_cpg_acceptance.py --repos /path/to/repos --work-dir /tmp/new-dir \
      --extractor /path/to/plan9-cfg --encoder /path/to/llvm-mc

A fresh output directory retains graphs, exact bindings, compiler receipts and
the original projects' entry tests and benchmark logs. --generate-only skips
native execution. All edits are made to private copies.
"""

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1]
PIPELINE = SCRIPTS / "plan9_pipeline.py"
FIXTURE = Path(__file__).parent / "fixtures/map_pair_amd64.s"
CFGRUN = SCRIPTS / "plan9-cfg/run.py"


def need(ok, message):
    if not ok:
        raise ValueError(message)


def save(path, value):
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def run(cmd, logfile, cwd=None):
    env = {**os.environ, "GOWORK": "off", "PYTHONDONTWRITEBYTECODE": "1"}
    with logfile.open("w", encoding="utf-8") as output:
        process = subprocess.run(
            [str(w) for w in cmd],
            check=False,
            cwd=cwd,
            env=env,
            stdout=output,
            stderr=subprocess.PIPE,
            text=True,
        )
    if process.stderr:
        logfile.with_suffix(".stderr").write_text(process.stderr, encoding="utf-8")
    need(process.returncode == 0, f"{cmd[0]} failed; inspect {logfile} and stderr: {process.stderr[-900:]}")


def cli(cmd, output, cwd=None):
    run([sys.executable, "-B", *cmd], output, cwd)
    return json.loads(output.read_text(encoding="utf-8"))


def graph_and_matches(args, project, files, label):
    work = args.work_dir / ("graph-" + label)
    work.mkdir()
    invocation = [
        CFGRUN,
        "--extractor",
        args.extractor,
        "--project-root",
        project,
        "--work-dir",
        work,
        "--project-go",
        args.go,
    ]
    for f in files:
        invocation += ["--amd64", f]
    output = cli(invocation, work / "extract.json")
    path = Path(output["cpg"])
    graph = json.loads(path.read_text())
    need(
        all(k in {e["kind"] for e in graph["edges"]} for k in ("contains", "cfg", "reaching_def")),
        "missing CPG relations",
    )
    matches = cli([PIPELINE, "match", "--cpg", path], work / "matches.json")["matches"]
    return work, path, graph, matches


def named(graph, name):
    fs = [f for f in graph["functions"] if f["name"] == name and f["reachable_blocks"]]
    need(len(fs) == 1, "unresolved or duplicate TEXT " + name)
    return fs[0]


def one_match(matches, function, family, scope, coverage_kind=None):
    hits = [
        m
        for m in matches
        if m["function_id"] == function["id"]
        and m["family"] == family
        and m["scope"] == scope
        and (coverage_kind is None or m["coverage"]["kind"] == coverage_kind)
    ]
    need(len(hits) == 1, f"expected one {family} {scope} for {function['id']}, got {len(hits)}")
    hit = hits[0]
    if coverage_kind == "loop-with-tail":
        coverage = hit["coverage"]
        need(bool(coverage["host_exits"]) and bool(coverage["abi_inputs"]), "ABI boundary is missing")
        need(
            not (set(hit["instructions"]) & set(coverage["host_instructions"])),
            "Block claims host ABI instructions",
        )
        need(
            all(t["scope"] == "region" for t in hit["templates"]),
            "Whole-function template offered at a local slot",
        )
        for whole in matches:
            if (
                whole["function_id"] == function["id"]
                and whole["family"] == family
                and whole["scope"] == "function"
            ):
                need(
                    all(t["scope"] == "function" for t in whole["templates"]),
                    "Partial template offered as a complete function",
                )
    return hit


def copy_repo(src, dst):
    shutil.copytree(src, dst, symlinks=True, ignore=shutil.ignore_patterns(".git"))


def write_fixture(project):
    project.mkdir()
    (project / "go.mod").write_text("module cpgacceptance\n\ngo 1.20\n")
    base = FIXTURE.read_text()
    # Prefix plus suffix make the two negative examples actual source functions.
    observe = (
        base.replace("·pair(", "·observed(")
        .replace("$0-40", "$0-48")
        .replace("    JB addloop\n", "    JB addloop\n    MOVSD X0, snapshot+40(FP)\n")
    )
    early = base.replace("·pair(", "·early(").replace(
        "    JB addloop\n", "    JB addloop\n    CMPQ DX, $8\n    JA done\n"
    )

    def body(s):
        return s[s.index("TEXT ") :]

    encoded = """
TEXT ·rawDot(SB),NOSPLIT,$0-0
    LONG $0x5071e2c4
    BYTE $0xc2
    RET
TEXT ·unprovenDot(SB),NOSPLIT,$0-0
    LONG $0x5071e2c4
    BYTE $0x02
    RET
"""
    (project / "map_amd64.s").write_text(base + "\n" + body(observe) + "\n" + body(early) + encoded)
    (project / "map_amd64.go").write_text(
        "package pairtest\nfunc pair(x []float64, a,m float64)\n"
        "func observed(x []float64, a,m float64)(snapshot float64)\n"
        "func early(x []float64, a,m float64)\n"
    )


def proofs_for_prefix(graph, match):
    entry = next(h for h in graph["go_hosts"] if h["name"] == "plan9BoundedPrefix" and h.get("calls"))
    call = next(c for c in entry["calls"] if c["target"] == match["function_id"])
    need(call.get("lexical_guards"), "missing bounded wrapper guard")
    conditions = {
        "both-readable-for-n": "Wrapper checks len(a) <= len(b) before the call.",
        "count-fits-uint32": "Wrapper checks len(a) <= 0xffffffff before the call.",
    }
    return {
        "schema_version": 1,
        "source_sha256": graph["source_sha256"],
        "go_source_sha256": graph["go_source_sha256"],
        "obligations": {
            match["id"]: {
                k: {"nodes": [entry["id"], match["instructions"][0]], "reason": conditions[k]}
                for k in match["requirements"]
            }
        },
    }


def host_files(directory, package, sig, frame, before, after):
    (directory / "candidate.go.in").write_text(
        f"//go:build linux && arm64\n\npackage {package}\n\nfunc plan9Candidate{sig}\n"
    )
    (directory / "candidate.s.in").write_text(
        '//go:build linux && arm64\n\n#include "textflag.h"\n'
        + f"TEXT ·plan9Candidate(SB), NOSPLIT, $0-{frame}\n"
        + before
        + "\n// BLOCK: kernel\n"
        + after
        + "\n"
    )


def generate(args, pkgdir, package, cpg, fn, m, component, work, proofs=None, real_entry=None):
    recipe = {
        "schema_version": 1,
        "entry": real_entry or fn["name"],
        "symbol": "plan9Candidate",
        "package": package,
        "function_id": fn["id"],
        "candidate_id": m["family"] + "-server",
        "reference": "unchanged package scalar implementation",
        "baseline": "same public Go entry with plan9baseline tag",
        "dispatch": "Linux AT_HWCAP.SVE on the executing machine, plus the package's bound check",
        "host_evidence": {
            "signature": "Go package declaration and src ABI0 stack offsets bound in candidate.go.in",
            "bounds": "wrapper passes the source slices and their lengths",
            "effects": "return/independent active span matches the source contract and is checked by the entry tests",
        },
        "features": ["sve"],
        "asm_source": "candidate.s.in",
        "go_source": "candidate.go.in",
        "components": [{"id": "kernel", "match_id": m["id"], **component}],
    }
    path = work / "recipe.json"
    save(path, recipe)
    command = [
        PIPELINE,
        "generate",
        "--cpg",
        cpg,
        "--recipe",
        path,
        "--output",
        work / "emitted",
        "--build-cwd",
        pkgdir,
        "--go",
        args.go,
    ]
    if args.encoder:
        command += ["--encoder", args.encoder]
    if proofs:
        command += ["--proofs", proofs]
    manifest = cli(command, work / "generated.json")
    files = sorted((work / "emitted").glob("*_arm64.*"))
    need(files and any(p.suffix == ".s" for p in files), "generator returned no assembly file")
    asm = next(p for p in files if p.suffix == ".s").read_text()
    need(
        not re.search(r"(?m)^\s*//\s*SVE:", asm) and "{{" not in asm, "unexpanded SVE or template placeholder"
    )
    for p in files:
        dest = pkgdir / p.name
        need(not dest.exists(), "candidate would replace an existing file")
        shutil.copyfile(p, dest)
    return manifest


def component(tid, bindings, checked):
    return {
        "template_id": tid,
        "bindings": bindings,
        "conditions_checked": checked,
        "live_flags": False,
        "live_registers": [],
    }


def dispatch(pkgdir, package, body):
    (pkgdir / "plan9_dispatch_arm64.go").write_text(
        "package "
        + package
        + '\nimport ("encoding/binary"; "os")\n'
        + 'var plan9SVE = func()bool{b,err:=os.ReadFile("/proc/self/auxv"); if err!=nil{return false};'
        + "for len(b)>=16 { if binary.LittleEndian.Uint64(b[:8])==16 {return binary.LittleEndian.Uint64(b[8:16])&(1<<22)!=0}; b=b[16:] };return false}()\n"
        + body
        + "\n"
    )
    for tag, chosen, filename in (
        ("!plan9baseline", "true", "candidate"),
        ("plan9baseline", "false", "baseline"),
    ):
        (pkgdir / f"plan9_{filename}_mode_arm64.go").write_text(
            f"//go:build {tag}\n\npackage {package}\nconst plan9Enabled={chosen}\n"
        )


def trace_probe(pkgdir, package, entry_call):
    # Timed builds have a compile-time false branch, with no counter/increment.
    (pkgdir / "plan9_trace_arm64.go").write_text(
        "//go:build plan9trace\n\npackage "
        + package
        + '\nimport "sync/atomic"\n'
        + "const plan9Tracing=true\nvar plan9Calls uint64\nfunc plan9Hit(){atomic.AddUint64(&plan9Calls,1)}\n"
        + "func plan9Count()uint64{return atomic.LoadUint64(&plan9Calls)}\n"
    )
    (pkgdir / "plan9_plain_arm64.go").write_text(
        "//go:build !plan9trace\n\npackage "
        + package
        + "\nconst plan9Tracing=false\n"
        + "func plan9Hit(){}\nfunc plan9Count()uint64{return 0}\n"
    )
    (pkgdir / "plan9_trace_arm64_test.go").write_text(
        "//go:build plan9trace\n\npackage "
        + package
        + '\nimport "testing"\n'
        + "func TestPlan9Dispatch(t *testing.T){before:=plan9Count();"
        + entry_call
        + '; if plan9Count()!=before+1 {t.Fatal("the business entry did not execute the generated SVE path")}}\n'
    )


def addconst_semantic_tests(root, pkg, work, cpg, hit, vl_bytes):
    """Select cases against the proved region and install only new test overlays in the private checkout."""
    subject = work / "test-subject.json"
    cli([PIPELINE, "test-subject", "--cpg", cpg, "--match-id", hit["id"]], subject)
    path = pkg.relative_to(root).as_posix()
    source = (pkg / "stubs_test.go").read_text()
    case = re.search(r"func TestAddConst\(.*?\n\}", source, re.DOTALL)
    need(case, "missing upstream TestAddConst")
    # Check the exact rows and assertions before attributing any scenario to this revision.
    compact = re.sub(r"\s+", "", case[0])
    for witness in (
        "src:[]float64{},expect:[]float64{}",
        "src:[]float64{0},expect:[]float64{1}",
        "src:[]float64{nan},expect:[]float64{nan}",
        "src:[]float64{-inf,4,nan,8,9},expect:[]float64{nan,inf,nan,inf,inf}",
        "v.src=guardVector(v.src,src_gd,g_ln)",
        "AddConst(v.alpha,src)",
        "!scalar.Same(src[i],v.expect[i])",
        "!isValidGuard(v.src,src_gd,g_ln)",
    ):
        need(witness in compact, "TestAddConst changed; review case attribution: " + witness)
    files = [pkg / "stubs_test.go", pkg / "asm_test.go"]
    reuse = work / "test-reuse.json"
    save(
        reuse,
        {
            "tests": [
                {
                    "name": "TestAddConst",
                    "package": path,
                    "case_ids": [
                        "f64-add-empty-n0",
                        "f64-add-values-n1",
                        "f64-add-nonfinite-n1",
                        "f64-add-nonfinite-n5",
                    ],
                    "evidence": "stubs_test.go TestAddConst checks empty, singleton finite/NaN, and five-element infinity/NaN inputs against literal expected values and both guards.",
                    "independent_storage_evidence": "asm_test.go guardVector copies each input to fresh storage. Expected literals are separate from the writable slice.",
                    "inputs": [
                        {
                            "path": f.relative_to(root).as_posix(),
                            "sha256": hashlib.sha256(f.read_bytes()).hexdigest(),
                        }
                        for f in files
                    ],
                }
            ]
        },
    )
    tool = SCRIPTS / "plan9_tests.py"
    selected = work / "test-selection.json"
    options = [s for vl in vl_bytes for s in ("--vl-bytes", str(vl))]
    selection = cli(
        [tool, "select", "--semantics", subject, "--region", hit["id"], "--reuse", reuse, *options], selected
    )
    need(
        selection["family"] == hit["family"] and selection["status"] == "selected",
        "no AddConst semantic selection",
    )
    rows = {c["id"]: c["status"] for c in selection["cases"]}
    need(
        rows.get("f64-add-empty-n0") == "reuse" and rows.get("f64-add-signed-zero-n1") == "generate",
        "selection did not distinguish reuse from missing boundary cases",
    )
    adapter = Path(__file__).parent / "fixtures/addconst_adapters.go.in"
    shutil.copyfile(adapter, work / adapter.name)
    bindings = work / "test-bindings.json"
    save(
        bindings,
        {
            "package_dir": path,
            "package": "f64",
            "test_name": "TestPlan9AddConstBoundary",
            "actual": "plan9AddConstActual",
            "reference": "plan9AddConstReference",
            "reference_evidence": "The original scalar loop from stubs_noasm.go is retained as plan9OriginalAddConst; each adapter builds independent active storage with write guards.",
            "adapters": [{"path": adapter.name, "target": path + "/plan9_addconst_adapter_arm64_test.go"}],
        },
    )
    manifest = cli(
        [
            tool,
            "render",
            "--selection",
            selected,
            "--bindings",
            bindings,
            "--work-dir",
            work,
            "--project-root",
            root,
        ],
        work / "semantic-test-manifest.json",
    )
    need(
        manifest["status"] == "rendered" and manifest.get("writable_fixture"),
        "missing independent-storage differential or unresolved test cases",
    )
    expected = {"TestAddConst"} | {
        "TestPlan9AddConstBoundary/" + k for k, v in rows.items() if v == "generate"
    }
    need(
        set(manifest["differential_tests"]) == expected,
        "rendered Go test names disagree with the selected corpus and missing cases",
    )
    for item in manifest["overlays"]:
        receipt = item["source"]
        data = (work / receipt["path"]).read_bytes()
        dest = root / item["target"]
        need(
            dest.parent == pkg and hashlib.sha256(data).hexdigest() == receipt["sha256"],
            "unexpected test overlay target or digest",
        )
        with dest.open("xb") as f:
            f.write(data)
    return manifest["differential_tests"]


def real_projects(args):
    # Both the source graph and package compilation see this private checkout.
    # The upstream TestMatchLen exercises a bounded wrapper. Inputs outside its
    # proven range retain the original generic path.
    root = args.work_dir / "compress"
    copy_repo(args.repos / "compress", root)
    pkg = root / "zstd"
    (pkg / "plan9_contract_amd64.go").write_text(
        "package zstd\nfunc plan9BoundedPrefix(a,b []byte)int{if len(a)<=len(b)&&uint64(len(a))<=0xffffffff{return matchLen(a,b)};return -1}\n"
    )
    work, cpg, g, hits = graph_and_matches(args, root, ["zstd/matchlen_amd64.s"], "prefix")
    fn = named(g, "matchLen")
    hit = one_match(hits, fn, "bounded-first-difference", "loop", "loop-with-tail")
    proof = work / "proofs.json"
    save(proof, proofs_for_prefix(g, hit))
    host_files(
        work,
        "zstd",
        "(a,b []byte)(ret int)",
        56,
        "MOVD a_base+0(FP), R0\nMOVD b_base+24(FP), R1\nMOVD a_len+8(FP), R2",
        "MOVD R3, ret+48(FP)\nRET",
    )
    comp = component(
        "prefix-sve",
        {
            "a": "R0",
            "b": "R1",
            "n": "R2",
            "matched": "R3",
            "left": "R4",
            "right": "R5",
            "vector_a": "V0",
            "vector_b": "V1",
            "active": "P0",
            "different": "P1",
            "label": "prefix",
        },
        {
            "read_bounds": "Bounded wrapper ensures two readable slices.",
            "prefix_result": "Entry returns the first differing index or the length.",
            "sve_available": "plan9SVE checks AT_HWCAP in the package dispatch.",
        },
    )
    generate(args, pkg, "zstd", cpg, fn, hit, comp, work, proof)
    source = pkg / "matchlen_generic.go"
    text = source.read_text()
    need(text.count("func matchLen(") == 1, "upstream generic signature changed")
    source.write_text(text.replace("func matchLen(", "func plan9OriginalPrefix(", 1))
    dispatch(
        pkg,
        "zstd",
        "func matchLen(a,b []byte)int {if plan9Enabled && plan9SVE && len(a)<=len(b)&&uint64(len(a))<=0xffffffff {if plan9Tracing{plan9Hit()};return plan9Candidate(a,b)};return plan9OriginalPrefix(a,b)}",
    )
    (pkg / "plan9_extra_arm64_test.go").write_text(
        'package zstd\nimport "testing"\n'
        + 'func BenchmarkPlan9Prefix(b *testing.B){a:=make([]byte,1023);o:=make([]byte,len(a));b.ResetTimer();for i:=0;i<b.N;i++{if matchLen(a,o)!=len(a){b.Fatal("prefix")}}}\n'
    )
    trace_probe(pkg, "zstd", 'if matchLen([]byte{1,2},[]byte{1,3})!=1{t.Fatal("prefix")}')
    go_tests(args, root, pkg, work, ["TestMatchLen"], ["BenchmarkPlan9Prefix"])

    root = args.work_dir / "gonum"
    copy_repo(args.repos / "gonum", root)
    path = "internal/asm/f64"
    pkg = root / path
    work, cpg, g, hits = graph_and_matches(
        args, root, [path + "/addconst_amd64.s", path + "/cumsum_amd64.s"], "f64"
    )
    fn = named(g, "AddConst")
    hit = one_match(hits, fn, "f64-add-constant", "loop", "loop-with-tail")
    need(
        not any(
            m["family"] in {"u64-sum", "f64-add-constant"}
            and m["status"] == "matched"
            and m["function_id"] == named(g, "CumSum")["id"]
            for m in hits
        ),
        "observable prefix writes were recognized as a final-only reduction or map",
    )
    host_files(
        work,
        "f64",
        "(alpha float64, x []float64)",
        32,
        "MOVD x_base+8(FP), R0\nMOVD x_len+16(FP), R1\nMOVD alpha+0(FP), R2",
        "RET",
    )
    comp = component(
        "f64-add-constant-sve",
        {
            "data": "R0",
            "n": "R1",
            "constant": "R2",
            "index": "R3",
            "value": "V0",
            "broadcast": "V1",
            "active": "P0",
            "label": "ac",
        },
        {
            "bounded_data": "Active slice bounds in x_len+16.",
            "constant": "Float64 bits preserved in R2.",
            "effects": "Same per-element addition on x; no visible intermediate stores.",
            "isa_available": "AT_HWCAP guard in package entry.",
        },
    )
    generate(args, pkg, "f64", cpg, fn, hit, comp, work)
    semantic_tests = addconst_semantic_tests(root, pkg, work, cpg, hit, args.vl_bytes or [32])
    source = pkg / "stubs_noasm.go"
    text = source.read_text()
    need(text.count("func AddConst(") == 1, "upstream AddConst signature changed")
    source.write_text(text.replace("func AddConst(", "func plan9OriginalAddConst(", 1))
    dispatch(
        pkg,
        "f64",
        "func AddConst(a float64,x []float64){if plan9Enabled && plan9SVE {if plan9Tracing{plan9Hit()};plan9Candidate(a,x)}else{plan9OriginalAddConst(a,x)}}",
    )
    trace_probe(pkg, "f64", 'x:=[]float64{2};AddConst(3,x);if x[0]!=5{t.Fatal("sum")}')
    go_tests(
        args,
        root,
        pkg,
        work,
        semantic_tests,
        ["BenchmarkAddConst1", "BenchmarkAddConst100", "BenchmarkAddConst500000"],
        extra_entries=[
            {
                "package_dir": path,
                "entry": "CumSum",
                "tests": ["TestCumSum"],
                "candidates": [{"id": "existing-scalar", "tree": str(root), "migration": "unapplied"}],
            }
        ],
    )

    work, cpg, g, hits = graph_and_matches(
        args, args.repos / "gvisor", ["pkg/atomicbitops/atomicbitops_amd64.s"], "atomic"
    )
    for name in ("xorUint32", "xorUint64"):
        fn = named(g, name)
        need(
            not any(m["family"] == "byte-xor" and m["function_id"] == fn["id"] for m in hits),
            "atomic XOR became a byte map",
        )


def go_tests(args, tree, pkg, work, tests, benches, extra_entries=None):
    manifest = work / "emitted/candidate.json"
    data = json.loads(manifest.read_text())
    spec = work / "stage5.json"
    entry = {
        "package_dir": pkg.relative_to(tree).as_posix(),
        "entry": data["entry"],
        "tests": tests,
        "benchmarks": benches,
        "baseline": {"id": "baseline", "tree": str(tree), "tags": ["plan9baseline"]},
        "candidates": [
            {
                "id": data["candidate_id"],
                "tree": str(tree),
                "manifest": str(manifest),
                "dispatch_tests": ["TestPlan9Dispatch"],
                "dispatch_tags": ["plan9trace"],
            }
        ],
    }
    save(spec, {"schema_version": 1, "entries": [entry, *(extra_entries or [])]})
    verifier = SCRIPTS / "plan9_verify_entries.py"
    plan = cli([verifier, "plan", "--spec", spec], work / "stage5-plan.json")
    need(
        plan[0]["performance"] == [data["candidate_id"]] and all(not e["performance"] for e in plan[1:]),
        "benchmark plan does not correspond to actual operator applications",
    )
    if args.generate_only:
        return
    output = work / "stage5-results"
    results = output / "results.json"
    try:
        run(
            [
                sys.executable,
                "-B",
                verifier,
                "run",
                "--spec",
                spec,
                "--go",
                args.go,
                "--rounds",
                args.samples,
                "--matches",
                work / "matches.json",
                "--output",
                output,
            ],
            work / "stage5-run.log",
        )
    finally:
        if results.exists():
            run([sys.executable, "-B", verifier, "report", "--spec", results], work / "stage6-report.md")
    outcomes = json.loads(results.read_text())["entries"]
    need(outcomes[0]["selected"] is not None, "operator entry has no measured selection")
    for extra in outcomes[1:]:
        need(
            all(v["performance"] == "无需性能测试" for v in extra["variants"].values()),
            "functional-only migration incorrectly benchmarked",
        )


def fusion_fixture(args):
    project = args.work_dir / "pair"
    write_fixture(project)
    work, cpg, g, hits = graph_and_matches(args, project, ["map_amd64.s"], "pair")

    def instructions(name):
        return [i for block in named(g, name)["blocks"] for i in block["instructions"]]

    decoded = [i for i in instructions("rawDot") if i["op"] == "VPDPBUSD"]
    need(len(decoded) == 1 and decoded[0]["args"] == ["X2", "X1", "X0"], "incorrect VEX register decode")
    need(
        [i["op"] for i in decoded[0]["encoding_evidence"]] == ["LONG", "BYTE"], "missing raw source footprint"
    )
    need(not any(i["op"] == "VPDPBUSD" for i in instructions("unprovenDot")), "unsupported ModRM accepted")
    hit = one_match(hits, named(g, "pair"), "fusion", "loop")
    need(hit["status"] == "matched", "same-slice fusion unresolved: " + str(hit["requirements"]))
    for name in ("early", "observed"):
        fid = named(g, name)["id"]
        need(
            not any(
                m["kind"] == "fusion" and m["function_id"] == fid and m["status"] == "matched" for m in hits
            ),
            "fusion moved an exit/visible write in " + name,
        )
    # Reuse the same fixture with an independent second base, so the host must
    # test overlap before changing either array. The equal-base and shifted-base
    # runs below use one generated implementation.
    streams = args.work_dir / "streams"
    streams.mkdir()
    (streams / "go.mod").write_text("module cpgstreams\n\ngo 1.20\n")
    old = FIXTURE.read_text().replace("·pair(", "·streamPair(").replace("$0-40", "$0-64")
    old = old.replace("MOVSD a+24(FP), X4", "MOVQ y_base+24(FP), DI\n    MOVSD a+48(FP), X4").replace(
        "m+32(FP)", "m+56(FP)"
    )
    before, after = old.split("mulloop:")
    (streams / "map_amd64.s").write_text(before + "mulloop:" + after.replace("(SI)(AX*8)", "(DI)(AX*8)"))
    (streams / "decl_amd64.go").write_text(
        "package streams\nfunc streamPair(x,y []float64, a,m float64)\n"
        "func bounded(x,y []float64,a,m float64){if len(x)==len(y){streamPair(x,y,a,m)}}\n"
    )
    work, cpg, g, hits = graph_and_matches(args, streams, ["map_amd64.s"], "streams")
    fn = named(g, "streamPair")
    hit = one_match(hits, fn, "fusion", "loop")
    decl = next(h["id"] for h in g["go_hosts"] if h["name"] == "bounded")
    reasons = {
        "iteration-count-and-start": "Both inductions start at zero and compare AX against the same x_len DX.",
        "contiguous-readable-writable-spans": "bounded calls with equal lengths and a []float64 for each span.",
        "resume-live-state": "The final destination is RET with no register result; both passes only write active elements.",
        "invariant-scalar-broadcast": "X4 and X5 load scalar FP parameters once before either loop.",
        "normal-fp-environment": "The harness uses ordinary Go binary64 execution and exposes only slice values.",
        "same-execution-domain": "DX is unchanged in both loops and the host requires equal lengths.",
        "bridge-state-restored": "The intervening XOR resets the index; target disposes of its internal index after the loop.",
        "ordinary-memory-no-observers": "The harness owns both slices and has no concurrent access or intervening callback.",
        "preserve-exceptions-and-rounding": "The input uses default Go floats. FADD and FMUL round independently in the candidates.",
        "resumable-early-exits-absent": "Entry zero count is shared. Both latches complete before RET.",
        "exact-or-disjoint-or-guard": "The generated binding checks exact/disjoint spans and returns to two passes on shifted overlap.",
    }
    save(
        work / "proofs.json",
        {
            "schema_version": 1,
            "source_sha256": g["source_sha256"],
            "go_source_sha256": g["go_source_sha256"],
            "obligations": {
                hit["id"]: {
                    k: {"reason": reasons[k], "nodes": [decl, *hit["instructions"]]}
                    for k in hit["requirements"]
                }
            },
        },
    )
    host_files(
        work,
        "streams",
        "(x,y []float64,a,m float64)(done bool)",
        65,
        "MOVD x_base+0(FP), R0\nMOVD y_base+24(FP), R1\nMOVD x_len+8(FP), R2\nMOVD y_len+32(FP), R3\nMOVD a+48(FP), R4\nMOVD m+56(FP), R5",
        "ok:\nMOVD $1, R8\nMOVB R8, done+64(FP)\nRET\nslow:\nMOVB ZR, done+64(FP)\nRET",
    )
    comp = {
        "template_id": "fused-sve",
        "bindings": {
            "label": "pair",
            "done": "ok",
            "fallback": "slow",
            "counts": ["R2", "R3"],
            "spans": {"0:SI": "R0", "1:DI": "R1"},
            "constants": {"0:X4": "R4", "1:X5": "R5"},
            "scratch": ["R6", "R7"],
        },
    }
    generate(args, streams, "streams", cpg, fn, hit, comp, work, work / "proofs.json", real_entry="bounded")
    dispatch(
        streams,
        "streams",
        "func twoPass(x,y []float64,a,m float64){for i:=range x{x[i]+=a};for i:=range y{y[i]*=m}}\n"
        + "func bounded(x,y []float64,a,m float64){if len(x)!=len(y){return};if plan9Enabled&&plan9SVE&&plan9Candidate(x,y,a,m){if plan9Tracing{plan9Hit()};return};twoPass(x,y,a,m)}",
    )
    (streams / "plan9_runtime_arm64_test.go").write_text("""package streams
import ("slices"; "testing")
func TestPlan9Fusion(t *testing.T) {
    if !plan9SVE {t.Fatal("SVE unavailable")}
    for _,n:=range []int{0,1,2,3,4,7,8,9,15,16,17,31,32,33,127} {
        for _,offset:=range []int{0,1,n} {
            original:=make([]float64,2*n+2)
            for i:=range original {original[i]=float64(i)+0.5}
            a,b:=slices.Clone(original),slices.Clone(original)
            x,y:=a[:n],a[offset:offset+n]; u,v:=b[:n],b[offset:offset+n]
            if plan9Enabled {
                ok:=plan9Candidate(x,y,2,3)
                wantOK:=n==0||offset==0||offset>=n
                if ok!=wantOK {t.Fatalf("n=%d offset=%d fused=%v",n,offset,ok)}
                if !ok && !slices.Equal(a,original){t.Fatal("guard changed state before fallback")}
                copy(a,original)
            }
            bounded(x,y,2,3);twoPass(u,v,2,3)
            if !slices.Equal(a,b){t.Fatalf("n=%d offset=%d result mismatch",n,offset)}
        }
    }
}
func BenchmarkPlan9Fusion(b *testing.B){x:=make([]float64,1023);b.ResetTimer();for i:=0;i<b.N;i++{bounded(x,x,0,1)}}
""")
    trace_probe(streams, "streams", 'x:=[]float64{2};bounded(x,x,2,3);if x[0]!=12{t.Fatal("fusion")}')
    go_tests(args, streams, streams, work, ["TestPlan9Fusion"], ["BenchmarkPlan9Fusion"])


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--repos", type=Path, required=True, help="parent directory of compress, gonum and gvisor")
    p.add_argument("--extractor", type=Path, required=True, help="executable from plan9-cfg/prepare.py")
    p.add_argument(
        "--work-dir", type=Path, required=True, help="new directory outside the source repositories"
    )
    p.add_argument("--encoder", type=Path)
    p.add_argument("--go", default="go")
    p.add_argument("--samples", type=int, default=10)
    p.add_argument(
        "--vl-bytes",
        action="append",
        type=int,
        help="Generate boundary cases for this SVE vector size in bytes (repeatable, default 32)",
    )
    p.add_argument("--generate-only", action="store_true")
    args = p.parse_args()
    args.work_dir = args.work_dir.resolve()
    args.repos = args.repos.resolve()
    args.extractor = args.extractor.resolve()
    try:
        need(
            not args.work_dir.is_relative_to(args.repos),
            "use a work directory outside the source repositories",
        )
        need(6 <= args.samples <= 100, "samples must be between 6 and 100 paired runs")
        args.work_dir.mkdir(parents=True, exist_ok=False)
        real_projects(args)
        fusion_fixture(args)
    except (KeyError, TypeError, ValueError, StopIteration, OSError) as error:
        p.exit(1, f"Acceptance failed. Evidence: {args.work_dir}\n{error}\n")
    print(
        json.dumps(
            {"work_dir": str(args.work_dir), "native_tests": "skipped" if args.generate_only else "passed"}
        )
    )


if __name__ == "__main__":
    main()
