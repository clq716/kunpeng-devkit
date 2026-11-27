#!/usr/bin/env python3
"""Host-contract gate: verify a recipe's assumptions against the actual host
before wiring (SKILL-09/10 — run at stage 4 wiring, after compose).

Usage:
  plan9_host_contract.py --recipe <recipe.json> --project-root <PROJECT_ROOT> [--keep-probe]

Checks (from the recipe's optional `host_contract` section):
  Gate-2  required_symbols / required_files exist in the host source
  Gate-1  declared struct field offsets match the host's real layout
          (a temporary probe *_test.go is generated inside the target package
           printing unsafe.Offsetof values, executed with `go test`, removed
           afterwards unless --keep-probe)

Exit code 0 = contract holds; 1 = mismatch/missing (wiring must stop);
2 = probe could not run (environment).

The probe requires the host module to compile with its own toolchain — this
gate is a stage-4 activity, never run in stage 2 (no-build boundary).
"""
import argparse
import json
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile

PROBE_TEST_NAME = "TestHostContractProbeZZ"


def fail(msg):
    print(f"HOST_CONTRACT_FAIL: {msg}")
    sys.exit(1)


def gate_symbols(contract, root: pathlib.Path):
    missing = []
    for sym in contract.get("required_symbols", []):
        pat = rf"(func|var|const|type)\s+(\([^)]*\)\s*)?{re.escape(sym)}\b|{re.escape(sym)}\s*="
        proc = subprocess.run(
            ["grep", "-rnE", "--include=*.go", pat, str(root)],
            capture_output=True, text=True)
        if proc.returncode != 0:
            missing.append(sym)
    for rel in contract.get("required_files", []):
        if not (root / rel).is_file():
            missing.append(f"file:{rel}")
    return missing


def gate_layouts(contract, root: pathlib.Path, keep_probe: bool):
    structs = contract.get("structs") or {}
    if not structs:
        return None  # nothing to assert
    # group by package dir: the probe file must live in the same package as the type
    pkg_dirs = {}
    for name in structs:
        pkg = structs[name].get("package")
        if not pkg:
            fail(f"structs.{name}.package 未声明（探针需写入宿主对应包目录）")
        d = root / pkg
        if not d.is_dir():
            fail(f"structs.{name}.package={pkg} 目录不存在于 {root}")
        pkg_dirs[pkg] = d

    verdicts = []
    tmp_files = []
    for pkg, d in pkg_dirs.items():
        body = []
        for name, spec in structs.items():
            if spec["package"] != pkg:
                continue
            typ = spec["type"]
            for field, want in (spec.get("fields") or {}).items():
                body.append(f'\tfmt.Printf("OFFSET {name}.{field}=%d\\n",')
                body.append(f'\t\tunsafe.Offsetof({typ}{{}}.{field}))')
        src = "\n".join(
            ["package " + _pkg_name(d), "", "import (", '\t"fmt"', '\t"testing"', '\t"unsafe"', ")", "",
             f"func {PROBE_TEST_NAME}(t *testing.T) {{"] + body + ["}", ""])
        pf = d / "zz_host_contract_probe_test.go"
        pf.write_text(src)
        tmp_files.append(pf)
        proc = subprocess.run(["go", "test", "-run", PROBE_TEST_NAME, "-count=1", "-v", "./" + pkg],
                              cwd=root, capture_output=True, text=True)
        out = proc.stdout
        probe_err = (proc.stderr or "").strip().splitlines()
        for name, spec in structs.items():
            if spec["package"] != pkg:
                continue
            for field, want in (spec.get("fields") or {}).items():
                m = re.search(rf"OFFSET {re.escape(name)}.{re.escape(field)}=(\d+)", out)
                verdicts.append((f"{name}.{field}", int(want), int(m.group(1)) if m else None, pkg,
                                 probe_err[-2:] if not m else []))
    if not keep_probe:
        for pf in tmp_files:
            pf.unlink(missing_ok=True)
    return verdicts


def _pkg_name(d: pathlib.Path):
    # package clause of an existing .go file in the dir
    for g in sorted(d.glob("*.go")):
        m = re.search(r"(?m)^package\s+(\w+)", g.read_text(errors="ignore"))
        if m:
            return m.group(1)
    return d.name


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--recipe", required=True)
    ap.add_argument("--project-root", required=True)
    ap.add_argument("--keep-probe", action="store_true")
    a = ap.parse_args()

    recipe = json.loads(pathlib.Path(a.recipe).read_text())
    contract = recipe.get("host_contract")
    if not contract:
        print("HOST_CONTRACT_SKIP: recipe 无 host_contract 声明（不做宿主核对）")
        return
    root = pathlib.Path(a.project_root).resolve()
    if not root.is_dir():
        fail(f"PROJECT_ROOT 不存在: {root}")

    missing = gate_symbols(contract, root)
    if missing:
        fail("宿主缺失声明符号/文件（SKILL-10 类，接线前必须解决或修改配方声明）: " + ", ".join(missing))
    print("GATE2_SYMBOLS: OK")

    verdicts = gate_layouts(contract, root, a.keep_probe)
    if verdicts is None:
        print("GATE1_LAYOUT: 无布局声明，跳过")
    else:
        bad = [(n, w, g) for n, w, g, *_ in verdicts if g != w]
        for n, want, got, pkg, err in verdicts:
            if got is None:
                print(f"GATE1_LAYOUT: {n} 探针无输出（预期 {want}，包 {pkg}）"
                      + ("；探针尾部错误: " + " | ".join(err) if err else ""))
            else:
                print(f"GATE1_LAYOUT: {n} want={want} got={got} {'OK' if got == want else 'MISMATCH'}")
        if bad:
            fail("布局断言失败（SKILL-01 类）——按上方 MISMATCH 修正配方模板偏移或 host_contract 声明后重跑")
    print("HOST_CONTRACT_OK")


if __name__ == "__main__":
    main()
