#!/usr/bin/env python3
"""Decompile amd64 Plan 9 assembly functions via GOARCH=amd64 ELF + JDK + Ghidra Headless.

Compiles the target Go package to a standard Linux/amd64 ELF (works natively on
both ARM64 Kunpeng and x86_64 hosts via Go cross-compilation), computes Go ABI0
stack slot offsets and optional Go struct layouts, invokes Ghidra `analyzeHeadless`
with `ExportPlan9Decomp.java`, and writes annotated raw C + repair checklists to
`$WORK_DIR/build/csrc/<slug>_ghidra_raw.c`.

Python 3.9+ compatible, stdlib only.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
from typing import Any, Dict, List, Optional, Tuple

sys.dont_write_bytecode = True

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

MANIFEST_DEFAULT = Path("/opt/kunpeng-migration/manifest.json")
PROBE_TEST_FILE = "zz_ghidra_link_probe_test.go"

try:
    from host_tool_discovery import discover_ghidra_env as _discover_ghidra_env
except ImportError:
    _discover_ghidra_env = None


class GhidraDecompileError(RuntimeError):
    pass


def _slug(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "_", text).strip("_").lower() or "kernel"


def _load_manifest(path: Path) -> Dict[str, Any]:
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}
    return {}


def detect_ghidra_env(
    manifest_path: Path,
    explicit_java: Optional[str] = None,
    explicit_ghidra: Optional[str] = None,
) -> Dict[str, Any]:
    """JDK + Ghidra readiness, using the shared lookup order from `host_tool_discovery.py`.

    阶段 1 探测与阶段 4 反编译必须用同一套查找顺序，否则阶段 3 装好并登记的工具在这里找不到。
    """
    if _discover_ghidra_env is not None:
        return _discover_ghidra_env(manifest_path, explicit_java, explicit_ghidra)

    manifest = _load_manifest(manifest_path)

    def _pick_exe(cands: List[str]) -> Optional[str]:
        for c in cands:
            if not c:
                continue
            if "/" in c:
                if os.access(c, os.X_OK):
                    return c
            else:
                found = shutil.which(c)
                if found:
                    return found
        return None

    java_cands: List[str] = []
    if explicit_java:
        p = Path(explicit_java)
        java_cands.append(str(p / "bin" / "java") if p.is_dir() else explicit_java)
    v = manifest.get("java")
    if isinstance(v, str) and v:
        vp = Path(v)
        java_cands.append(str(vp / "bin" / "java") if vp.is_dir() else v)
    if os.environ.get("JAVA_HOME"):
        java_cands.append(str(Path(os.environ["JAVA_HOME"]) / "bin" / "java"))
    java_cands.append("java")

    java_path = _pick_exe(java_cands)
    java_info: Optional[Dict[str, Any]] = None
    if java_path:
        try:
            proc = subprocess.run(
                [java_path, "-version"],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                timeout=10,
                check=False,
            )
            ver_line = (proc.stdout or "").splitlines()[0].strip() if proc.stdout else ""
            major: Optional[int] = None
            m = re.search(r'"(\d+)(?:\.(\d+))?', ver_line) or re.search(r"\b(\d+)(?:\.(\d+))?", ver_line)
            if m:
                n1 = int(m.group(1))
                major = int(m.group(2)) if (n1 == 1 and m.group(2)) else n1
            java_info = {"path": java_path, "version": ver_line, "major": major}
        except (OSError, subprocess.SubprocessError):
            java_info = None

    gh_cands: List[str] = []
    if explicit_ghidra:
        p = Path(explicit_ghidra)
        gh_cands.append(str(p / "support" / "analyzeHeadless") if p.is_dir() else explicit_ghidra)
    v = manifest.get("ghidra_headless")
    if isinstance(v, str) and v:
        vp = Path(v)
        gh_cands.append(str(vp / "support" / "analyzeHeadless") if vp.is_dir() else v)
    if os.environ.get("GHIDRA_INSTALL_DIR"):
        gh_cands.append(str(Path(os.environ["GHIDRA_INSTALL_DIR"]) / "support" / "analyzeHeadless"))
    gh_cands.append("analyzeHeadless")
    ghidra_path = _pick_exe(gh_cands)

    missing: List[str] = []
    if not java_info:
        missing.append("java")
    elif java_info.get("major") is not None and int(java_info["major"]) < 17:
        missing.append("java_version_lt_17")
    if not ghidra_path:
        missing.append("ghidra_headless")

    return {
        "ready": len(missing) == 0,
        "missing": missing,
        "java": java_info,
        "ghidra_headless": ghidra_path,
        "install_hint": (
            "Install OpenJDK 17+ or 21+ and Ghidra (set JAVA_HOME / GHIDRA_INSTALL_DIR "
            "or register `java` and `ghidra_headless` in /opt/kunpeng-migration/manifest.json)."
        ),
    }


def _go_env() -> Dict[str, str]:
    env = dict(os.environ)
    env["GOOS"] = "linux"
    env["GOARCH"] = "amd64"
    env["CGO_ENABLED"] = "0"
    env.pop("GOROOT", None)
    return env


def _parse_nm_symbols(elf_path: Path, go_bin: str) -> List[Dict[str, Any]]:
    env = _go_env()
    proc = subprocess.run(
        [go_bin, "tool", "nm", "-size", str(elf_path)],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=60,
        check=False,
    )
    syms: List[Dict[str, Any]] = []
    if proc.returncode == 0:
        for line in proc.stdout.splitlines():
            parts = line.split()
            if len(parts) < 4:
                continue
            try:
                addr = int(parts[0], 16)
                size = int(parts[1], 10)
            except ValueError:
                continue
            sym_type = parts[2]
            name = parts[3]
            if sym_type.upper() == "T":
                syms.append({"name": name, "addr": hex(addr), "size": size})
        return syms

    # Fallback: readelf -Ws
    re_exe = shutil.which("readelf") or shutil.which("llvm-readelf")
    if not re_exe:
        return syms
    rproc = subprocess.run(
        [re_exe, "-Ws", "--wide", str(elf_path)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=60,
        check=False,
    )
    if rproc.returncode == 0:
        for line in rproc.stdout.splitlines():
            m = re.match(r"^\s*\d+:\s+([0-9a-fA-F]+)\s+(\d+)\s+FUNC\s+\S+\s+\S+\s+\S+\s+(\S+)", line)
            if m:
                syms.append({
                    "name": m.group(3),
                    "addr": hex(int(m.group(1), 16)),
                    "size": int(m.group(2)),
                })
    return syms


def _match_elf_symbol(target: str, pkg_import: str, elf_syms: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    clean = target.lstrip("·")
    exact_cands = []
    if pkg_import:
        exact_cands.extend([
            f"{pkg_import}.{clean}.abi0",
            f"{pkg_import}.{clean}",
        ])
    by_name = {s["name"]: s for s in elf_syms}
    for c in exact_cands:
        if c in by_name:
            return by_name[c]
    for s in elf_syms:
        n = s["name"]
        if n.endswith(f".{clean}.abi0") or n.endswith(f".{clean}"):
            return s
    for s in elf_syms:
        if clean in s["name"]:
            return s
    return None


def _detect_pkg_name(pkg_dir: Path) -> str:
    for gp in sorted(pkg_dir.glob("*.go")):
        if gp.name.endswith("_test.go"):
            continue
        m = re.search(r"(?m)^package\s+(\w+)", gp.read_text(encoding="utf-8", errors="ignore"))
        if m:
            return m.group(1)
    return pkg_dir.name


def build_amd64_elf(
    project_root: Path,
    pkg_rel: str,
    symbols: List[str],
    out_elf: Path,
    go_bin: str = "go",
) -> Tuple[Path, str, List[Dict[str, Any]]]:
    """Build a Linux/amd64 ELF containing all requested Plan 9 assembly symbols."""
    env = _go_env()
    pkg_arg = "./" if pkg_rel in (".", "") else ("./" + pkg_rel.lstrip("./"))
    pkg_dir = (project_root / pkg_rel).resolve()

    list_proc = subprocess.run(
        [go_bin, "list", "-f", "{{.ImportPath}}", pkg_arg],
        cwd=project_root,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=60,
        check=False,
    )
    pkg_import = list_proc.stdout.strip().splitlines()[-1] if (list_proc.returncode == 0 and list_proc.stdout.strip()) else ""

    out_elf.parent.mkdir(parents=True, exist_ok=True)
    if out_elf.exists():
        out_elf.unlink()

    # Attempt 1: build existing tests cleanly without modifying project_root
    err_details: List[str] = []
    test_proc = subprocess.run(
        [go_bin, "test", "-c", "-vet=off", "-gcflags=all=-N -l", "-o", str(out_elf), pkg_arg],
        cwd=project_root,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=180,
        check=False,
    )
    if test_proc.returncode == 0 and out_elf.is_file():
        syms = _parse_nm_symbols(out_elf, go_bin)
        if all(_match_elf_symbol(s, pkg_import, syms) is not None for s in symbols):
            return out_elf, pkg_import, syms
    elif test_proc.stderr or test_proc.stdout:
        err_details.append("attempt1: " + (test_proc.stderr or test_proc.stdout).strip()[-500:])

    # Attempt 2: transient package-local test probe forcing Go linker retention of target symbols
    pkg_name = _detect_pkg_name(pkg_dir)
    pkg_go_blob = "\n".join(
        gp.read_text(encoding="utf-8", errors="ignore")
        for gp in sorted(pkg_dir.glob("*.go"))
        if not gp.name.endswith("_test.go")
    )
    keep_exprs = []
    for sym in symbols:
        clean = sym.lstrip("·")
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", clean):
            continue
        if re.search(rf"(?m)^func\s+{re.escape(clean)}\s*\(", pkg_go_blob):
            keep_exprs.append(clean)
        else:
            m_rec = re.search(rf"(?m)^func\s*\([^)]*\*?([A-Za-z_][A-Za-z0-9_]*)\)\s*{re.escape(clean)}\s*\(", pkg_go_blob)
            if m_rec:
                keep_exprs.append(f"(*{m_rec.group(1)}).{clean}")
    if keep_exprs:
        probe_path = pkg_dir / PROBE_TEST_FILE
        probe_src = (
            f"package {pkg_name}\n\n"
            f'import "testing"\n\n'
            f"var ghidraKeepZZ = []interface{{}}{{{', '.join(keep_exprs)}}}\n\n"
            f"func TestGhidraLinkProbeZZ(t *testing.T) {{\n"
            f"\tif len(ghidraKeepZZ) < 0 {{\n"
            f"\t\tpanic(ghidraKeepZZ)\n"
            f"\t}}\n"
            f"}}\n"
        )
        try:
            probe_path.write_text(probe_src, encoding="utf-8")
            if out_elf.exists():
                out_elf.unlink()
            p2 = subprocess.run(
                [go_bin, "test", "-c", "-vet=off", "-gcflags=all=-N -l", "-o", str(out_elf), pkg_arg],
                cwd=project_root,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=180,
                check=False,
            )
            if p2.returncode == 0 and out_elf.is_file():
                syms = _parse_nm_symbols(out_elf, go_bin)
                return out_elf, pkg_import, syms
            p2_err = (p2.stderr or p2.stdout).strip()[-500:]
            if p2_err:
                err_details.append("attempt2: " + p2_err)
        finally:
            if probe_path.exists():
                probe_path.unlink()

    # Attempt 3: minimal standalone main wrapper outside project_root for exported symbols
    if pkg_import and symbols:
        exported = [s.lstrip("·") for s in symbols if s.lstrip("·")[:1].isupper()]
        if exported:
            mod_proc = subprocess.run(
                [go_bin, "list", "-m", "-f", "{{.Path}}", pkg_arg],
                cwd=project_root,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=60,
                check=False,
            )
            mod_path = mod_proc.stdout.strip().splitlines()[-1] if (mod_proc.returncode == 0 and mod_proc.stdout.strip()) else ""
            if mod_path and mod_path != "command-line-arguments":
                with tempfile.TemporaryDirectory(prefix="ghidra-stub-") as td:
                    td_path = Path(td)
                    (td_path / "go.mod").write_text(
                        f"module ghidra_stub\n\ngo 1.21\n\nreplace {mod_path} => {project_root}\n",
                        encoding="utf-8",
                    )
                    keep_items = ", ".join(f"target.{ex}" for ex in exported)
                    main_src = (
                        "package main\n\n"
                        f'import target "{pkg_import}"\n\n'
                        f"var ghidraKeep = []interface{{}}{{{keep_items}}}\n\n"
                        "func main() {\n"
                        "\tif len(ghidraKeep) < 0 {\n"
                        "\t\tpanic(ghidraKeep)\n"
                        "\t}\n"
                        "}\n"
                    )
                    (td_path / "main.go").write_text(main_src, encoding="utf-8")
                    p3 = subprocess.run(
                        [go_bin, "build", "-mod=mod", "-gcflags=all=-N -l", "-o", str(out_elf), "."],
                        cwd=td_path,
                        env=env,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        text=True,
                        timeout=180,
                        check=False,
                    )
                    if p3.returncode == 0 and out_elf.is_file():
                        syms = _parse_nm_symbols(out_elf, go_bin)
                        return out_elf, pkg_import, syms
                    p3_err = (p3.stderr or p3.stdout).strip()[-500:]
                    if p3_err:
                        err_details.append("attempt3: " + p3_err)

    detail = " | ".join(err_details)[-1500:]
    raise GhidraDecompileError(f"Failed to compile Linux/amd64 ELF for {pkg_rel}: {detail}")


def _go_type_to_c_hint(go_typ: str) -> Tuple[str, int, int]:
    """Map a Go scalar/pointer type to (c_type, size, align)."""
    table = {
        "bool": ("bool", 1, 1),
        "int8": ("int8_t", 1, 1),
        "uint8": ("uint8_t", 1, 1),
        "byte": ("uint8_t", 1, 1),
        "int16": ("int16_t", 2, 2),
        "uint16": ("uint16_t", 2, 2),
        "int32": ("int32_t", 4, 4),
        "uint32": ("uint32_t", 4, 4),
        "rune": ("int32_t", 4, 4),
        "int": ("int64_t", 8, 8),
        "uint": ("uint64_t", 8, 8),
        "int64": ("int64_t", 8, 8),
        "uint64": ("uint64_t", 8, 8),
        "uintptr": ("uintptr_t", 8, 8),
        "float32": ("float", 4, 4),
        "float64": ("double", 8, 8),
        "unsafe.Pointer": ("void *", 8, 8),
    }
    if go_typ in table:
        return table[go_typ]
    if go_typ.startswith("*"):
        return ("void *", 8, 8)
    return ("uint64_t", 8, 8)


_KNOWN_GO_SCALARS = frozenset({
    "bool", "int8", "uint8", "byte", "int16", "uint16",
    "int32", "uint32", "rune", "int", "uint", "int64", "uint64",
    "uintptr", "float32", "float64",
})


def _split_top_level(text: str, sep: str = ",") -> List[str]:
    parts: List[str] = []
    depth = 0
    cur: List[str] = []
    for ch in text:
        if ch in "([":
            depth += 1
        elif ch in ")]":
            depth -= 1
        elif ch == sep and depth == 0:
            parts.append("".join(cur).strip())
            cur = []
            continue
        cur.append(ch)
    tail = "".join(cur).strip()
    if tail:
        parts.append(tail)
    return parts


def _parse_go_param_list(text: str, prefix: str) -> List[Tuple[str, str]]:
    text = text.strip()
    if not text:
        return []
    raw_items = _split_top_level(text)
    pending_names: List[str] = []
    out: List[Tuple[str, str]] = []
    unnamed_idx = 0

    def next_unnamed() -> str:
        nonlocal unnamed_idx
        name = "ret" if (prefix == "ret" and unnamed_idx == 0) else f"{prefix}{unnamed_idx}"
        unnamed_idx += 1
        return name

    for item in raw_items:
        tokens = item.split(None, 1)
        if len(tokens) == 2:
            name, typ = tokens[0].strip(), tokens[1].strip()
            for pn in pending_names:
                out.append((pn, typ))
            pending_names.clear()
            out.append((name, typ))
        else:
            tok = tokens[0].strip()
            is_type = (
                tok.startswith("*")
                or tok.startswith("[]")
                or tok == "string"
                or tok == "unsafe.Pointer"
                or tok in _KNOWN_GO_SCALARS
                or "." in tok
            )
            if is_type and not pending_names:
                out.append((next_unnamed(), tok))
            elif is_type and pending_names:
                for pn in pending_names:
                    out.append((pn, tok))
                pending_names.clear()
                out.append((next_unnamed(), tok))
            else:
                pending_names.append(tok)

    for pn in pending_names:
        out.append((next_unnamed(), pn))
    return out


def compute_abi0_layout(go_sig: str) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Expand a Go function signature into Plan 9 amd64 ABI0 stack slot descriptions."""
    if not go_sig:
        return [], []
    m = re.fullmatch(
        r"\s*func\s*(?:([A-Za-z_][A-Za-z0-9_]*)\s*)?\(([^)]*)\)\s*(?:\(([^)]*)\)|([^\s(]+))?\s*",
        go_sig.strip(),
    )
    if not m:
        return [], []
    params = _parse_go_param_list(m.group(2) or "", "arg")
    res_str = m.group(3) if m.group(3) is not None else (m.group(4) or "")
    results = _parse_go_param_list(res_str, "ret")

    offset = 0
    abi_params: List[Dict[str, Any]] = []
    for name, typ in params:
        if typ.startswith("[]"):
            offset = (offset + 7) & ~7
            abi_params.extend([
                {"name": f"{name}_ptr", "c_type": "uint8_t *", "go_type": typ, "fp_offset": offset, "stack_offset": 8 + offset, "size": 8},
                {"name": f"{name}_len", "c_type": "int64_t", "go_type": "int", "fp_offset": offset + 8, "stack_offset": 16 + offset, "size": 8},
                {"name": f"{name}_cap", "c_type": "int64_t", "go_type": "int", "fp_offset": offset + 16, "stack_offset": 24 + offset, "size": 8},
            ])
            offset += 24
        elif typ == "string":
            offset = (offset + 7) & ~7
            abi_params.extend([
                {"name": f"{name}_ptr", "c_type": "const uint8_t *", "go_type": typ, "fp_offset": offset, "stack_offset": 8 + offset, "size": 8},
                {"name": f"{name}_len", "c_type": "int64_t", "go_type": "int", "fp_offset": offset + 8, "stack_offset": 16 + offset, "size": 8},
            ])
            offset += 16
        else:
            c_t, sz, align = _go_type_to_c_hint(typ)
            offset = (offset + align - 1) & ~(align - 1)
            abi_params.append({
                "name": name,
                "c_type": c_t,
                "go_type": typ,
                "fp_offset": offset,
                "stack_offset": 8 + offset,
                "size": sz,
            })
            offset += sz

    if results:
        offset = (offset + 7) & ~7
    abi_rets: List[Dict[str, Any]] = []
    for name, typ in results:
        c_t, sz, align = _go_type_to_c_hint(typ)
        offset = (offset + align - 1) & ~(align - 1)
        abi_rets.append({
            "name": name,
            "c_type": c_t,
            "go_type": typ,
            "fp_offset": offset,
            "stack_offset": 8 + offset,
            "size": sz,
        })
        offset += sz

    return abi_params, abi_rets


