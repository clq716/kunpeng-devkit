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


def run_layout_probe(contract, root: pathlib.Path, keep_probe: bool):
    """Probe the host's real struct layouts. Returns {name.field: offset} for
    every declared struct field; fields the probe could not measure (compile
    failure — the field does not exist on this host) are absent from the dict,
    with failures listed in the second return value."""
    structs = contract.get("structs") or {}
    if not structs:
        return {}, []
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

    got = {}
    failures = []
    tmp_files = []
    for pkg, d in pkg_dirs.items():
        body = []
        wanted = []
        for name, spec in structs.items():
            if spec["package"] != pkg:
                continue
            typ = spec["type"]
            for field in (spec.get("fields") or {}):
                wanted.append((name, field))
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
        for name, field in wanted:
            m = re.search(rf"OFFSET {re.escape(name)}.{re.escape(field)}=(\d+)", out)
            if m:
                got[f"{name}.{field}"] = int(m.group(1))
            else:
                failures.append((f"{name}.{field}", probe_err[-2:] if probe_err else ["no probe output"]))
    if not keep_probe:
        for pf in tmp_files:
            pf.unlink(missing_ok=True)
    return got, failures


def _pkg_name(d: pathlib.Path):
    # package clause of an existing .go file in the dir
    for g in sorted(d.glob("*.go")):
        m = re.search(r"(?m)^package\s+(\w+)", g.read_text(errors="ignore"))
        if m:
            return m.group(1)
    return d.name


def gate_layouts(contract, root: pathlib.Path, keep_probe: bool):
    """Verify mode: probe the host and compare against the declared offsets."""
    structs = contract.get("structs") or {}
    if not structs:
        return None  # nothing to assert
    got, failures = run_layout_probe(contract, root, keep_probe)
    verdicts = []
    for name, spec in structs.items():
        for field, want in (spec.get("fields") or {}).items():
            key = f"{name}.{field}"
            g = got.get(key)
            err = next((e for k, e in failures if k == key), ["no probe output"]) if g is None else []
            verdicts.append((key, int(want), g, spec["package"], err))
    return verdicts


def probe_bindings(contract, root: pathlib.Path, keep_probe: bool):
    """Probe mode for per-host derivation (V2): emit KEY=VALUE lines for the
    recipe's layout_bindings (KEY → struct.field), ready for
    `plan9_recipe_gen.py compose --binding`. A missing field is a hard stop —
    compose would otherwise render an unbound placeholder."""
    bindings = contract.get("layout_bindings") or {}
    if not bindings:
        print("PROBE_SKIP: recipe 无 layout_bindings（无 per-host 派生占位符）")
        return
    # structs declarations carry package/type; bindings reference them
    struct_names = {b["struct"] for b in bindings.values()}
    probe_contract = {"structs": {n: s for n, s in (contract.get("structs") or {}).items() if n in struct_names}}
    for n in struct_names:
        if n not in probe_contract["structs"]:
            fail(f"layout_bindings 引用的 struct {n!r} 未在 host_contract.structs 声明")
    got, failures = run_layout_probe(probe_contract, root, keep_probe)
    for key, spec in bindings.items():
        ref = f"{spec['struct']}.{spec['field']}"
        if ref not in got:
            _, err = next(((k, e) for k, e in failures if k == ref), (ref, ["no probe output"]))
            fail(f"layout_bindings.{key}: 宿主无 {ref}（探针错误: {' | '.join(err)}）——该字段在此宿主上不存在，per-host 派生无法进行")
        print(f"{key}={got[ref]}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("mode", nargs="?", choices=["verify", "probe"], default="verify",
                    help="verify=接线前契约核对（默认）；probe=按 layout_bindings 输出 KEY=VALUE 渲染绑定（V2 per-host 派生）")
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

    if a.mode == "probe":
        probe_bindings(contract, root, a.keep_probe)
        return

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
