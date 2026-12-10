#!/usr/bin/env python3
"""Build Fortran module dependency DAG, topological migration batches, and Fortran/C ABI seam contract."""

from __future__ import annotations

import argparse
from collections import defaultdict, deque
import json
import os
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

sys.dont_write_bytecode = True

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))
from migration_workspace import EXCLUDED_DIRS  # noqa: E402

FIXED_EXTS = {".f", ".for", ".ftn", ".f77"}
FREE_EXTS = {".f90", ".f95", ".f03", ".f08", ".f18"}
FORTRAN_EXTS = FIXED_EXTS | FREE_EXTS | {".fpp", ".inc"}

INTRINSIC_MODULES = {
    "iso_fortran_env",
    "iso_c_binding",
    "ieee_arithmetic",
    "ieee_exceptions",
    "ieee_features",
}

MOD_DEF_RE = re.compile(r"^\s*module\s+(?!procedure\b)([a-z][a-z0-9_]*)\b", re.IGNORECASE)
SUBMOD_DEF_RE = re.compile(r"^\s*submodule\s*\(\s*([a-z][a-z0-9_]*)(?::([a-z][a-z0-9_]*))?\s*\)\s*([a-z][a-z0-9_]*)", re.IGNORECASE)
USE_RE = re.compile(r"^\s*use(?:\s*,\s*(?:non_intrinsic|intrinsic))?\s*(?:::\s*|\s+)([a-z][a-z0-9_]*)\b", re.IGNORECASE)
BIND_C_RE = re.compile(
    r"\b(subroutine|function)\s+([a-z][a-z0-9_]*)\s*\(([^)]*)\)[^{!\n]*\bbind\s*\(\s*c(?:\s*,\s*name\s*=\s*['\"]([^'\"]+)['\"])?\s*\)",
    re.IGNORECASE,
)
DEC_ATTR_RE = re.compile(
    r"^\s*[!cC*]\s*dec\$\s*attributes\s+([^:]+)::\s*([a-z0-9_,\s]+)",
    re.IGNORECASE,
)


def _strip_comment(line: str, is_fixed: bool) -> str:
    if is_fixed and line and line[0] in ("c", "C", "*", "!", "d", "D"):
        return ""
    if is_fixed:
        line = line[:72]
    quote: Optional[str] = None
    for i, ch in enumerate(line):
        if quote:
            if ch == quote:
                quote = None
        else:
            if ch in ("'", '"'):
                quote = ch
            elif ch == "!":
                return line[:i]
    return line


def _scan_file(fpath: Path, rel: str) -> Dict[str, Any]:
    is_fixed = fpath.suffix.lower() in FIXED_EXTS
    text = fpath.read_text(encoding="utf-8", errors="ignore")
    defines: List[str] = []
    uses: List[str] = []
    abi_entries: List[Dict[str, Any]] = []

    for lineno, raw in enumerate(text.splitlines(), 1):
        dec_m = DEC_ATTR_RE.match(raw)
        if dec_m:
            attrs = dec_m.group(1).strip()
            syms = [s.strip() for s in dec_m.group(2).split(",") if s.strip()]
            for sym in syms:
                abi_entries.append({
                    "file": rel,
                    "line": lineno,
                    "kind": "dec_attributes",
                    "fortran_symbol": sym,
                    "attributes": attrs,
                    "recommended_action": "Migrate to Fortran 2003 BIND(C, name='...') and share symbol contract with cpp-kunpeng-migration",
                })
            continue

        code = _strip_comment(raw, is_fixed).strip()
        if not code:
            continue

        m_mod = MOD_DEF_RE.match(code)
        if m_mod:
            defines.append(m_mod.group(1).lower())
        m_sub = SUBMOD_DEF_RE.match(code)
        if m_sub:
            parent = m_sub.group(1).lower()
            sub = m_sub.group(3).lower()
            defines.append(f"{parent}:{sub}")
            uses.append(parent)
        m_use = USE_RE.match(code)
        if m_use:
            mod = m_use.group(1).lower()
            if mod not in INTRINSIC_MODULES:
                uses.append(mod)
        m_bind = BIND_C_RE.search(code)
        if m_bind:
            abi_entries.append({
                "file": rel,
                "line": lineno,
                "kind": "bind_c",
                "proc_kind": m_bind.group(1).lower(),
                "fortran_symbol": m_bind.group(2),
                "c_symbol": m_bind.group(4) or m_bind.group(2).lower(),
                "args_raw": m_bind.group(3).strip(),
            })

    return {
        "file": rel,
        "defines": list(dict.fromkeys(defines)),
        "uses": list(dict.fromkeys(uses)),
        "abi_entries": abi_entries,
    }