def _collect_targets_from_args(args: argparse.Namespace) -> List[Dict[str, Any]]:
    targets: List[Dict[str, Any]] = []
    briefs_by_sym: Dict[str, Dict[str, Any]] = {}
    if args.briefs:
        bdoc = json.loads(args.briefs.read_text(encoding="utf-8"))
        for b in bdoc.get("briefs") or []:
            sym = str(b.get("symbol", ""))
            briefs_by_sym[sym] = b
            briefs_by_sym[sym.lstrip("·")] = b

    if args.symbol:
        for sym in args.symbol:
            b = briefs_by_sym.get(sym) or briefs_by_sym.get(sym.lstrip("·")) or {}
            gh = b.get("go_host") or {}
            targets.append({
                "symbol": sym,
                "go_sig": args.go_sig if (len(args.symbol) == 1 and args.go_sig) else gh.get("signature", ""),
                "gc_pointer_writes": b.get("gc_pointer_writes") or [],
                "fingerprints": b.get("fingerprints") or {},
            })
    elif args.briefs:
        bdoc = json.loads(args.briefs.read_text(encoding="utf-8"))
        norm_pkg = args.pkg.strip("./")
        for b in bdoc.get("briefs") or []:
            if b.get("c_seed_route") != "ghidra-decompile":
                continue
            bfile = str(b.get("file", ""))
            if norm_pkg and norm_pkg != "." and not bfile.startswith(norm_pkg + "/"):
                continue
            gh = b.get("go_host") or {}
            targets.append({
                "symbol": b.get("symbol", ""),
                "go_sig": gh.get("signature", ""),
                "gc_pointer_writes": b.get("gc_pointer_writes") or [],
                "fingerprints": b.get("fingerprints") or {},
            })
    return targets


