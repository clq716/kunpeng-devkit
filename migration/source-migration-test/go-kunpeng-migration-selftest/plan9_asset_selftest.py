#!/usr/bin/env python3
"""External v7.1 self-test campaign driver — strictly OUTSIDE go-kunpeng-migration.

Subcommands:
  integrity       Verify all 6 layers of assets/plan9-arm64 + 393-row ISA CSV
  links-and-refs  Verify 19 Python scripts compile, zero stale refs, zero test files in skill
  remote-verify   (ARM64 host) Compile all 14 standard-kernels tiers + 4-variant large state
                  machine via c2plan9.py --batch, then run Go 1.16 & 1.26 asm/vet/guard-page/-race
"""

from __future__ import annotations

import argparse
import csv
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from lib import common  # noqa: E402


def _read(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def check_integrity(assets: Path):
    failures = []
    counts = {}

    # 1. contracts/contracts.json
    c_path = assets / "contracts" / "contracts.json"
    if not c_path.is_file():
        failures.append({"check": "contracts", "error": "missing contracts/contracts.json"})
    else:
        cdoc = _read(c_path)
        contracts = cdoc.get("contracts", cdoc) if isinstance(cdoc, dict) else cdoc
        counts["contracts"] = len(contracts)
        if len(contracts) < 35:
            failures.append({"check": "contracts", "error": f"expected >=35 contracts, got {len(contracts)}"})

    # 2. standard-kernels/index.json & C files
    sk_idx = assets / "standard-kernels" / "index.json"
    if not sk_idx.is_file():
        failures.append({"check": "standard-kernels", "error": "missing standard-kernels/index.json"})
    else:
        sdoc = _read(sk_idx)
        kernels = sdoc.get("kernels", [])
        counts["standard_kernels"] = len(kernels)
        tier_cnt = 0
        for k in kernels:
            if not k.get("go_sig"):
                failures.append({"check": "standard-kernels", "id": k.get("id"), "error": "missing go_sig"})
            for tname, tinfo in (k.get("tiers") or {}).items():
                tier_cnt += 1
                src = assets / "standard-kernels" / tinfo.get("src", "")
                if not src.is_file():
                    failures.append({"check": "standard-kernels", "id": f"{k.get('id')}:{tname}", "missing": str(src)})
        counts["standard_kernel_tiers"] = tier_cnt
        if len(kernels) != 7 or tier_cnt != 15:
            failures.append({"check": "standard-kernels", "error": f"expected 7 kernels / 15 tiers, got {len(kernels)}/{tier_cnt}"})

    # 3. playbooks/index.json & markdown + building-blocks
    pb_idx = assets / "playbooks" / "index.json"
    if not pb_idx.is_file():
        failures.append({"check": "playbooks", "error": "missing playbooks/index.json"})
    else:
        pdoc = _read(pb_idx)
        pbs = pdoc.get("playbooks", [])
        counts["playbooks"] = len(pbs)
        for p in pbs:
            pf = assets / "playbooks" / p.get("file", "")
            if not pf.is_file():
                failures.append({"check": "playbooks", "id": p.get("id"), "missing": str(pf)})
            for bb in p.get("building_blocks") or []:
                bbf = assets / "building-blocks" / bb
                if not bbf.is_file():
                    failures.append({"check": "building-blocks", "id": p.get("id"), "missing": str(bbf)})

    # 4. building-blocks, abi-examples, tests
    bb_files = sorted((assets / "building-blocks").iterdir()) if (assets / "building-blocks").is_dir() else []
    abi_dirs = [d for d in sorted((assets / "abi-examples").iterdir()) if d.is_dir()] if (assets / "abi-examples").is_dir() else []
    counts["building_blocks"] = len(bb_files)
    counts["abi_examples"] = len(abi_dirs)
    if len(bb_files) < 4:
        failures.append({"check": "building-blocks", "error": f"expected >=4 files, got {len(bb_files)}"})
    if len(abi_dirs) != 6:
        failures.append({"check": "abi-examples", "error": f"expected 6 dirs, got {len(abi_dirs)}"})

    req_tests = [
        "cases.json", "differential_test.go.tmpl", "guard_page_test.go.tmpl",
        "benchmark_test.go.tmpl", "writable_calls.go.tmpl", "writable_states.go.tmpl",
    ]
    missing_tests = [t for t in req_tests if not (assets / "tests" / t).is_file()]
    if missing_tests:
        failures.append({"check": "tests", "missing": missing_tests})
    else:
        counts["test_suites"] = len(_read(assets / "tests" / "cases.json").get("suites", []))

    # 5. CSV ISA mapping corpus (BOM-safe)
    csv_path = assets / "go-plan9-amd64-arm64-mapping.csv"
    if not csv_path.is_file():
        failures.append({"check": "isa-csv", "error": "missing go-plan9-amd64-arm64-mapping.csv"})
    else:
        with csv_path.open("r", encoding="utf-8-sig", newline="") as fh:
            rows = list(csv.DictReader(fh))
        counts["isa_csv_rows"] = len(rows)
        if len(rows) < 390:
            failures.append({"check": "isa-csv", "error": f"expected >=390 rows, got {len(rows)}"})

    return {"passed": len(failures) == 0, "counts": counts, "failures": failures}


def check_links_and_refs(skill: Path):
    failures = []
    # 1. All .py scripts compile (excluding vendor)
    py_files = [
        p for p in sorted((skill / "scripts").rglob("*.py"))
        if not any(part in p.parts for part in ("vendor", "__pycache__", ".ruff_cache"))
    ]
    if len(py_files) != 19:
        failures.append({"check": "script-count", "expected": 19, "actual": len(py_files)})
    for p in py_files:
        r = subprocess.run([sys.executable, "-B", "-m", "py_compile", str(p)], capture_output=True, text=True)
        if r.returncode != 0:
            failures.append({"check": "py_compile", "file": str(p), "stderr": r.stderr})

    # 2. Zero test files inside skill tree
    leaked_tests = [
        str(p.relative_to(skill))
        for p in sorted(skill.rglob("*"))
        if p.is_file()
        and "vendor" not in p.parts
        and "tests" not in p.parts
        and not p.name.endswith(".tmpl")
        and (p.name.endswith("_test.go") or p.name.startswith("test_") or "fixtures" in p.parts)
    ]
    if leaked_tests:
        failures.append({"check": "no-selftests-in-skill", "files": leaked_tests})

    # 3. Stale script/asset/doc refs check
    stale_re = re.compile(
        r"plan9_host_contract|plan9_word_audit|plan9_tier_select|env_manifest|"
        r"user_decisions\.txt|plan9_migrate\.py|plan9_pipeline\.py|plan9_recipe|"
        r"plan9_emit\.py|plan9_atoms|plan9_library|plan9_cpg|"
        r"assets/plan9-arm64/(?:atoms|operators|optimizations)|"
        r"go-plan9-amd64-arm64-mapping\.md|--prune-unprofiled|"
        r"六阶段|阶段\s*6|fix_history\.txt|source_changes\.txt|stage_2_pending_items\.md|bodies\.py"
    )
    stale_hits = []
    for p in sorted(skill.rglob("*")):
        if not p.is_file() or any(part in p.parts for part in ("vendor", "__pycache__", ".ruff_cache", ".git")):
            continue
        if p.suffix not in (".md", ".py", ".sh", ".json"):
            continue
        txt = p.read_text(encoding="utf-8", errors="ignore")
        for ln, line in enumerate(txt.splitlines(), 1):
            if stale_re.search(line):
                if "generalized from plan9_host_contract" in line or "deleted `plan9_tier_select" in line:
                    continue
                stale_hits.append(f"{p.relative_to(skill)}:{ln}")
    if stale_hits:
        failures.append({"check": "stale-refs", "hits": stale_hits[:30]})

    # 4. Relative links & orphan check across ALL non-vendor markdown docs
    md_docs = [
        p for p in sorted(skill.rglob("*.md"))
        if not any(part in p.parts for part in ("vendor", "__pycache__", ".ruff_cache", ".git"))
    ]
    all_md_texts = {str(d.relative_to(skill)): d.read_text(encoding="utf-8") for d in md_docs}
    broken = []
    for doc in md_docs:
        txt = all_md_texts[str(doc.relative_to(skill))]
        for m in re.finditer(r"\[[^\]]+\]\(([^)#\s]+)(?:#[^)\s]*)?\)", txt):
            t = m.group(1)
            if t.startswith(("http://", "https://", "mailto:")):
                continue
            if not (doc.parent / t).resolve().exists():
                broken.append(f"{doc.relative_to(skill)} -> {t}")
    if broken:
        failures.append({"check": "markdown-links", "broken": broken})

    orphans = [
        rel for rel in sorted(all_md_texts)
        if rel != "SKILL.md"
        and not rel.startswith("assets/plan9-arm64/playbooks/")
        and not any(o != rel and (Path(rel).name in txt or rel in txt) for o, txt in all_md_texts.items())
    ]
    if orphans:
        failures.append({"check": "orphan-docs", "files": orphans})

    return {"passed": len(failures) == 0, "scripts": len(py_files), "failures": failures}


def _find_go_bins():
    found = {}
    for label, cands in (
        ("go1.26", ["/home/clq716/Workspace/toolchains/go/bin/go", shutil.which("go") or ""]),
        ("go1.16", ["/home/clq716/Workspace/toolchains/go1.16.15/bin/go"]),
    ):
        for c in cands:
            if c and os.access(c, os.X_OK):
                found[label] = c
                break
    return found


def run_remote_verify(skill: Path, fixtures: Path, work_dir: Path):
    if platform.machine() not in ("aarch64", "arm64"):
        return {"passed": False, "error": f"remote-verify requires ARM64 host, got {platform.machine()}"}

    go_bins = _find_go_bins()
    if not go_bins:
        return {"passed": False, "error": "No Go binary found on ARM64 host"}
    primary_go = go_bins.get("go1.16") or next(iter(go_bins.values()))

    c2p9 = skill / "scripts" / "c2plan9.py"
    assets = skill / "assets" / "plan9-arm64"
    sk_dir = assets / "standard-kernels"
    bb_dir = assets / "building-blocks"
    sdoc = _read(sk_dir / "index.json")

    if work_dir.exists():
        shutil.rmtree(work_dir)
    csrc_dir = work_dir / "csrc"
    gomod_dir = work_dir / "gomod"
    csrc_dir.mkdir(parents=True)
    gomod_dir.mkdir(parents=True)

    (gomod_dir / "go.mod").write_text("module selftestarm64\ngo 1.16\n", encoding="utf-8")

    # 1. Compile all 14 standard-kernels tiers -> gomod_dir
    compiled_tiers = 0
    for k in sdoc["kernels"]:
        base_sig = k["go_sig"]
        fn_base = base_sig.split("(")[0].split()[-1]
        for tier_name, tier_meta in k["tiers"].items():
            fn_name = f"{fn_base}_{tier_name}"
            sig = base_sig.replace(f"func {fn_base}(", f"func {fn_name}(", 1)
            stem = f"{k['id'].replace('-', '_')}_{tier_name}"
            cmd = [
                sys.executable, "-B", str(c2p9),
                "--input", str(sk_dir / tier_meta["src"]),
                "--output", str(gomod_dir / f"{stem}_arm64.s"),
                "--emit-go-decl", str(gomod_dir / f"{stem}_arm64.go"),
                "--package", "selftestarm64",
                "--go-sig", sig,
                "--march", tier_meta["march"],
                "-I", str(bb_dir),
                "--go", primary_go,
            ]
            if tier_meta.get("no_vectorize"):
                cmd.append("--no-vectorize")
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
            if r.returncode != 0:
                return {"passed": False, "stage": f"standard-kernel:{k['id']}:{tier_name}", "stderr": r.stderr, "stdout": r.stdout}
            compiled_tiers += 1

    # 2. Batch-compile 4 variants of c2plan9_large_state_machine.c -> single sm_batch_arm64.{s,go}
    sm_c = fixtures / "c2plan9_large_state_machine.c"
    if not sm_c.is_file():
        return {"passed": False, "error": f"Missing fixture: {sm_c}"}
    sm_c_copy = csrc_dir / "c2plan9_large_state_machine.c"
    shutil.copy2(sm_c, sm_c_copy)
    manifest = {
        "package": "selftestarm64",
        "build_tags": "arm64 && !noasmtest",
        "include_dirs": [str(bb_dir)],
        "output_s": str(gomod_dir / "sm_batch_arm64.s"),
        "output_go": str(gomod_dir / "sm_batch_arm64.go"),
        "variants": [
            {
                "input": str(sm_c_copy),
                "c_func": "sm_exec_variant",
                "go_sig": "func SMExecSafe64(ctx *smCtx) int64",
                "march": "armv8-a+simd",
                "defines": {"VAR_SAFE": 1, "VAR_LTE56": 0},
            },
            {
                "input": str(sm_c_copy),
                "c_func": "sm_exec_variant",
                "go_sig": "func SMExecSafe56(ctx *smCtx) int64",
                "march": "armv8-a+simd",
                "defines": {"VAR_SAFE": 1, "VAR_LTE56": 1},
            },
            {
                "input": str(sm_c_copy),
                "c_func": "sm_exec_variant",
                "go_sig": "func SMExecUnsafe64(ctx *smCtx) int64",
                "march": "armv8-a+simd",
                "defines": {"VAR_SAFE": 0, "VAR_LTE56": 0},
            },
            {
                "input": str(sm_c_copy),
                "c_func": "sm_exec_variant",
                "go_sig": "func SMExecUnsafe56(ctx *smCtx) int64",
                "march": "armv8-a+simd",
                "defines": {"VAR_SAFE": 0, "VAR_LTE56": 1},
            },
        ],
    }
    mf_path = csrc_dir / "sm_batch.json"
    mf_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    rb = subprocess.run(
        [sys.executable, "-B", str(c2p9), "--batch", str(mf_path), "--go", primary_go],
        capture_output=True, text=True, timeout=180,
    )
    if rb.returncode != 0:
        return {"passed": False, "stage": "c2plan9-batch", "stderr": rb.stderr, "stdout": rb.stdout}
    batch_meta = json.loads(rb.stdout)

    # 3. Negative gate verification on real Clang: BL call rejection
    bad_c = csrc_dir / "bad_call.c"
    bad_c.write_text("extern int ext_fn(int);\nint bad_fn(int x) { return ext_fn(x) + 1; }\n", encoding="utf-8")
    r_bad = subprocess.run(
        [sys.executable, "-B", str(c2p9), "--input", str(bad_c), "--output", str(csrc_dir / "bad.s"),
         "--go-sig", "func BadFn(x int) int", "--march", "armv8-a"],
        capture_output=True, text=True,
    )
    if r_bad.returncode == 0:
        return {"passed": False, "stage": "negative-bl-gate", "error": "Expected c2plan9 to reject external BL call"}

    # 3b. Negative gate: --batch duplicate variant rejection on real manifest
    dup_mf = csrc_dir / "dup_batch.json"
    dup_mf.write_text(json.dumps({
        "package": "selftestarm64",
        "output_s": str(csrc_dir / "dup_arm64.s"),
        "variants": [
            {"input": str(sm_c_copy), "c_func": "sm_exec_variant", "go_sig": "func DupA(ctx *smCtx) int64", "march": "armv8-a+simd"},
            {"input": str(sm_c_copy), "c_func": "sm_exec_variant", "go_sig": "func DupB(ctx *smCtx) int64", "march": "armv8-a+simd"},
        ],
    }), encoding="utf-8")
    r_dup = subprocess.run([sys.executable, "-B", str(c2p9), "--batch", str(dup_mf)], capture_output=True, text=True)
    if r_dup.returncode == 0:
        return {"passed": False, "stage": "negative-dup-batch", "error": "Expected c2plan9 --batch to reject duplicate c_func variant"}

    # 4. Write Go types + differential + PROT_NONE guard page + concurrency tests (Go 1.16+ compatible!)
    has_sve = " sve " in (" " + Path("/proc/cpuinfo").read_text(encoding="utf-8", errors="ignore").replace("\t", " ") + " ")
    (gomod_dir / "types_arm64.go").write_text(
        "package selftestarm64\n\n"
        "type smCtx struct {\n"
        "\tsrc      *byte\n"
        "\tsrcLen   uint64\n"
        "\tdst      *byte\n"
        "\tdstCap   uint64\n"
        "\twritten  uint64\n"
        "\tchecksum uint64\n"
        "}\n",
        encoding="utf-8",
    )

    (gomod_dir / "selftest_arm64_test.go").write_text(f'''//go:build arm64 && !noasmtest
// +build arm64,!noasmtest

package selftestarm64

import (
\t"bytes"
\t"encoding/binary"
\t"hash/crc32"
\t"math/rand"
\t"os"
\t"runtime"
\t"sync"
\t"syscall"
\t"testing"
\t"unicode/utf8"
)

const hostHasSVE = {str(has_sve).lower()}

func allocGuardTrailing(t *testing.T, src []byte) ([]byte, func()) {{
\tt.Helper()
\tpage := os.Getpagesize()
\tpages := (len(src) + page - 1) / page
\tif pages < 1 {{
\t\tpages = 1
\t}}
\tdataBytes := pages * page
\traw, err := syscall.Mmap(-1, 0, dataBytes+page, syscall.PROT_READ|syscall.PROT_WRITE, syscall.MAP_ANON|syscall.MAP_PRIVATE)
\tif err != nil {{
\t\tt.Fatalf("mmap: %v", err)
\t}}
\tif err := syscall.Mprotect(raw[dataBytes:], syscall.PROT_NONE); err != nil {{
\t\t_ = syscall.Munmap(raw)
\t\tt.Fatalf("mprotect: %v", err)
\t}}
\tstart := dataBytes - len(src)
\ts := raw[start : dataBytes : dataBytes]
\tcopy(s, src)
\treturn s, func() {{ _ = syscall.Munmap(raw) }}
}}

func refSumU64(a []uint64) uint64 {{
\tvar s uint64
\tfor _, v := range a {{ s += v }}
\treturn s
}}

func refMatchLen(a, b []byte) int {{
\tn := len(a)
\tif len(b) < n {{ n = len(b) }}
\tfor i := 0; i < n; i++ {{
\t\tif a[i] != b[i] {{ return i }}
\t}}
\treturn n
}}

func refSM(src []byte, dst []byte, safe, lte56 int) (int64, uint64) {{
\tif len(src) == 0 || len(dst) == 0 {{ return 0, 0 }}
\tvar pos, out uint64
\tslen, dcap := uint64(len(src)), uint64(len(dst))
\ta := [16]uint64{{0x1111,0x2222,0x3333,0x4444,0x5555,0x6666,0x7777,0x8888,0x9999,0xaaaa,0xbbbb,0xcccc,0xdddd,0xeeee,0x1234,0x5678}}
\tvar bits uint64
\tvar nbits uint32
\tfor pos < slen && out < dcap {{
\t\top := src[pos]
\t\tlitLen := uint64((op >> 4) & 7)
\t\tmatchLen := uint64(op&7) + 1
\t\tpos++
\t\tif litLen > slen-pos {{ litLen = slen - pos }}
\t\tif litLen > dcap-out {{ litLen = dcap - out }}
\t\tcopy(dst[out:out+litLen], src[pos:pos+litLen])
\t\tpos += litLen
\t\tout += litLen
\t\tbits ^= uint64(op) << (nbits & 31)
\t\tnbits = (nbits + 5) & 63
\t\tswitch op & 15 {{
\t\tcase 0: a[0] += bits + 1; a[1] ^= a[0]
\t\tcase 1: a[2] += bits + 3; a[3] ^= a[2]
\t\tcase 2: a[4] += bits + 5; a[5] ^= a[4]
\t\tcase 3: a[6] += bits + 7; a[7] ^= a[6]
\t\tcase 4: a[8] += bits + 11; a[9] ^= a[8]
\t\tcase 5: a[10] += bits + 13; a[11] ^= a[10]
\t\tcase 6: a[12] += bits + 17; a[13] ^= a[12]
\t\tcase 7: a[14] += bits + 19; a[15] ^= a[14]
\t\tcase 8: a[0] ^= a[2] + uint64(op); a[4] += a[1]
\t\tcase 9: a[3] ^= a[5] + uint64(op); a[7] += a[6]
\t\tcase 10: a[8] ^= a[10] + uint64(op); a[12] += a[9]
\t\tcase 11: a[11] ^= a[13] + uint64(op); a[15] += a[14]
\t\tcase 12: a[1] += a[15] ^ pos; a[6] += out
\t\tcase 13: a[5] += a[11] ^ out; a[9] += pos
\t\tdefault:
\t\t\tmul := uint64(131)
\t\t\tif lte56 != 0 {{ mul = 31 }}
\t\t\ta[14] += uint64(op) * mul
\t\t}}
\t\tif out > 0 && out < dcap {{
\t\t\toff := uint64(op&3) + 1
\t\t\tif off > out {{ off = out }}
\t\t\tmlen := matchLen
\t\t\tif mlen > dcap-out {{ mlen = dcap - out }}
\t\t\tfor i := uint64(0); i < mlen; i++ {{
\t\t\t\tdst[out+i] = dst[out-off+i]
\t\t\t}}
\t\t\tout += mlen
\t\t}}
\t}}
\tvar acc uint64
\tfor _, v := range a {{ acc += v }}
\tacc += uint64(safe)*1009 + uint64(lte56)*2027
\treturn int64(out), acc
}}

func refXXH64(p []byte) uint64 {{
\tvar (
\t\tp1 uint64 = 11400714785074694791
\t\tp2 uint64 = 14029467366897019727
\t\tp3 uint64 = 1609587929392839161
\t\tp4 uint64 = 9650029242287828579
\t\tp5 uint64 = 2870177450012600261
\t)
\trotl := func(x uint64, r uint) uint64 {{ return (x << r) | (x >> (64 - r)) }}
\tround := func(acc, inp uint64) uint64 {{
\t\tacc += inp * p2
\t\tacc = rotl(acc, 31)
\t\treturn acc * p1
\t}}
\tmerge := func(acc, v uint64) uint64 {{
\t\treturn (acc^round(0, v))*p1 + p4
\t}}
\tvar h uint64
\ti := 0
\tn := len(p)
\tif n >= 32 {{
\t\tv1, v2, v3, v4 := p1+p2, p2, uint64(0), 0-p1
\t\tfor ; i+32 <= n; i += 32 {{
\t\t\tv1 = round(v1, binary.LittleEndian.Uint64(p[i:]))
\t\t\tv2 = round(v2, binary.LittleEndian.Uint64(p[i+8:]))
\t\t\tv3 = round(v3, binary.LittleEndian.Uint64(p[i+16:]))
\t\t\tv4 = round(v4, binary.LittleEndian.Uint64(p[i+24:]))
\t\t}}
\t\th = rotl(v1, 1) + rotl(v2, 7) + rotl(v3, 12) + rotl(v4, 18)
\t\th = merge(h, v1)
\t\th = merge(h, v2)
\t\th = merge(h, v3)
\t\th = merge(h, v4)
\t}} else {{
\t\th = p5
\t}}
\th += uint64(n)
\tfor ; i+8 <= n; i += 8 {{
\t\th ^= round(0, binary.LittleEndian.Uint64(p[i:]))
\t\th = rotl(h, 27)*p1 + p4
\t}}
\tif i+4 <= n {{
\t\th ^= uint64(binary.LittleEndian.Uint32(p[i:])) * p1
\t\th = rotl(h, 23)*p2 + p3
\t\ti += 4
\t}}
\tfor ; i < n; i++ {{
\t\th ^= uint64(p[i]) * p5
\t\th = rotl(h, 11) * p1
\t}}
\th ^= h >> 33
\th *= p2
\th ^= h >> 29
\th *= p3
\th ^= h >> 32
\treturn h
}}

func TestStandardKernelsAll15Tiers(t *testing.T) {{
\trng := rand.New(rand.NewSource(42))
\ttableC := crc32.MakeTable(crc32.Castagnoli)
\tfor _, n := range []int{{0, 1, 3, 15, 16, 17, 31, 32, 33, 63, 64, 65, 513, 4097}} {{
\t\ta := make([]byte, n)
\t\tb := make([]byte, n)
\t\trng.Read(a)
\t\tcopy(b, a)
\t\tif n > 0 {{ b[n-1] ^= 0x55 }}
\t\tga, c1 := allocGuardTrailing(t, a)
\t\tgb, c2 := allocGuardTrailing(t, b)

\t\t// MatchLen
\t\twantM := refMatchLen(a, b)
\t\tif g := MatchLen_scalar(ga, gb); g != wantM {{ t.Fatalf("MatchLen_scalar(%d)=%d want %d", n, g, wantM) }}
\t\tif g := MatchLen_neon(ga, gb); g != wantM {{ t.Fatalf("MatchLen_neon(%d)=%d want %d", n, g, wantM) }}
\t\tif hostHasSVE {{
\t\t\tif g := MatchLen_sve(ga, gb); g != wantM {{ t.Fatalf("MatchLen_sve(%d)=%d want %d", n, g, wantM) }}
\t\t}}

\t\t// XorBytes
\t\twantX := make([]byte, n)
\t\tfor i := 0; i < n; i++ {{ wantX[i] = a[i] ^ b[i] }}
\t\tdst, c3 := allocGuardTrailing(t, make([]byte, n))
\t\tXorBytes_scalar(dst, ga, gb)
\t\tif !bytes.Equal(dst, wantX) {{ t.Fatalf("XorBytes_scalar(%d) mismatch", n) }}
\t\tXorBytes_neon(dst, ga, gb)
\t\tif !bytes.Equal(dst, wantX) {{ t.Fatalf("XorBytes_neon(%d) mismatch", n) }}
\t\tif hostHasSVE {{
\t\t\tXorBytes_sve(dst, ga, gb)
\t\t\tif !bytes.Equal(dst, wantX) {{ t.Fatalf("XorBytes_sve(%d) mismatch", n) }}
\t\t}}

\t\t// CRC32C
\t\twantC := crc32.Update(0x12345678, tableC, a)
\t\tif g := UpdateCRC32C_hw_crc32(0x12345678, ga); g != wantC {{ t.Fatalf("CRC32C(%d)=%#x want %#x", n, g, wantC) }}

\t\t// IsASCII
\t\tfor i := range a {{ a[i] &= 0x7f }}
\t\tasciiIn, c4 := allocGuardTrailing(t, a)
\t\twantA := utf8.Valid(a)
\t\tif g := IsASCII_scalar(asciiIn); g != wantA {{ t.Fatalf("IsASCII_scalar(%d)=%v want %v", n, g, wantA) }}
\t\tif g := IsASCII_neon(asciiIn); g != wantA {{ t.Fatalf("IsASCII_neon(%d)=%v want %v", n, g, wantA) }}
\t\tif hostHasSVE {{
\t\t\tif g := IsASCII_sve(asciiIn); g != wantA {{ t.Fatalf("IsASCII_sve(%d)=%v want %v", n, g, wantA) }}
\t\t}}
\t\tc1(); c2(); c3(); c4()
\t}}

\t// u64-sum + xxhash64 (WriteBlocksXXH64 returns bytes consumed, multiple of 32)
\tu := make([]uint64, 137)
\tfor i := range u {{ u[i] = uint64(i)*0x9e3779b97f4a7c15 + 1 }}
\twantS := refSumU64(u)
\tif g := SumU64_scalar(u); g != wantS {{ t.Fatalf("SumU64_scalar=%d want %d", g, wantS) }}
\tif g := SumU64_neon(u); g != wantS {{ t.Fatalf("SumU64_neon=%d want %d", g, wantS) }}
\tif hostHasSVE {{
\t\tif g := SumU64_sve(u); g != wantS {{ t.Fatalf("SumU64_sve=%d want %d", g, wantS) }}
\t}}

\tbuf := make([]byte, 137)
\tfor i := range buf {{ buf[i] = byte(i * 7) }}
\tgBuf, cBuf := allocGuardTrailing(t, buf)
\tv := [4]uint64{{1, 2, 3, 4}}
\tconsumed := WriteBlocksXXH64_scalar(&v, gBuf)
\tcBuf()
\tif consumed != 128 {{
\t\tt.Fatalf("WriteBlocksXXH64 consumed=%d want 128", consumed)
\t}}
\tfor _, sz := range []int{{0, 1, 3, 4, 7, 8, 15, 16, 17, 31, 32, 33, 63, 64, 65, 513, 4097}} {{
\t\txin := make([]byte, sz)
\t\trng.Read(xin)
\t\tgx, cx := allocGuardTrailing(t, xin)
\t\tgotX := Sum64XXH64_scalar(gx)
\t\tcx()
\t\twantXXH := refXXH64(xin)
\t\tif gotX != wantXXH {{
\t\t\tt.Fatalf("Sum64XXH64_scalar(%d)=%#x want %#x", sz, gotX, wantXXH)
\t\t}}
\t}}
}}

func TestBatchLargeStateMachineDiffAndGuardPage(t *testing.T) {{
\trng := rand.New(rand.NewSource(99))
\tfor _, sz := range []int{{0, 1, 17, 63, 257, 2048}} {{
\t\tsrc := make([]byte, sz)
\t\trng.Read(src)
\t\tgSrc, c1 := allocGuardTrailing(t, src)
\t\tdefer c1()
\t\tdcap := sz*4 + 64
\t\tdstAsm := make([]byte, dcap)
\t\tdstRef := make([]byte, dcap)

\t\tvariants := []struct {{
\t\t\tsafe, lte56 int
\t\t\tfn          func(*smCtx) int64
\t\t}}{{
\t\t\t{{1, 0, SMExecSafe64}},
\t\t\t{{1, 1, SMExecSafe56}},
\t\t\t{{0, 0, SMExecUnsafe64}},
\t\t\t{{0, 1, SMExecUnsafe56}},
\t\t}}
\t\tfor _, vr := range variants {{
\t\t\tfor i := range dstAsm {{ dstAsm[i] = 0; dstRef[i] = 0 }}
\t\t\twantN, wantAcc := refSM(src, dstRef, vr.safe, vr.lte56)
\t\t\tvar srcPtr, dstPtr *byte
\t\t\tif len(gSrc) > 0 {{ srcPtr = &gSrc[0] }}
\t\t\tif len(dstAsm) > 0 {{ dstPtr = &dstAsm[0] }}
\t\t\tctx := smCtx{{src: srcPtr, srcLen: uint64(len(gSrc)), dst: dstPtr, dstCap: uint64(len(dstAsm))}}
\t\t\tgotN := vr.fn(&ctx)
\t\t\tif gotN != wantN || ctx.written != uint64(wantN) || ctx.checksum != wantAcc {{
\t\t\t\tt.Fatalf("variant(safe=%d,lte56=%d,sz=%d): got (%d,%d,%#x) want (%d,%#x)",
\t\t\t\t\tvr.safe, vr.lte56, sz, gotN, ctx.written, ctx.checksum, wantN, wantAcc)
\t\t\t}}
\t\t\tif !bytes.Equal(dstAsm[:gotN], dstRef[:wantN]) {{
\t\t\t\tt.Fatalf("variant(safe=%d,lte56=%d,sz=%d) dst bytes mismatch", vr.safe, vr.lte56, sz)
\t\t\t}}
\t\t}}
\t}}
}}

func TestBatchLargeStateMachineGCPreemptionStress(t *testing.T) {{
\trng := rand.New(rand.NewSource(7))
\tsrc := make([]byte, 512)
\trng.Read(src)
\twantDst := make([]byte, 4096)
\twantN, wantAcc := refSM(src, wantDst, 1, 1)

\tvar wg sync.WaitGroup
\tfor g := 0; g < 8; g++ {{
\t\twg.Add(1)
\t\tgo func() {{
\t\t\tdefer wg.Done()
\t\t\tdst := make([]byte, 4096)
\t\t\tfor iter := 0; iter < 1500; iter++ {{
\t\t\t\tif iter%100 == 0 {{
\t\t\t\t\truntime.GC()
\t\t\t\t}}
\t\t\t\tctx := smCtx{{src: &src[0], srcLen: uint64(len(src)), dst: &dst[0], dstCap: uint64(len(dst))}}
\t\t\t\tgotN := SMExecSafe56(&ctx)
\t\t\t\tif gotN != wantN || ctx.checksum != wantAcc {{
\t\t\t\t\tpanic("GC preemption state corruption in SMExecSafe56")
\t\t\t\t}}
\t\t\t}}
\t\t}}()
\t}}
\twg.Wait()
}}
''',
        encoding="utf-8",
    )

    go_runs = {}
    for label, gbin in sorted(go_bins.items()):
        env = dict(os.environ)
        env.pop("GOROOT", None)
        rv = subprocess.run([gbin, "vet", "./..."], cwd=str(gomod_dir), env=env, capture_output=True, text=True, timeout=180)
        if rv.returncode != 0:
            return {"passed": False, "stage": f"{label}-vet", "stdout": rv.stdout, "stderr": rv.stderr}

        test_args = [gbin, "test", "-v"]
        if label != "go1.16":
            test_args += ["-race", f"-cpuprofile={work_dir / 'sm_cpu.out'}"]
        test_args.append("./...")
        rt = subprocess.run(test_args, cwd=str(gomod_dir), env=env, capture_output=True, text=True, timeout=300)
        if rt.returncode != 0:
            return {"passed": False, "stage": f"{label}-test", "stdout": rt.stdout, "stderr": rt.stderr}
        go_runs[label] = "PASS"

    return {
        "passed": True,
        "compiled_standard_kernel_tiers": compiled_tiers,
        "batch_variants": batch_meta["variant_count"],
        "batch_total_words": batch_meta["total_words"],
        "go_runs": go_runs,
    }


def main():
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest="cmd", required=True)

    p_int = sub.add_parser("integrity")
    p_int.add_argument("--assets", type=Path, default=None)

    p_lnk = sub.add_parser("links-and-refs")
    p_lnk.add_argument("--skill", type=Path, default=None)

    p_rem = sub.add_parser("remote-verify")
    p_rem.add_argument("--work-dir", type=Path, required=True)
    p_rem.add_argument("--skill", type=Path, default=None)
    p_rem.add_argument("--fixtures", type=Path, default=HERE / "fixtures")

    a = p.parse_args()
    if a.cmd == "integrity":
        res = check_integrity(a.assets or common.skill_assets())
    elif a.cmd == "links-and-refs":
        res = check_links_and_refs(a.skill or common.skill_root())
    else:
        res = run_remote_verify(a.skill or common.skill_root(), a.fixtures, a.work_dir)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get("passed") else 1


if __name__ == "__main__":
    raise SystemExit(main())