def build_graph(project_root: Path, findings_doc: Optional[Dict[str, Any]] = None) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    file_records: Dict[str, Dict[str, Any]] = {}
    mod_to_file: Dict[str, str] = {}
    abi_entries: List[Dict[str, Any]] = []

    for root, dirs, files in os.walk(project_root):
        dirs[:] = sorted(d for d in dirs if d not in EXCLUDED_DIRS and not d.startswith("."))
        for fname in sorted(files):
            fpath = Path(root) / fname
            if fpath.suffix.lower() not in FORTRAN_EXTS:
                continue
            rel = fpath.relative_to(project_root).as_posix()
            rec = _scan_file(fpath, rel)
            file_records[rel] = rec
            for mod in rec["defines"]:
                mod_to_file.setdefault(mod, rel)
            abi_entries.extend(rec["abi_entries"])

    # Findings counts by file
    findings_by_file: Dict[str, Dict[str, int]] = defaultdict(lambda: {"build_break": 0, "silent_wrong": 0, "runtime": 0, "warn": 0, "total": 0})
    if findings_doc:
        for f in findings_doc.get("findings") or []:
            if f.get("status", "open") != "open":
                continue
            rel = f.get("file", "")
            sev = f.get("severity", "warn")
            findings_by_file[rel][sev] = findings_by_file[rel].get(sev, 0) + 1
            findings_by_file[rel]["total"] += 1

    # Build file-level DAG: dep_file -> dependent_file
    deps_of: Dict[str, Set[str]] = {rel: set() for rel in file_records}
    rev_deps: Dict[str, Set[str]] = defaultdict(set)
    external_modules: Set[str] = set()

    for rel, rec in file_records.items():
        for mod in rec["uses"]:
            provider = mod_to_file.get(mod)
            if provider and provider != rel:
                deps_of[rel].add(provider)
                rev_deps[provider].add(rel)
            elif not provider:
                external_modules.add(mod)

    # Kahn topological layering
    in_degree = {rel: len(deps) for rel, deps in deps_of.items()}
    ready = sorted(rel for rel, deg in in_degree.items() if deg == 0)
    layers: List[Dict[str, Any]] = []
    visited: Set[str] = set()

    layer_idx = 0
    while ready:
        next_ready: List[str] = []
        layer_files = []
        for rel in ready:
            visited.add(rel)
            fcounts = findings_by_file.get(rel, {"build_break": 0, "silent_wrong": 0, "runtime": 0, "warn": 0, "total": 0})
            layer_files.append({
                "file": rel,
                "defines": file_records[rel]["defines"],
                "internal_deps": sorted(deps_of[rel]),
                "open_findings": fcounts,
            })
            for downstream in rev_deps.get(rel, ()):
                in_degree[downstream] -= 1
                if in_degree[downstream] == 0:
                    next_ready.append(downstream)
        layers.append({
            "layer": layer_idx,
            "file_count": len(layer_files),
            "files": layer_files,
        })
        ready = sorted(next_ready)
        layer_idx += 1

    cycles = sorted(rel for rel in file_records if rel not in visited)
    if cycles:
        layers.append({
            "layer": layer_idx,
            "cyclic": True,
            "file_count": len(cycles),
            "files": [
                {
                    "file": rel,
                    "defines": file_records[rel]["defines"],
                    "internal_deps": sorted(deps_of[rel]),
                    "open_findings": findings_by_file.get(rel, {"total": 0}),
                }
                for rel in cycles
            ],
        })

    graph_doc = {
        "schema_version": 1,
        "total_fortran_files": len(file_records),
        "total_modules": len(mod_to_file),
        "external_modules": sorted(external_modules),
        "cyclic_files": cycles,
        "layer_count": len(layers),
        "layers": layers,
    }
    abi_doc = {
        "schema_version": 1,
        "lp64_notes": "Target is Linux aarch64 LP64 (C long = 64-bit); prefer ISO_C_BINDING types and explicit string lengths.",
        "entry_count": len(abi_entries),
        "entries": abi_entries,
    }
    return graph_doc, abi_doc


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-root", type=Path, required=True)
    parser.add_argument("--work-dir", type=Path, help="Optional work dir to write reports/module_graph.json and abi_contract.json")
    parser.add_argument("--findings-json", type=Path, help="Optional findings.json to attach open finding counts")
    args = parser.parse_args(argv)

    fdoc = None
    if args.findings_json and args.findings_json.is_file():
        fdoc = json.loads(args.findings_json.read_text(encoding="utf-8"))

    graph_doc, abi_doc = build_graph(args.project_root.resolve(), fdoc)
    if args.work_dir:
        rdir = args.work_dir.resolve() / "reports"
        rdir.mkdir(parents=True, exist_ok=True)
        (rdir / "module_graph.json").write_text(json.dumps(graph_doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        (rdir / "abi_contract.json").write_text(json.dumps(abi_doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    print(json.dumps({
        "status": "ok",
        "total_fortran_files": graph_doc["total_fortran_files"],
        "total_modules": graph_doc["total_modules"],
        "layer_count": graph_doc["layer_count"],
        "external_modules": graph_doc["external_modules"],
        "cyclic_files": graph_doc["cyclic_files"],
        "abi_entry_count": abi_doc["entry_count"],
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