def _briefs_symbol_hints(args: argparse.Namespace) -> List[str]:
    """`symbol (c_seed_route)` pairs from `--briefs`, so an empty target list can say what to pass."""
    if not args.briefs or not args.briefs.is_file():
        return []
    try:
        bdoc = json.loads(args.briefs.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    hints: List[str] = []
    for b in bdoc.get("briefs") or []:
        sym = str(b.get("symbol", "")).strip()
        if sym:
            hints.append(f"{sym} ({b.get('c_seed_route') or 'unknown'})")
    return hints[:50]


def _render_raw_c(
    targets: List[Dict[str, Any]],
    decomp_doc: Dict[str, Any],
    pkg_rel: str,
) -> str:
    by_sym = {f.get("symbol", ""): f for f in (decomp_doc.get("functions") or [])}
    lines: List[str] = [
        f"/* Raw Ghidra decompilation output for {pkg_rel} (DO NOT compile directly as ARM64).",
        " * Model task: repair decompiler gaps below, replace unaff_*/in_*/CONCAT/x86 SIMD pseudo-ops,",
        " * map Go ABI0 slots & struct offsets, rewrite with building-blocks/*.h for NEON/SVE, and run asm2arm_build.py --mode SL.",
        " */",
        "",
        "#include <stdint.h>",
        "#include <stdbool.h>",
        "",
    ]
    for tgt in targets:
        sym = tgt["symbol"]
        dec = by_sym.get(sym, {})
        lines.append("/* =========================================================================")
        lines.append(f" * Symbol     : {sym} (ELF: {tgt.get('elf_symbol') or '?'} @ {tgt.get('elf_addr') or '?'})")
        lines.append(f" * Go Sig     : {tgt.get('go_sig') or 'unknown'}")
        lines.append(" * ABI0 Slots :")
        for p in tgt.get("abi0_params") or []:
            lines.append(
                f" *   param  {p['name']:16s} {p['c_type']:16s} FP+{p['fp_offset']} ([RSP+{p['stack_offset']}])"
            )
        for r in tgt.get("abi0_returns") or []:
            lines.append(
                f" *   return {r['name']:16s} {r['c_type']:16s} FP+{r['fp_offset']} ([RSP+{r['stack_offset']}])"
            )
        lines.append(" * MODEL_REPAIR_CHECKLIST:")
        if dec.get("artifacts"):
            lines.append(f" *   [ ] Resolve decompiler artifacts: {', '.join(dec['artifacts'][:15])}")
        if tgt.get("gc_pointer_writes"):
            lines.append(
                f" *   [ ] GC SAFETY: {len(tgt['gc_pointer_writes'])} pointer field write(s) in asm; "
                "move pointer writeback to Go host before asm2arm_tool generation"
            )
        if not dec.get("decompile_ok"):
            lines.append(f" *   [ ] Decompile failed ({dec.get('error', 'unknown')}); inspect *_briefs.md & raw asm")
        lines.extend([
            " *   [ ] Verify integer widths against amd64 MOVL/MOVQ (prevent NARROW_CAST truncation)",
            " *   [ ] Ensure zero external BL calls, NOSPLIT <= 128B, and PROT_NONE tail guard safety",
            " * ========================================================================= */",
            "",
        ])
        raw_c = (dec.get("raw_c") or "").strip()
        if raw_c:
            lines.append(raw_c)
        else:
            lines.append(f"/* Decompilation unavailable for {sym}: {dec.get('error', 'no output')} */")
        lines.append("")
    return "\n".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--check-env", action="store_true", help="Only check JDK & Ghidra availability and exit")
    ap.add_argument("--project-root", type=Path, help="Go project root (copy in $WORK_DIR/source)")
    ap.add_argument("--work-dir", type=Path, help="Migration work directory")
    ap.add_argument("--pkg", default=".", help="Relative Go package path inside project-root")
    ap.add_argument("--symbol", action="append", default=[], help="Target Plan 9 symbol (repeatable)")
    ap.add_argument("--briefs", type=Path, help="Optional *_briefs.json to auto-pick ghidra-decompile targets")
    ap.add_argument("--go-sig", help="Optional Go signature when specifying single --symbol")
    ap.add_argument("--go", dest="go_bin", default="go", help="Go executable")
    ap.add_argument("--elf", type=Path, help="Optional pre-built Linux/amd64 ELF binary")
    ap.add_argument("--layout-json", type=Path, help="Optional go_layout_probe.py JSON output")
    ap.add_argument("--java", help="Explicit java executable or JDK home")
    ap.add_argument("--ghidra-headless", help="Explicit analyzeHeadless path or Ghidra home")
    ap.add_argument("--manifest", type=Path, default=MANIFEST_DEFAULT)
    ap.add_argument("--prepare-spec-only", action="store_true", help="Build ELF and write spec.json without running Ghidra")
    ap.add_argument("--out-dir", type=Path, help="Output dir for ELF/spec/report (default: $WORK_DIR/build/ghidra/<slug>)")
    ap.add_argument("--out-c", type=Path, help="Output raw C path (default: $WORK_DIR/build/csrc/<slug>_ghidra_raw.c)")
    ap.add_argument("--timeout", type=int, default=300, help="Ghidra headless timeout in seconds")
    args = ap.parse_args()

    try:
        env_info = detect_ghidra_env(args.manifest, args.java, args.ghidra_headless)
        if args.check_env:
            out = {
                "status": "ok" if env_info["ready"] else "tool_missing",
                "env_ready": env_info["ready"],
                **env_info,
            }
            sys.stdout.write(json.dumps(out, ensure_ascii=False, indent=2) + "\n")
            return 0

        if not args.project_root or not args.work_dir:
            raise GhidraDecompileError("--project-root and --work-dir are required unless --check-env is passed")
        project_root = args.project_root.resolve()
        work_dir = args.work_dir.resolve()
        pkg_slug = _slug(args.pkg)
        out_dir = (args.out_dir or (work_dir / "build" / "ghidra" / pkg_slug)).resolve()
        out_dir.mkdir(parents=True, exist_ok=True)
        out_c = (args.out_c or (work_dir / "build" / "csrc" / f"{pkg_slug}_ghidra_raw.c")).resolve()
        if out_c.is_relative_to(project_root):
            raise GhidraDecompileError(f"--out-c must stay outside project_root: {out_c}")

        targets = _collect_targets_from_args(args)
        if not targets:
            out = {
                "status": "not_applicable",
                "reason": "no_target_symbols",
                "pkg": args.pkg,
                "env_ready": env_info["ready"],
                "available_symbols": _briefs_symbol_hints(args),
                "hint": (
                    "只传 --briefs 时只挑 c_seed_route == ghidra-decompile 的条目；"
                    "从 go2c 转 Ghidra 时必须显式传 --symbol <SYM>"
                ),
            }
            sys.stdout.write(json.dumps(out, ensure_ascii=False, indent=2) + "\n")
            return 0

        # 缺 JDK/Ghidra 时先返回，不做 amd64 交叉编译：编译产物在缺工具的情况下没有用途。
        if not env_info["ready"] and not args.prepare_spec_only:
            out = {
                "status": "tool_missing",
                "missing": env_info["missing"],
                "env_ready": False,
                "install_hint": env_info["install_hint"],
                "fallback_action": "read *_briefs.md + asm snippets and rewrite using building-blocks",
            }
            sys.stdout.write(json.dumps(out, ensure_ascii=False, indent=2) + "\n")
            sys.stderr.write(
                f"amd64_ghidra_decompile: missing {env_info['missing']}; "
                "use *_briefs.md + building-blocks fallback\n"
            )
            return 2

        sym_names = [t["symbol"] for t in targets]
        if args.elf:
            elf_path = args.elf.resolve()
            if not elf_path.is_file():
                raise GhidraDecompileError(f"--elf file not found: {elf_path}")
            pkg_import = ""
            elf_syms = _parse_nm_symbols(elf_path, args.go_bin)
        else:
            elf_path, pkg_import, elf_syms = build_amd64_elf(
                project_root=project_root,
                pkg_rel=args.pkg,
                symbols=sym_names,
                out_elf=out_dir / "pkg_amd64.test",
                go_bin=args.go_bin,
            )

        structs_map: Dict[str, Any] = {}
        if args.layout_json and args.layout_json.is_file():
            ldoc = json.loads(args.layout_json.read_text(encoding="utf-8"))
            structs_map = ldoc.get("structs") or {}

        for tgt in targets:
            m = _match_elf_symbol(tgt["symbol"], pkg_import, elf_syms)
            tgt["elf_symbol"] = m["name"] if m else ""
            tgt["elf_addr"] = m["addr"] if m else ""
            tgt["elf_size"] = m["size"] if m else 0
            abi_p, abi_r = compute_abi0_layout(tgt.get("go_sig", ""))
            tgt["abi0_params"] = abi_p
            tgt["abi0_returns"] = abi_r

        spec_doc = {
            "schema_version": 1,
            "package": args.pkg,
            "pkg_import": pkg_import,
            "elf_path": str(elf_path),
            "structs": structs_map,
            "functions": targets,
        }
        spec_path = out_dir / "spec.json"
        spec_path.write_text(json.dumps(spec_doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

        if args.prepare_spec_only:
            out = {
                "status": "spec_ready",
                "elf_path": str(elf_path),
                "spec_path": str(spec_path),
                "env_ready": env_info["ready"],
                "env": env_info,
                "functions": [
                    {
                        "symbol": t["symbol"],
                        "elf_symbol": t["elf_symbol"],
                        "elf_addr": t["elf_addr"],
                        "abi0_param_count": len(t["abi0_params"]),
                    }
                    for t in targets
                ],
            }
            sys.stdout.write(json.dumps(out, ensure_ascii=False, indent=2) + "\n")
            return 0

        ghidra_out_json = out_dir / "ghidra_raw_out.json"
        if ghidra_out_json.exists():
            ghidra_out_json.unlink()

        proj_dir = out_dir / "ghidra_proj"
        if proj_dir.exists():
            shutil.rmtree(proj_dir, ignore_errors=True)
        proj_dir.mkdir(parents=True, exist_ok=True)

        gh_script_dir = SCRIPT_DIR / "ghidra"
        cmd = [
            env_info["ghidra_headless"],
            str(proj_dir),
            "kp_plan9",
            "-import", str(elf_path),
            "-overwrite",
            "-scriptPath", str(gh_script_dir),
            "-postScript", "ExportPlan9Decomp.java", str(spec_path), str(ghidra_out_json),
            "-deleteProject",
        ]
        run_env = dict(os.environ)
        if env_info.get("java") and env_info["java"].get("path"):
            run_env["JAVA_HOME"] = str(Path(env_info["java"]["path"]).resolve().parent.parent)

        log_path = out_dir / "ghidra_headless.log"
        with subprocess.Popen(
            cmd,
            env=run_env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        ) as proc:
            try:
                stdout_txt, _ = proc.communicate(timeout=args.timeout)
            except subprocess.TimeoutExpired as exc:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                proc.communicate()
                raise GhidraDecompileError(f"Ghidra headless timed out after {args.timeout}s") from exc

        log_path.write_text(stdout_txt or "", encoding="utf-8")
        if proc.returncode != 0 or not ghidra_out_json.is_file():
            tail = (stdout_txt or "").strip()[-1500:]
            raise GhidraDecompileError(f"Ghidra headless failed (exit {proc.returncode}): {tail}")

        decomp_doc = json.loads(ghidra_out_json.read_text(encoding="utf-8"))
        out_c.parent.mkdir(parents=True, exist_ok=True)
        out_c.write_text(_render_raw_c(targets, decomp_doc, args.pkg), encoding="utf-8")

        report = {
            "status": "ok",
            "env_ready": env_info["ready"],
            "package": args.pkg,
            "elf_path": str(elf_path),
            "spec_path": str(spec_path),
            "output_c": str(out_c),
            "ghidra_log": str(log_path),
            "ghidra_version": decomp_doc.get("ghidra_version", "unknown"),
            "functions": [
                {
                    "symbol": f.get("symbol"),
                    "elf_symbol": f.get("elf_symbol"),
                    "address": f.get("address"),
                    "decompile_ok": bool(f.get("decompile_ok")),
                    "artifacts": f.get("artifacts") or [],
                    "warnings": f.get("warnings") or [],
                    "error": f.get("error") or "",
                }
                for f in (decomp_doc.get("functions") or [])
            ],
        }
        report_path = out_dir / "decompile_report.json"
        report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        sys.stdout.write(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
        return 0
    except (GhidraDecompileError, OSError, ValueError, subprocess.SubprocessError) as exc:
        sys.stderr.write(f"amd64_ghidra_decompile: ERROR: {exc}\n")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
