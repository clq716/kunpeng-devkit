#!/usr/bin/env python3
"""Extract pure-Go fallback snippets and run host C scalar guard-page checks.

Generates a host-compilable C harness from templates/differential_harness.c.tmpl
for a kernel's scalar.c so Gate 3 can verify zero crash, determinism, and
PROT_NONE guard-page safety on the x86_64 host without requiring ARM64 hardware.
Python 3.9+ stdlib only.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from typing import Any, Dict, List, Optional, Tuple

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))

import target_bridge  # noqa: E402

C_EXPORT_FUNC_RE = re.compile(
    r"^(?!\s*static\b)\s*(?:const\s+)?(?:void|bool|_Bool|int|int8_t|int16_t|int32_t|int64_t|uint8_t|uint16_t|uint32_t|uint64_t|size_t|float|double)\s+([A-Za-z_][A-Za-z0-9_]*)\s*\(([^)]*)\)\s*\{",
    re.MULTILINE,
)

GO_SIG_RE = re.compile(r"^func\s+([A-Za-z_][A-Za-z0-9_]*)\s*\(([^)]*)\)\s*(.*)$")


def parse_go_sig(go_sig: str) -> Dict[str, Any]:
    """Parse a Go function signature into typed parameter specs and return type."""
    m = GO_SIG_RE.match(go_sig.strip())
    if not m:
        raise ValueError(f"Unsupported Go signature format: {go_sig}")
    name = m.group(1)
    params_str = m.group(2).strip()
    ret_type = m.group(3).strip().strip("()")

    raw_items = [p.strip() for p in params_str.split(",") if p.strip()] if params_str else []
    pending_names: List[str] = []
    params: List[Dict[str, str]] = []
    for item in raw_items:
        parts = item.split()
        if len(parts) == 1:
            pending_names.append(parts[0])
        else:
            pname = parts[0]
            ptype = " ".join(parts[1:])
            for prev in pending_names:
                params.append({"name": prev, "type": ptype})
            pending_names.clear()
            params.append({"name": pname, "type": ptype})
    if pending_names:
        raise ValueError(f"Missing type in Go signature: {go_sig}")
    return {"name": name, "params": params, "return_type": ret_type}


def extract_pure_go_fallback(repo_dir: Path, pkg_rel: str, func_name: str) -> Optional[Dict[str, Any]]:
    pkg_dir = repo_dir if pkg_rel in ("", ".") else repo_dir / pkg_rel
    if not pkg_dir.is_dir():
        return None
    pat = re.compile(rf"^func\s+(?:\([^)]+\)\s+)?({re.escape(func_name)}[A-Za-z0-9_]*)\s*\(", re.MULTILINE)
    for gf in sorted(pkg_dir.glob("*.go")):
        if gf.name.endswith("_test.go"):
            continue
        text = gf.read_text(encoding="utf-8", errors="ignore")
        m = pat.search(text)
        if not m:
            continue
        start = m.start()
        brace = text.find("{", m.end())
        if brace < 0 or brace - m.end() > 200:
            continue
        depth = 0
        end = brace
        for idx in range(brace, min(len(text), brace + 12000)):
            ch = text[idx]
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    end = idx + 1
                    break
        if depth == 0:
            return {
                "file": gf.relative_to(repo_dir).as_posix(),
                "func_name": m.group(1),
                "source": text[start:end],
            }
    return None


def detect_c_exported_func(c_src: Path) -> Tuple[str, str]:
    text = c_src.read_text(encoding="utf-8", errors="ignore")
    # Strip block comments for clean prototype matching
    cleaned = re.sub(r"/\*.*?\*/", "", text, flags=re.DOTALL)
    m = C_EXPORT_FUNC_RE.search(cleaned)
    if not m:
        raise ValueError(f"Could not locate exported C function in {c_src}")
    return m.group(1), m.group(2).strip()


def _c_elem_type_and_size(go_slice_type: str) -> Tuple[str, int]:
    mapping = {
        "[]byte": ("uint8_t", 1),
        "[]uint8": ("uint8_t", 1),
        "[]int8": ("int8_t", 1),
        "[]uint16": ("uint16_t", 2),
        "[]int16": ("int16_t", 2),
        "[]uint32": ("uint32_t", 4),
        "[]int32": ("int32_t", 4),
        "[]uint64": ("uint64_t", 8),
        "[]int64": ("int64_t", 8),
        "[]float32": ("float", 4),
        "[]float64": ("double", 8),
    }
    if go_slice_type not in mapping:
        raise ValueError(f"Unsupported slice type for host harness: {go_slice_type}")
    return mapping[go_slice_type]


def _build_host_test_body(c_func_name: str, parsed_sig: Dict[str, Any]) -> str:
    params = parsed_sig["params"]
    ret_type = parsed_sig["return_type"]
    lines: List[str] = [
        "static uint8_t pattern_byte(size_t i) {",
        "    return (uint8_t)(((i * 131u) ^ (i >> 3) ^ 0x5Au) & 0xFFu);",
        "}",
        "int main(void) {",
        "    const size_t lengths[] = {0, 1, 2, 3, 7, 15, 16, 17, 31, 32, 33, 63, 64, 65, 129, 257};",
        "    const size_t n_lengths = sizeof(lengths) / sizeof(lengths[0]);",
        "    for (int align_mode = 0; align_mode < 2; align_mode++) {",
        "        for (size_t li = 0; li < n_lengths; li++) {",
        "            size_t n = lengths[li];",
    ]
    alloc_vars: List[str] = []
    call_args: List[str] = []

    for idx, p in enumerate(params):
        pname = p["name"].lower()
        ptype = p["type"]
        if ptype.startswith("[]"):
            ctype, esize = _c_elem_type_and_size(ptype)
            is_dst = pname in ("dst", "out", "output")
            mult = 2 if (is_dst and esize == 1) else 1
            gvar = f"g_{idx}"
            pvar = f"ptr_{idx}"
            lvar = f"len_{idx}"
            alloc_vars.append(gvar)
            lines.append(f"            size_t {lvar} = n * {mult}u;")
            lines.append(f"            size_t bytes_{idx} = {lvar} * {esize}u;")
            lines.append(f"            guarded_buf_t {gvar} = alloc_guarded(bytes_{idx} + 64u);")
            lines.append(
                f"            uint8_t *raw_{idx} = (align_mode == 0) ? tail_ptr({gvar}, bytes_{idx}) : head_ptr({gvar});"
            )
            lines.append(f"            for (size_t k = 0; k < bytes_{idx}; k++) raw_{idx}[k] = pattern_byte(k + {idx}u);")
            if ptype in ("[]float32", "[]float64"):
                lines.append(f"            {ctype} *{pvar} = ({ctype} *)raw_{idx};")
                lines.append(
                    f"            for (size_t k = 0; k < {lvar}; k++) {pvar}[k] = ({ctype})((int)(k % 17) - 8) * ({ctype})0.25;"
                )
            else:
                lines.append(f"            {ctype} *{pvar} = ({ctype} *)raw_{idx};")
            call_args.append(pvar)
            call_args.append(f"(int64_t){lvar}")
        elif ptype.startswith("*["):
            m_arr = re.match(r"^\*\[(\d+)\](.+)$", ptype)
            if not m_arr:
                raise ValueError(f"Unsupported pointer array type: {ptype}")
            arr_n = int(m_arr.group(1))
            ctype, _ = _c_elem_type_and_size("[]" + m_arr.group(2))
            avar = f"arr_{idx}"
            lines.append(f"            {ctype} {avar}[{arr_n}];")
            lines.append(f"            for (size_t k = 0; k < {arr_n}u; k++) {avar}[k] = ({ctype})(k * 13u + 7u);")
            call_args.append(avar)
        elif ptype in ("byte", "uint8", "int8"):
            call_args.append("0x5Au")
        elif ptype in ("uint16", "int16", "uint32", "int32", "int"):
            call_args.append("0x12345678u")
        elif ptype in ("uint64", "int64"):
            call_args.append("(li == 0 ? 0ULL : (1ULL << (li % 63)))")
        elif ptype in ("float32", "float64"):
            call_args.append("1.25")
        else:
            raise ValueError(f"Unsupported scalar parameter type in host harness: {ptype}")

    call_expr = f"{c_func_name}({', '.join(call_args)})"
    if ret_type in ("", "void"):
        lines.append(f"            {call_expr};")
    else:
        lines.append(f"            volatile double sink_{0} = (double)({call_expr});")
        lines.append("            (void)sink_0;")
    for gvar in alloc_vars:
        lines.append(f"            free_guarded({gvar});")
    lines.append("        }")
    lines.append("    }")
    lines.append('    printf("HOST_SCALAR_GUARD_OK\\n");')
    lines.append("    return 0;")
    lines.append("}")
    return "\n".join(lines)


def run_host_scalar_guard_check(
    scalar_c: Path,
    go_sig: str,
    include_dirs: List[Path],
    clang_bin: Optional[str] = None,
) -> Dict[str, Any]:
    clang = target_bridge.find_clang_binary(clang_bin)
    if not clang:
        return {"ok": False, "error": "clang not found on host"}
    tmpl_path = target_bridge.harvester_root() / "templates" / "differential_harness.c.tmpl"
    tmpl = tmpl_path.read_text(encoding="utf-8")

    try:
        c_func_name, _ = detect_c_exported_func(scalar_c)
        parsed_sig = parse_go_sig(go_sig)
        test_body = _build_host_test_body(c_func_name, parsed_sig)
    except Exception as exc:
        return {"ok": False, "error": str(exc)}

    harness_code = tmpl.replace("${SCALAR_SRC}", str(scalar_c.resolve())).replace("${TEST_BODY}", test_body)
    with tempfile.TemporaryDirectory(prefix="kp_host_guard_") as td:
        td_path = Path(td)
        harness_c = td_path / "harness.c"
        harness_bin = td_path / "harness"
        harness_c.write_text(harness_code, encoding="utf-8")

        cmd = [clang, "-O2", "-Wall", "-Wextra", "-Wno-unused-function"]
        for inc in include_dirs:
            if inc.is_dir():
                cmd.append(f"-I{inc.resolve()}")
        cmd.extend([str(harness_c), "-o", str(harness_bin), "-lm"])
        comp = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=60)
        if comp.returncode != 0:
            return {
                "ok": False,
                "stage": "compile",
                "c_func": c_func_name,
                "stderr": comp.stderr[-1000:],
            }
        run = subprocess.run([str(harness_bin)], capture_output=True, text=True, check=False, timeout=60)
        if run.returncode != 0 or "HOST_SCALAR_GUARD_OK" not in run.stdout:
            return {
                "ok": False,
                "stage": "execute",
                "c_func": c_func_name,
                "returncode": run.returncode,
                "stdout": run.stdout[-400:],
                "stderr": run.stderr[-800:],
            }
    return {
        "ok": True,
        "c_func": c_func_name,
        "guard_page_checked": True,
        "alignment_modes": ["tail_guard", "head_guard"],
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Extract pure-Go fallback oracle or run host scalar PROT_NONE guard-page check."
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_ext = sub.add_parser("extract-go", help="Extract pure-Go fallback function source from a local repo")
    p_ext.add_argument("--repo-dir", type=Path, required=True)
    p_ext.add_argument("--pkg-rel", default=".")
    p_ext.add_argument("--func", required=True)

    p_chk = sub.add_parser("host-guard", help="Compile and run host scalar PROT_NONE guard-page test")
    p_chk.add_argument("--scalar-c", type=Path, required=True)
    p_chk.add_argument("--go-sig", required=True)
    p_chk.add_argument("--target-skill", type=Path)
    p_chk.add_argument("-I", "--include-dir", type=Path, action="append", default=[])
    p_chk.add_argument("--clang")

    args = parser.parse_args()
    try:
        if args.cmd == "extract-go":
            found = extract_pure_go_fallback(args.repo_dir.resolve(), args.pkg_rel, args.func)
            print(json.dumps({"ok": found is not None, "fallback": found}, indent=2, ensure_ascii=False))
            return 0 if found is not None else 1

        if args.cmd == "host-guard":
            incs = list(args.include_dir)
            if args.target_skill:
                target = target_bridge.resolve_target_skill(args.target_skill)
                incs.append(target_bridge.target_assets_dir(target) / "atoms" / "primitives")
            res = run_host_scalar_guard_check(args.scalar_c.resolve(), args.go_sig, incs, clang_bin=args.clang)
            print(json.dumps(res, indent=2, ensure_ascii=False))
            return 0 if res["ok"] else 1
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
