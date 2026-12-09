#!/usr/bin/env python3
"""Remote Kunpeng 920B (ARM64 + SVE) static cross-compile & execution verifier.

Compiles kernel C tiers on the host via c2plan9.py + `CGO_ENABLED=0 GOOS=linux
GOARCH=arm64 go test -c` into a single static ARM64 ELF binary, pushes it via
SCP to /tmp/kp-verify-<run-id>/ on the remote ARM64 host, runs full multi-tier
bit-exact differential checks, PROT_NONE guard-page checks, and lightweight ABBA
benchmarks, then cleans up the remote temp directory.

Supports:
  1. --staging-dir <DIR>: verify candidate kernel(s) (and new-vs-old ABBA if
     upgrading an existing kernel tier).
  2. --verify-existing: batch-verify all existing kernels in --target-skill.
  3. --local-build-only: verify cross-compilation to ARM64 ELF without SSH.

Host address and SSH key are never hardcoded; pass via CLI or env vars
(KP_ARM64_HOST, KP_ARM64_SSH_KEY).
Python 3.9+ stdlib only.
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Any, Dict, List, Optional, Tuple
import uuid

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))

import oracle_extractor  # noqa: E402
import target_bridge  # noqa: E402

SSH_TRANSIENT_PATTERNS = (
    "connection timed out",
    "connection reset",
    "broken pipe",
    "network is unreachable",
    "could not resolve",
    "kex_exchange_identification",
    "connection closed by remote host",
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _rewrite_go_sig_name(go_sig: str, new_name: str) -> str:
    m = re.match(r"^(func\s+)([A-Za-z_][A-Za-z0-9_]*)(\s*\(.*)$", go_sig.strip())
    if not m:
        raise ValueError(f"Cannot rewrite go_sig function name: {go_sig}")
    return f"{m.group(1)}{new_name}{m.group(3)}"


def _resolve_ssh_key(raw_key: Optional[str]) -> Optional[Path]:
    val = (raw_key or os.environ.get("KP_ARM64_SSH_KEY", "")).strip()
    if not val:
        return None
    p = Path(val).expanduser()
    if p.is_file():
        return p.resolve()
    # Support user passing a Windows path whose basename exists under ~/.ssh/
    base = val.replace("\\", "/").split("/")[-1]
    if base:
        cand = Path.home() / ".ssh" / base
        if cand.is_file():
            return cand.resolve()
    raise FileNotFoundError(f"SSH key not found: {val}")


def _go_slice_elem_type(ptype: str) -> str:
    return ptype[2:]


def _go_typed_slice_from_bytes(var_bytes: str, ptype: str) -> str:
    if ptype in ("[]byte", "[]uint8"):
        return var_bytes
    elem = _go_slice_elem_type(ptype)
    sz = {"int8": 1, "uint16": 2, "int16": 2, "uint32": 4, "int32": 4, "uint64": 8, "int64": 8, "float32": 4, "float64": 8}[elem]
    return f"func() []{elem} {{ if len({var_bytes}) == 0 {{ return nil }}; return unsafe.Slice((*{elem})(unsafe.Pointer(&{var_bytes}[0])), len({var_bytes})/{sz}) }}()"


def _elem_byte_size(ptype: str) -> int:
    mapping = {
        "[]byte": 1,
        "[]uint8": 1,
        "[]int8": 1,
        "[]uint16": 2,
        "[]int16": 2,
        "[]uint32": 4,
        "[]int32": 4,
        "[]uint64": 8,
        "[]int64": 8,
        "[]float32": 4,
        "[]float64": 8,
    }
    if ptype not in mapping:
        raise ValueError(f"Unsupported slice type for ARM64 test generator: {ptype}")
    return mapping[ptype]


def _gen_kernel_verify_go_func(
    k_idx: int,
    kid: str,
    meta: Dict[str, Any],
    tier_go_names: Dict[str, str],
    challenge_old_go_names: Optional[Dict[str, str]] = None,
) -> str:
    parsed = oracle_extractor.parse_go_sig(meta["go_sig"])
    params = parsed["params"]
    ret_type = parsed["return_type"]
    tiers_meta = meta["tiers"]
    tier_order = [t for t in meta.get("default_tier_order", list(tiers_meta.keys())) if t in tier_go_names]
    for t in tier_go_names:
        if t not in tier_order:
            tier_order.append(t)

    base_tier = "scalar" if "scalar" in tier_go_names else tier_order[0]
    base_fn = tier_go_names[base_tier]
    is_float_ret = ret_type in ("float32", "float64")
    has_slice = any(p["type"].startswith("[]") for p in params)
    has_dst_slice = any(p["type"].startswith("[]") and p["name"].lower() in ("dst", "out", "output") for p in params)
    has_inout_arr = any(p["type"].startswith("*[") and p["name"].lower() in ("v", "state", "h", "acc") for p in params)

    def _emit_arg_prep(prefix: str, use_guard: bool, n_expr: str, seed_expr: str, dst_mult: int = 1) -> Tuple[List[str], List[str], List[str], List[str]]:
        setup: List[str] = []
        args: List[str] = []
        outputs: List[Tuple[str, str]] = []
        cleanup: List[str] = []
        for idx, p in enumerate(params):
            pname = p["name"].lower()
            ptype = p["type"]
            vname = f"{prefix}_a{idx}"
            if ptype.startswith("[]"):
                esize = _elem_byte_size(ptype)
                is_dst = pname in ("dst", "out", "output")
                mult = dst_mult if (is_dst and esize == 1) else 1
                cnt_var = f"{prefix}_cnt{idx}"
                setup.append(f"{cnt_var} := ({n_expr}) * {mult}")
                if use_guard:
                    gvar = f"{prefix}_g{idx}"
                    setup.append(f"{gvar}, err := allocGuarded({cnt_var}*{esize} + 64)")
                    setup.append(f"if err != nil {{ return fmt.Errorf(\"mmap: %w\", err) }}")
                    cleanup.append(f"{gvar}.free()")
                    bvar = f"{prefix}_raw{idx}"
                    setup.append(
                        f"var {bvar} []byte; if alignTail {{ {bvar} = {gvar}.tailSlice({cnt_var}*{esize}) }} else {{ {bvar} = {gvar}.headSlice({cnt_var}*{esize}) }}"
                    )
                else:
                    bvar = f"{prefix}_raw{idx}"
                    setup.append(f"{bvar} := make([]byte, {cnt_var}*{esize})")
                if not is_dst:
                    if ptype == "[]float32":
                        setup.append(f"{vname} := {_go_typed_slice_from_bytes(bvar, ptype)}")
                        setup.append(f"for i := range {vname} {{ {vname}[i] = float32(int((i+{seed_expr}+{idx})%19)-9) * 0.25 }}")
                    elif ptype == "[]float64":
                        setup.append(f"{vname} := {_go_typed_slice_from_bytes(bvar, ptype)}")
                        setup.append(f"for i := range {vname} {{ {vname}[i] = float64(int((i+{seed_expr}+{idx})%19)-9) * 0.25 }}")
                    else:
                        setup.append(
                            f"for i := range {bvar} {{ if patternMode == 1 {{ {bvar}[i] = byte(0x20 + ((i*131 + {seed_expr}*17) % 95)) }} else {{ {bvar}[i] = byte((i*131 + {seed_expr}*17 + {idx}*31) ^ 0x5A) }} }}"
                        )
                        setup.append(
                            f"if patternMode == 1 && len({bvar}) > 0 && ({seed_expr}%2 == 1) && {idx} == 1 {{ {bvar}[len({bvar})-1] ^= 0x01 }}"
                        )
                        setup.append(f"{vname} := {_go_typed_slice_from_bytes(bvar, ptype)}")
                else:
                    setup.append(f"for i := range {bvar} {{ {bvar}[i] = 0xCC }}")
                    setup.append(f"{vname} := {_go_typed_slice_from_bytes(bvar, ptype)}")
                    outputs.append((vname, ptype))
                args.append(vname)
            elif ptype.startswith("*["):
                m_arr = re.match(r"^\*\[(\d+)\](.+)$", ptype)
                arr_n = int(m_arr.group(1))
                elem = m_arr.group(2)
                setup.append(f"var {vname}Val [{arr_n}]{elem}")
                setup.append(f"for i := range {vname}Val {{ {vname}Val[i] = {elem}((i*17 + {seed_expr} + {idx}*7) & 0xFF) }}")
                setup.append(f"{vname} := &{vname}Val")
                args.append(vname)
                if has_inout_arr and pname in ("v", "state", "h", "acc"):
                    outputs.append((vname, ptype))
            elif ptype in ("byte", "uint8"):
                setup.append(f"{vname} := byte(({seed_expr}*29 + {idx}*13 + 0x5A) & 0xFF)")
                args.append(vname)
            elif ptype == "int8":
                setup.append(f"{vname} := int8(({seed_expr}*17 + {idx}) % 120)")
                args.append(vname)
            elif ptype in ("uint16", "uint32", "int32", "uint64", "int", "int64"):
                if not has_slice:
                    setup.append(f"{vname} := {ptype}(0); if {n_expr} > 0 {{ {vname} = {ptype}(uint64(1) << (uint({n_expr}) % 63)) | {ptype}({seed_expr}) }}")
                else:
                    setup.append(f"{vname}_raw := uint64(0x12345678) ^ uint64({seed_expr})")
                    setup.append(f"{vname} := {ptype}({vname}_raw)")
                args.append(vname)
            elif ptype in ("float32", "float64"):
                setup.append(f"{vname} := {ptype}(1.5)")
                args.append(vname)
            else:
                raise ValueError(f"Unsupported param type {ptype} in {kid}")
        return setup, args, outputs, cleanup

    def _emit_compare(ref_prefix: str, cand_prefix: str, outputs: List[Tuple[str, str]]) -> List[str]:
        cmp_lines: List[str] = []
        if ret_type:
            if ret_type == "float32":
                cmp_lines.append(
                    f"if !approxF32(refRet, candRet, 1e-4) {{ return fmt.Errorf(\"ret mismatch at n=%d: ref=%v cand=%v\", n, refRet, candRet) }}"
                )
            elif ret_type == "float64":
                cmp_lines.append(
                    f"if !approxF64(refRet, candRet, 1e-9) {{ return fmt.Errorf(\"ret mismatch at n=%d: ref=%v cand=%v\", n, refRet, candRet) }}"
                )
            else:
                cmp_lines.append(
                    f"if refRet != candRet {{ return fmt.Errorf(\"ret mismatch at n=%d: ref=%v cand=%v\", n, refRet, candRet) }}"
                )
        for vname, ptype in outputs:
            cand_v = vname.replace(ref_prefix, cand_prefix, 1)
            if ptype == "[]float32":
                cmp_lines.append(
                    f"for i := range {vname} {{ if !approxF32({vname}[i], {cand_v}[i], 1e-5) {{ return fmt.Errorf(\"out[%d] mismatch at n=%d\", i, n) }} }}"
                )
            elif ptype == "[]float64":
                cmp_lines.append(
                    f"for i := range {vname} {{ if !approxF64({vname}[i], {cand_v}[i], 1e-10) {{ return fmt.Errorf(\"out[%d] mismatch at n=%d\", i, n) }} }}"
                )
            elif ptype.startswith("*["):
                cmp_lines.append(
                    f"if *{vname} != *{cand_v} {{ return fmt.Errorf(\"state mismatch at n=%d\", n) }}"
                )
            else:
                cmp_lines.append(
                    f"for i := range {vname} {{ if {vname}[i] != {cand_v}[i] {{ return fmt.Errorf(\"out[%d] mismatch at n=%d: ref=%v cand=%v\", i, n, {vname}[i], {cand_v}[i]) }} }}"
                )
        return cmp_lines

    lines: List[str] = [
        f"func verifyKernel_{k_idx}(feats map[string]bool) kernelReport {{",
        f"\trep := kernelReport{{KernelID: {json.dumps(kid)}, OK: true, DefaultTier: {json.dumps(meta.get('default_tier', base_tier))}}}",
    ]

    # Define invoke helper for differential + guard checks
    ref_setup, ref_args, ref_outs, ref_clean = _emit_arg_prep("ref", True, "n", "seed", dst_mult=2 if has_dst_slice else 1)
    cand_setup, cand_args, _, cand_clean = _emit_arg_prep("cand", True, "n", "seed", dst_mult=2 if has_dst_slice else 1)
    cmp_lines = _emit_compare("ref", "cand", ref_outs)

    # Function type for passing tier callables
    param_type_sig = ", ".join(p["type"] for p in params)
    fn_type = f"func({param_type_sig}) {ret_type}".strip()

    lines.append(f"\tcheckTier := func(candFn {fn_type}) error {{")
    lengths = "[...]int{0, 1, 2, 3, 7, 15, 16, 17, 31, 32, 33, 63, 64, 65, 127, 128, 257, 1024}" if has_slice else "[...]int{0, 1, 2, 7, 15, 31, 62, 63}"
    lines.append(f"\t\tlengths := {lengths}")
    lines.append("\t\tfor _, patternMode := range []int{0, 1} {")
    lines.append("\t\t\t_ = patternMode")
    lines.append("\t\tfor _, alignTail := range []bool{true, false} {")
    lines.append("\t\t\t_ = alignTail")
    lines.append("\t\t\tfor si, n := range lengths {")
    lines.append("\t\t\t\tseed := si + 1")
    for s in ref_setup:
        lines.append("\t\t\t\t" + s)
    for s in cand_setup:
        lines.append("\t\t\t\t" + s)
    if ret_type:
        lines.append(f"\t\t\t\trefRet := {base_fn}({', '.join(ref_args)})")
        lines.append(f"\t\t\t\tcandRet := candFn({', '.join(cand_args)})")
    else:
        lines.append(f"\t\t\t\t{base_fn}({', '.join(ref_args)})")
        lines.append(f"\t\t\t\tcandFn({', '.join(cand_args)})")
    lines.append("\t\t\t\tvar cmpErr error")
    for cl in cmp_lines:
        # Rewrite `return fmt.Errorf(...)` to capture error before freeing guarded buffers
        rewritten = cl.replace("return fmt.Errorf(", "cmpErr = fmt.Errorf(")
        lines.append("\t\t\t\tif cmpErr == nil { " + rewritten + " }")
    for c in ref_clean + cand_clean:
        lines.append("\t\t\t\t" + c)
    lines.append("\t\t\t\tif cmpErr != nil { return cmpErr }")
    lines.append("\t\t\t}")
    lines.append("\t\t}")
    lines.append("\t\t}")
    lines.append("\t\treturn nil")
    lines.append("\t}")

    # Benchmark helper (ABBA vs baseline tier)
    b_setup, b_args, _, _ = _emit_arg_prep("bm", False, "n", "2", dst_mult=2 if has_dst_slice else 1)
    bench_sizes = "[...]int{64, 1024, 16384}" if has_slice else "[...]int{63}"
    lines.append(f"\tbenchTier := func(candFn {fn_type}, baseFn {fn_type}) (map[string]float64, map[string]float64) {{")
    lines.append("\t\tpatternMode := 1")
    lines.append("\t\t_ = patternMode")
    lines.append("\t\tnsMap := map[string]float64{}")
    lines.append("\t\tspMap := map[string]float64{}")
    lines.append(f"\t\tfor _, n := range {bench_sizes} {{")
    for s in b_setup:
        lines.append("\t\t\t" + s)
    lines.append(f"\t\t\tbaseNs, candNs := runABBA(func() {{ _ = 0; {('_ = ' if ret_type else '')}baseFn({', '.join(b_args)}) }}, func() {{ _ = 0; {('_ = ' if ret_type else '')}candFn({', '.join(b_args)}) }})")
    lines.append('\t\t\tk := fmt.Sprintf("%d", n)')
    lines.append("\t\t\tnsMap[k] = math.Round(candNs*100) / 100")
    lines.append("\t\t\tif candNs > 0 { spMap[k] = math.Round((baseNs/candNs)*1000) / 1000 }")
    lines.append("\t\t}")
    lines.append("\t\treturn nsMap, spMap")
    lines.append("\t}")

    # Emit check for each tier
    for tname in tier_order:
        tfn = tier_go_names[tname]
        reqs = tiers_meta[tname].get("requires") or []
        req_checks = [f'!feats[{json.dumps(r.lower())}]' for r in reqs if r.lower() not in ("", "asimd", "neon")]
        lines.append("\t{")
        lines.append(f"\t\ttp := tierPerf{{Tier: {json.dumps(tname)}}}")
        if req_checks:
            lines.append(f"\t\tif {' || '.join(req_checks)} {{")
            lines.append("\t\t\ttp.Skipped = true")
            lines.append(f"\t\t\ttp.SkipWhy = {json.dumps('missing cpu feature: ' + ','.join(reqs))}")
            lines.append("\t\t} else {")
            indent = "\t\t\t"
        else:
            indent = "\t\t"
        lines.append(f"{indent}if err := checkTier({tfn}); err != nil {{")
        lines.append(f"{indent}\ttp.Error = err.Error()")
        lines.append(f"{indent}\trep.OK = false")
        lines.append(f"{indent}}} else {{")
        lines.append(f"{indent}\ttp.DiffOK = true")
        lines.append(f"{indent}\ttp.GuardOK = true")
        lines.append(f"{indent}\ttp.NsPerOp, tp.Speedup = benchTier({tfn}, {base_fn})")
        if challenge_old_go_names and tname in challenge_old_go_names:
            old_fn = challenge_old_go_names[tname]
            lines.append(f"{indent}\t_, oldSp := benchTier({tfn}, {old_fn})")
            lines.append(f"{indent}\tfor k, v := range oldSp {{ tp.Speedup[\"vs_old_\"+k] = v }}")
        lines.append(f"{indent}}}")
        if req_checks:
            lines.append("\t\t}")
        lines.append("\t\trep.Tiers = append(rep.Tiers, tp)")
        lines.append("\t}")

    lines.append("\treturn rep")
    lines.append("}")
    return "\n".join(lines)


def _compile_kernel_set_to_arm64_test_bin(
    kernel_specs: List[Dict[str, Any]],
    target_skill: Path,
    build_dir: Path,
    include_dirs: List[Path],
    go_bin: str,
    clang_bin: Optional[str] = None,
    objdump_bin: Optional[str] = None,
    workers: int = 8,
) -> Dict[str, Any]:
    pkg_dir = build_dir / "arm64verify"
    pkg_dir.mkdir(parents=True, exist_ok=True)
    (pkg_dir / "go.mod").write_text("module kpverify\n\ngo 1.21\n", encoding="utf-8")

    compile_jobs: List[Tuple[int, str, str, Path, str, str, bool, Path, Path]] = []
    tier_go_maps: Dict[int, Dict[str, str]] = {}
    old_go_maps: Dict[int, Dict[str, str]] = {}

    for k_idx, spec in enumerate(kernel_specs):
        meta = spec["meta"]
        kdir = spec["dir"]
        tier_go_maps[k_idx] = {}
        for tname, tinfo in meta["tiers"].items():
            go_fn = f"K{k_idx}_{re.sub(r'[^A-Za-z0-9]', '_', tname)}"
            tier_go_maps[k_idx][tname] = go_fn
            rewritten_sig = _rewrite_go_sig_name(meta["go_sig"], go_fn)
            compile_jobs.append(
                (
                    k_idx,
                    meta["id"],
                    tname,
                    kdir / tinfo["src"],
                    rewritten_sig,
                    tinfo["march"],
                    bool(tinfo.get("no_vectorize", False)),
                    pkg_dir / f"{go_fn}_arm64.s",
                    pkg_dir / f"{go_fn}_arm64.go",
                )
            )
        if spec.get("old_meta") and spec.get("old_dir"):
            old_go_maps[k_idx] = {}
            ometa = spec["old_meta"]
            odir = spec["old_dir"]
            for tname, tinfo in ometa["tiers"].items():
                if tname not in meta["tiers"]:
                    continue
                go_fn = f"K{k_idx}_OLD_{re.sub(r'[^A-Za-z0-9]', '_', tname)}"
                old_go_maps[k_idx][tname] = go_fn
                rewritten_sig = _rewrite_go_sig_name(ometa["go_sig"], go_fn)
                compile_jobs.append(
                    (
                        k_idx,
                        ometa["id"] + ":old",
                        tname,
                        odir / tinfo["src"],
                        rewritten_sig,
                        tinfo["march"],
                        bool(tinfo.get("no_vectorize", False)),
                        pkg_dir / f"{go_fn}_arm64.s",
                        pkg_dir / f"{go_fn}_arm64.go",
                    )
                )

    def _run_job(job: Tuple[int, str, str, Path, str, str, bool, Path, Path]) -> Optional[Dict[str, Any]]:
        _, kid, tname, src, sig, march, no_vec, out_s, out_go = job
        res = target_bridge.run_c2plan9(
            target_skill=target_skill,
            src_path=src,
            out_path=out_s,
            go_sig=sig,
            march=march,
            include_dirs=include_dirs,
            no_vectorize=no_vec,
            go_bin=go_bin,
            clang_bin=clang_bin,
            objdump_bin=objdump_bin,
            emit_go_decl=out_go,
            package_name="arm64verify",
        )
        if not res.get("ok"):
            return {"kernel_id": kid, "tier": tname, "error": res.get("error") or res.get("stderr") or "c2plan9 failed"}
        return None

    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        compile_failures = [r for r in pool.map(_run_job, compile_jobs) if r is not None]
    if compile_failures:
        return {"ok": False, "stage": "c2plan9_compile", "failures": compile_failures}

    # Render arm64_verify_test.go from template
    tmpl_path = target_bridge.harvester_root() / "templates" / "arm64_verify_test.go.tmpl"
    tmpl = tmpl_path.read_text(encoding="utf-8")

    gen_funcs: List[str] = []
    test_funcs: List[str] = [
        "func TestCPUProbe(t *testing.T) {",
        "\tfeats := readCPUFeatures()",
        "\tfeatList := make([]string, 0, len(feats))",
        "\tfor k := range feats { featList = append(featList, k) }",
        "\traw, _ := json.Marshal(map[string]any{\"arch\": runtime.GOARCH, \"cpu_features\": featList})",
        '\tfmt.Printf("KP_PROBE_JSON_BEGIN\\n%s\\nKP_PROBE_JSON_END\\n", string(raw))',
        "}",
    ]
    for k_idx, spec in enumerate(kernel_specs):
        gen_funcs.append(
            _gen_kernel_verify_go_func(
                k_idx,
                spec["meta"]["id"],
                spec["meta"],
                tier_go_maps[k_idx],
                challenge_old_go_names=old_go_maps.get(k_idx),
            )
        )
        test_funcs.append(
            "\n".join(
                [
                    f"func TestKernel_{k_idx}(t *testing.T) {{",
                    "\tfeats := readCPUFeatures()",
                    f"\tkrep := verifyKernel_{k_idx}(feats)",
                    "\traw, err := json.Marshal(krep)",
                    "\tif err != nil { t.Fatalf(\"marshal: %v\", err) }",
                    '\tfmt.Printf("KP_KERNEL_JSON_BEGIN\\n%s\\nKP_KERNEL_JSON_END\\n", string(raw))',
                    "\tif !krep.OK { t.Fatalf(\"kernel %s failed verification\", krep.KernelID) }",
                    "}",
                ]
            )
        )

    driver = "\n\n".join(gen_funcs + test_funcs)
    (pkg_dir / "arm64_verify_test.go").write_text(
        tmpl.replace("${GENERATED_TESTS}", driver), encoding="utf-8"
    )

    test_bin = build_dir / "kp_arm64_verify.test"
    env = dict(os.environ)
    env.update({"CGO_ENABLED": "0", "GOOS": "linux", "GOARCH": "arm64", "GOTOOLCHAIN": "local"})
    proc = subprocess.run(
        [go_bin, "test", "-c", "-o", str(test_bin), "."],
        cwd=pkg_dir,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=240,
    )
    if proc.returncode != 0 or not test_bin.is_file():
        return {
            "ok": False,
            "stage": "go_cross_compile",
            "returncode": proc.returncode,
            "stdout": proc.stdout[-800:],
            "stderr": proc.stderr[-1200:],
        }
    return {
        "ok": True,
        "binary": str(test_bin),
        "compiled_tiers": len(compile_jobs),
        "kernel_count": len(kernel_specs),
    }


def _is_transient_ssh_error(returncode: int, stderr: str) -> bool:
    if returncode == 255:
        return True
    low = (stderr or "").lower()
    return any(pat in low for pat in SSH_TRANSIENT_PATTERNS)


def _run_ssh_cmd_with_retry(
    cmd: List[str],
    timeout: int,
    retries: int = 3,
    backoff: Tuple[int, ...] = (2, 5, 10),
) -> subprocess.CompletedProcess[str]:
    last_proc: Optional[subprocess.CompletedProcess[str]] = None
    attempts = max(1, retries)
    for idx in range(attempts):
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=timeout)
        except subprocess.TimeoutExpired:
            proc = subprocess.CompletedProcess(cmd, 255, stdout="", stderr=f"SSH/SCP command timed out after {timeout}s")
        last_proc = proc
        if proc.returncode == 0 or not _is_transient_ssh_error(proc.returncode, proc.stderr):
            return proc
        if idx + 1 < attempts:
            wait_s = backoff[idx] if idx < len(backoff) else backoff[-1]
            time.sleep(wait_s)
    assert last_proc is not None
    return last_proc


def _run_remote_binary(
    test_bin: Path,
    kernel_specs: List[Dict[str, Any]],
    arm64_host: str,
    ssh_key: Optional[Path],
    timeout: int = 360,
) -> Dict[str, Any]:
    run_id = uuid.uuid4().hex[:10]
    remote_dir = f"/tmp/kp-verify-{run_id}"
    remote_bin = f"{remote_dir}/kp_arm64_verify.test"

    ssh_opts = [
        "-o",
        "BatchMode=yes",
        "-o",
        "StrictHostKeyChecking=accept-new",
        "-o",
        "ConnectTimeout=15",
    ]
    if ssh_key:
        ssh_opts.extend(["-i", str(ssh_key)])

    try:
        prep_cmd = (
            f"find /tmp -maxdepth 1 -type d -name 'kp-verify-*' -mmin +360 -exec rm -rf {{}} + 2>/dev/null || true; "
            f"mkdir -p {remote_dir}"
        )
        mk = _run_ssh_cmd_with_retry(["ssh", *ssh_opts, arm64_host, prep_cmd], timeout=30)
        if mk.returncode != 0:
            return {
                "ok": False,
                "stage": "ssh_connect",
                "stderr": mk.stderr.strip()[-600:],
            }

        cp = _run_ssh_cmd_with_retry(["scp", *ssh_opts, str(test_bin), f"{arm64_host}:{remote_bin}"], timeout=120)
        if cp.returncode != 0:
            return {"ok": False, "stage": "scp_upload", "stderr": cp.stderr.strip()[-600:]}

        # Run each kernel test in an isolated process so one crash (SIGSEGV/SIGILL)
        # never aborts remaining kernels and preserves the exact crashing top-of-stack.
        loop_script = (
            f"chmod +x {remote_bin}; "
            f"{remote_bin} -test.v -test.run '^TestCPUProbe$'; "
            f"for idx in {' '.join(str(i) for i in range(len(kernel_specs)))}; do "
            f"echo \"KP_ITEM_BEGIN $idx\"; "
            f"{remote_bin} -test.v -test.run \"^TestKernel_${{idx}}$\" 2>&1; "
            f"rc=$?; echo \"KP_ITEM_RC $idx $rc\"; "
            f"echo \"KP_ITEM_END $idx\"; "
            f"done"
        )
        exe = _run_ssh_cmd_with_retry(["ssh", *ssh_opts, arm64_host, loop_script], timeout=timeout)
        out = exe.stdout
        pm = re.search(r"KP_PROBE_JSON_BEGIN\s*(\{.*?\})\s*KP_PROBE_JSON_END", out, re.DOTALL)
        probe = json.loads(pm.group(1)) if pm else {"arch": "unknown", "cpu_features": []}

        kernels_out: List[Dict[str, Any]] = []
        passed = 0
        failed = 0
        for idx, spec in enumerate(kernel_specs):
            kid = spec["meta"]["id"]
            seg_m = re.search(
                rf"KP_ITEM_BEGIN {idx}\n(.*?)KP_ITEM_RC {idx} (\d+)\nKP_ITEM_END {idx}",
                out,
                re.DOTALL,
            )
            if not seg_m:
                failed += 1
                entry = {
                    "kernel_id": kid,
                    "ok": False,
                    "crash": True,
                    "error": "No output captured for kernel test process",
                    "tiers": [],
                }
                if spec.get("staging_dir"):
                    entry["staging_dir"] = spec["staging_dir"]
                kernels_out.append(entry)
                continue
            seg_text = seg_m.group(1)
            rc = int(seg_m.group(2))
            km = re.search(r"KP_KERNEL_JSON_BEGIN\s*(\{.*?\})\s*KP_KERNEL_JSON_END", seg_text, re.DOTALL)
            if km:
                krep = json.loads(km.group(1))
                krep["returncode"] = rc
                if spec.get("staging_dir"):
                    krep["staging_dir"] = spec["staging_dir"]
                if krep.get("ok") and rc == 0:
                    passed += 1
                else:
                    krep["ok"] = False
                    failed += 1
                kernels_out.append(krep)
            else:
                failed += 1
                head_lines = "\n".join(seg_text.splitlines()[:25])
                entry = {
                    "kernel_id": kid,
                    "ok": False,
                    "crash": True,
                    "returncode": rc,
                    "error": head_lines[:1200],
                    "tiers": [],
                }
                if spec.get("staging_dir"):
                    entry["staging_dir"] = spec["staging_dir"]
                kernels_out.append(entry)

        return {
            "ok": failed == 0 and passed == len(kernel_specs) and probe.get("arch") == "arm64",
            "arch": probe.get("arch", "unknown"),
            "cpu_features": sorted(probe.get("cpu_features") or []),
            "kernel_count": len(kernel_specs),
            "passed": passed,
            "failed": failed,
            "kernels": kernels_out,
            "verified_at": _utc_now(),
            "remote_arch_verified": probe.get("arch") == "arm64",
        }
    finally:
        try:
            subprocess.run(
                ["ssh", *ssh_opts, arm64_host, f"rm -rf {remote_dir}"],
                capture_output=True,
                text=True,
                check=False,
                timeout=20,
            )
        except Exception:
            pass


def collect_existing_kernels(target_skill: Path, only_kernels: Optional[List[str]] = None) -> List[Dict[str, Any]]:
    kroot = target_bridge.target_assets_dir(target_skill) / "optimizations" / "kernels"
    wanted = set(only_kernels or [])
    specs: List[Dict[str, Any]] = []
    for kdir in sorted(p for p in kroot.iterdir() if p.is_dir()):
        meta_path = kdir / "meta.json"
        if not meta_path.is_file():
            continue
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        if wanted and meta["id"] not in wanted:
            continue
        specs.append({"dir": kdir, "meta": meta})
    return specs


def collect_staging_kernels(staging_dirs: Path | List[Path], target_skill: Path) -> List[Dict[str, Any]]:
    dirs_list = [staging_dirs] if isinstance(staging_dirs, Path) else list(staging_dirs)
    existing_root = target_bridge.target_assets_dir(target_skill) / "optimizations" / "kernels"
    specs: List[Dict[str, Any]] = []
    seen_dirs = set()
    seen_kids: Dict[str, str] = {}

    for raw_dir in dirs_list:
        sdir = raw_dir.resolve()
        if str(sdir) in seen_dirs:
            continue
        seen_dirs.add(str(sdir))
        payload = sdir / "payload"
        kroot = payload / "optimizations" / "kernels"
        if not kroot.is_dir():
            continue
        for kdir in sorted(p for p in kroot.iterdir() if p.is_dir()):
            meta_path = kdir / "meta.json"
            if not meta_path.is_file():
                continue
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            kid = meta["id"]
            if kid in seen_kids:
                raise ValueError(
                    f"Duplicate kernel_id '{kid}' in staging batch ({seen_kids[kid]} vs {sdir})"
                )
            seen_kids[kid] = str(sdir)
            spec: Dict[str, Any] = {"dir": kdir, "meta": meta, "staging_dir": str(sdir)}
            old_dir = existing_root / kid
            if (old_dir / "meta.json").is_file():
                spec["old_dir"] = old_dir
                spec["old_meta"] = json.loads((old_dir / "meta.json").read_text(encoding="utf-8"))
            specs.append(spec)
    return specs


def run_verify(
    target_skill: Path,
    verify_existing: bool = False,
    staging_dir: Optional[Path] = None,
    staging_dirs: Optional[List[Path]] = None,
    only_kernels: Optional[List[str]] = None,
    arm64_host: Optional[str] = None,
    ssh_key: Optional[str] = None,
    local_build_only: bool = False,
    workers: int = 8,
    go_bin: Optional[str] = None,
) -> Dict[str, Any]:
    go_exe = target_bridge.find_go_binary(go_bin)
    if not go_exe:
        return {"ok": False, "error": "Go toolchain not found on host"}

    include_dirs: List[Path] = []
    all_staging: List[Path] = []
    if staging_dirs:
        all_staging.extend(p.resolve() for p in staging_dirs)
    if staging_dir:
        resolved_s = staging_dir.resolve()
        if resolved_s not in all_staging:
            all_staging.append(resolved_s)

    if all_staging:
        for sdir in all_staging:
            st_prim = sdir / "payload" / "atoms" / "primitives"
            if st_prim.is_dir() and st_prim not in include_dirs:
                include_dirs.append(st_prim)
        include_dirs.append(target_bridge.target_assets_dir(target_skill) / "atoms" / "primitives")
        specs = collect_staging_kernels(all_staging, target_skill)
    elif verify_existing:
        include_dirs = [target_bridge.target_assets_dir(target_skill) / "atoms" / "primitives"]
        specs = collect_existing_kernels(target_skill, only_kernels=only_kernels)
    else:
        return {"ok": False, "error": "Specify --staging-dir, --staging-batch-dir, or --verify-existing"}

    if not specs:
        return {
            "ok": True,
            "skipped": True,
            "reason": "no kernels in scope",
            "kernel_count": 0,
            "kernels": [],
        }

    with tempfile.TemporaryDirectory(prefix="kp_arm64_verify_") as td:
        build_res = _compile_kernel_set_to_arm64_test_bin(
            kernel_specs=specs,
            target_skill=target_skill,
            build_dir=Path(td),
            include_dirs=include_dirs,
            go_bin=go_exe,
            workers=workers,
        )
        if not build_res.get("ok"):
            return build_res

        if local_build_only:
            return {
                "ok": True,
                "mode": "local_build_only",
                "compiled_tiers": build_res["compiled_tiers"],
                "kernel_count": build_res["kernel_count"],
                "arm64_runtime_verified": False,
            }

        host = (arm64_host or os.environ.get("KP_ARM64_HOST", "")).strip()
        if not host:
            return {
                "ok": False,
                "error": "No --arm64-host or KP_ARM64_HOST provided (use --local-build-only to skip remote execution)",
            }
        key_path = _resolve_ssh_key(ssh_key)
        remote_res = _run_remote_binary(Path(build_res["binary"]), specs, host, key_path)
        remote_res["compiled_tiers"] = build_res["compiled_tiers"]
        remote_res["arm64_runtime_verified"] = bool(remote_res.get("ok") and remote_res.get("remote_arch_verified"))
        return remote_res


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Cross-compile ARM64 Plan 9 kernels and verify on a remote Kunpeng 920B (SVE) host."
    )
    parser.add_argument("--target-skill", type=Path, help="Path to go-kunpeng-migration root")
    parser.add_argument("--staging-dir", type=Path, action="append", default=[], help="Candidate staging bundle directory (repeatable)")
    parser.add_argument("--staging-batch-dir", type=Path, help="Directory whose subdirs are candidate staging bundles")
    parser.add_argument("--verify-existing", action="store_true", help="Verify all existing kernels in target skill")
    parser.add_argument("--kernel", action="append", default=[], help="Filter specific kernel ID (repeatable)")
    parser.add_argument("--arm64-host", help="Remote ARM64 SSH destination (e.g. user@host), or set KP_ARM64_HOST")
    parser.add_argument("--ssh-key", help="SSH private key path, or set KP_ARM64_SSH_KEY")
    parser.add_argument("--local-build-only", action="store_true", help="Cross-compile static ARM64 binary only; skip SSH")
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--go-bin", help="Explicit Go executable")
    parser.add_argument("--output", type=Path, help="Optional JSON report output file")
    args = parser.parse_args()

    try:
        target = target_bridge.resolve_target_skill(args.target_skill)
        batch_dirs: List[Path] = list(args.staging_dir)
        if args.staging_batch_dir:
            sroot = args.staging_batch_dir.resolve()
            if not sroot.is_dir():
                raise FileNotFoundError(f"--staging-batch-dir does not exist: {sroot}")
            for sub in sorted(sroot.iterdir()):
                if sub.is_dir() and sub.name != "rejected" and not sub.name.startswith("_") and (sub / "payload").is_dir():
                    batch_dirs.append(sub)
        res = run_verify(
            target_skill=target,
            verify_existing=args.verify_existing,
            staging_dirs=batch_dirs or None,
            only_kernels=args.kernel or None,
            arm64_host=args.arm64_host,
            ssh_key=args.ssh_key,
            local_build_only=args.local_build_only,
            workers=args.workers,
            go_bin=args.go_bin,
        )
        text = json.dumps(res, indent=2, ensure_ascii=False) + "\n"
        if args.output:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(text, encoding="utf-8")
        print(text, end="")
        return 0 if res.get("ok") else 1
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
