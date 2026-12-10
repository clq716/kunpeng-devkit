#!/usr/bin/env python3
"""Format-aware Fortran dialect, Windows API, build-flag, and ABI scanner."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

sys.dont_write_bytecode = True

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))

from asset_registry import ASSETS_DEFAULT, load_all_rules  # noqa: E402
from migration_workspace import EXCLUDED_DIRS  # noqa: E402
from option_map import map_tokens  # noqa: E402

FIXED_EXTS = {".f", ".for", ".ftn", ".f77"}
FREE_EXTS = {".f90", ".f95", ".f03", ".f08", ".f18"}
FORTRAN_EXTS = FIXED_EXTS | FREE_EXTS | {".fpp", ".inc"}
C_EXTS = {".c", ".h", ".cpp", ".cc", ".cxx", ".hpp"}
BUILD_NAMES = {"cmakelists.txt", "makefile", "gnumakefile", "meson.build", "fpm.toml", "configure.ac"}
DIRECTIVE_RE = re.compile(r"^\s*[!cC*]\s*(?:DEC\$|DIR\$|\$OMP)", re.IGNORECASE)


def _strip_string_literals(line: str) -> str:
    out: List[str] = []
    quote: Optional[str] = None
    i = 0
    while i < len(line):
        ch = line[i]
        if quote:
            if ch == quote:
                if i + 1 < len(line) and line[i + 1] == quote:
                    i += 2
                    continue
                quote = None
                out.append(ch)
            i += 1
            continue
        if ch in ("'", '"'):
            quote = ch
            out.append(ch)
        else:
            out.append(ch)
        i += 1
    return "".join(out)


def _split_inline_comment(line: str) -> Tuple[str, bool]:
    """Return (code_without_inline_comment, had_comment) respecting string literals."""
    quote: Optional[str] = None
    i = 0
    while i < len(line):
        ch = line[i]
        if quote:
            if ch == quote:
                if i + 1 < len(line) and line[i + 1] == quote:
                    i += 2
                    continue
                quote = None
        else:
            if ch in ("'", '"'):
                quote = ch
            elif ch == "!":
                return line[:i], True
        i += 1
    return line, False


def _extract_code_line(raw_line: str, form: str) -> Tuple[str, bool, Optional[str]]:
    """Return (active_code, is_directive, col72_overflow_tail)."""
    if DIRECTIVE_RE.match(raw_line):
        return raw_line, True, None

    if form == "fixed":
        if not raw_line or raw_line[0] in ("c", "C", "*", "!"):
            return "", False, None
        prefix_72 = raw_line[:72]
        code_72, had_bang = _split_inline_comment(prefix_72)
        overflow = None
        if not had_bang and len(raw_line) > 72:
            tail = raw_line[72:]
            stripped_tail = tail.strip()
            # Ignore pure inline comments starting after col 72 or classic 8-digit sequence numbers
            if stripped_tail and not stripped_tail.startswith("!") and not re.fullmatch(r"\d{1,8}", stripped_tail):
                overflow = tail.rstrip()
        return code_72, False, overflow

    # Free form
    code, _ = _split_inline_comment(raw_line)
    return code, False, None


def _finding_id(rule_id: str, rel_path: str, normalized_line: str) -> str:
    payload = f"{rule_id}|{rel_path}|{normalized_line.strip()}".encode("utf-8", errors="ignore")
    return hashlib.sha1(payload).hexdigest()[:12]


def _compile_rule_regex(rule: Dict[str, Any], key: str = "pattern") -> Optional[re.Pattern[str]]:
    pat = rule.get(key)
    if not pat:
        return None
    flags = re.IGNORECASE if "IGNORECASE" in str(rule.get("flags", "")) else 0
    return re.compile(pat, flags)


def _scan_fortran_file(
    fpath: Path, rel: str, form: str, rules: List[Dict[str, Any]]
) -> List[Dict[str, Any]]:
    text = fpath.read_text(encoding="utf-8", errors="ignore")
    findings: List[Dict[str, Any]] = []
    regex_rules = [
        (r, _compile_rule_regex(r))
        for r in rules
        if r.get("detector") in ("regex_code", "compiler_or_regex") and r.get("applies_to") in ("fortran", "fortran_or_build", "c_interop")
    ]
    col72_rule = next((r for r in rules if r.get("detector") == "fixed_col72_code"), None)

    for lineno, raw_line in enumerate(text.splitlines(), 1):
        code, is_dir, overflow = _extract_code_line(raw_line, form)
        if col72_rule and overflow is not None:
            findings.append({
                "id": _finding_id(col72_rule["id"], rel, raw_line),
                "rule_id": col72_rule["id"],
                "severity": col72_rule["severity"],
                "category": col72_rule.get("category", "format"),
                "file": rel,
                "line": lineno,
                "snippet": raw_line.strip()[:160],
                "message": col72_rule["message"],
                "fix_guidance": col72_rule["fix_guidance"],
                "status": "open",
            })

        if not code.strip():
            continue

        code_no_str = _strip_string_literals(code)
        for rule, rx in regex_rules:
            if rx is None:
                continue
            if rule["id"] == "FRT-DIALECT-001" and not is_dir:
                continue
            haystack = code if rule.get("inspect_strings") else code_no_str
            if rx.search(haystack):
                findings.append({
                    "id": _finding_id(rule["id"], rel, raw_line),
                    "rule_id": rule["id"],
                    "severity": rule["severity"],
                    "category": rule.get("category", "dialect"),
                    "file": rel,
                    "line": lineno,
                    "snippet": raw_line.strip()[:160],
                    "message": rule["message"],
                    "fix_guidance": rule["fix_guidance"],
                    "status": "open",
                })
    return findings


def _scan_build_file(
    fpath: Path, rel: str, rules: List[Dict[str, Any]], strict_fp: bool, waivers: set[str]
) -> List[Dict[str, Any]]:
    text = fpath.read_text(encoding="utf-8", errors="ignore")
    findings: List[Dict[str, Any]] = []
    build_regex_rules = [
        (r, _compile_rule_regex(r))
        for r in rules
        if r.get("detector") in ("build_flag_regex", "regex_code")
        and r.get("applies_to") in ("build", "fortran_or_build")
    ]
    waiver_rule = next((r for r in rules if r["id"] == "FRT-WAIVER-008"), None)
    fp_rule = next((r for r in rules if r["id"] == "FRT-FLOAT-002"), None)

    forbidden = set((waiver_rule or {}).get("forbidden_unwaived_flags") or [])
    saw_fflags = False
    saw_fp_off = "-ffp-contract=off" in text

    for lineno, raw_line in enumerate(text.splitlines(), 1):
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if re.search(r"\b(?:FFLAGS|FCFLAGS|CMAKE_Fortran_FLAGS)\b", stripped):
            saw_fflags = True
        for rule, rx in build_regex_rules:
            if rx and rx.search(stripped):
                findings.append({
                    "id": _finding_id(rule["id"], rel, stripped),
                    "rule_id": rule["id"],
                    "severity": rule["severity"],
                    "category": rule.get("category", "build"),
                    "file": rel,
                    "line": lineno,
                    "snippet": stripped[:160],
                    "message": rule["message"],
                    "fix_guidance": rule["fix_guidance"],
                    "status": "open",
                })
        if waiver_rule:
            for tok in re.findall(r"(?<![A-Za-z0-9_-])-[A-Za-z0-9_=-]+", stripped):
                if tok in forbidden and tok not in waivers:
                    findings.append({
                        "id": _finding_id(waiver_rule["id"], rel, f"{lineno}:{tok}"),
                        "rule_id": waiver_rule["id"],
                        "severity": waiver_rule["severity"],
                        "category": "audit",
                        "file": rel,
                        "line": lineno,
                        "snippet": f"{tok} in {stripped[:120]}",
                        "message": f"{waiver_rule['message']} ({tok})",
                        "fix_guidance": waiver_rule["fix_guidance"],
                        "status": "open",
                    })

    if strict_fp and fp_rule and saw_fflags and not saw_fp_off:
        findings.append({
            "id": _finding_id(fp_rule["id"], rel, "missing_ffp_contract_off"),
            "rule_id": fp_rule["id"],
            "severity": fp_rule["severity"],
            "category": "numeric",
            "file": rel,
            "line": 1,
            "snippet": "Fortran flags defined without -ffp-contract=off",
            "message": fp_rule["message"],
            "fix_guidance": fp_rule["fix_guidance"],
            "status": "open",
        })
    return findings


def _run_compiler_syntax_probe(project_root: Path, files: List[Path], compiler: str) -> List[Dict[str, Any]]:
    exe = shutil.which(compiler)
    if not exe:
        return []
    findings: List[Dict[str, Any]] = []
    for fpath in files[:50]:
        rel = fpath.relative_to(project_root).as_posix()
        try:
            proc = subprocess.run(
                [exe, "-fsyntax-only", "-Wall", "-Wargument-mismatch", str(fpath)],
                capture_output=True,
                text=True,
                timeout=30,
                cwd=str(fpath.parent),
            )
        except (OSError, subprocess.SubprocessError):
            continue
        if proc.returncode == 0:
            continue
        for line in (proc.stderr or "").splitlines():
            if "Error:" in line or "Type mismatch" in line or "Rank mismatch" in line:
                findings.append({
                    "id": _finding_id("FRT-IFACE-004", rel, line),
                    "rule_id": "FRT-IFACE-004",
                    "severity": "build_break",
                    "category": "interface",
                    "file": rel,
                    "line": 1,
                    "snippet": line.strip()[:160],
                    "message": "Compiler syntax/interface error reported by -fsyntax-only.",
                    "fix_guidance": "Fix the reported interface/type error before building.",
                    "status": "open",
                })
                break
    return findings


def _render_brief(findings: List[Dict[str, Any]]) -> str:
    by_sev: Dict[str, int] = {}
    by_file: Dict[str, List[Dict[str, Any]]] = {}
    for f in findings:
        by_sev[f["severity"]] = by_sev.get(f["severity"], 0) + 1
        by_file.setdefault(f["file"], []).append(f)

    lines = [
        "# Fortran 扫描发现摘要",
        "",
        f"- 总计: {len(findings)} 条（`build_break={by_sev.get('build_break', 0)}`, `silent_wrong={by_sev.get('silent_wrong', 0)}`, `runtime={by_sev.get('runtime', 0)}`, `warn={by_sev.get('warn', 0)}`）",
        "",
    ]
    for rel in sorted(by_file):
        lines.append(f"## `{rel}`")
        for item in by_file[rel][:25]:
            lines.append(f"- [{item['severity']}] `{item['id']}` ({item['rule_id']}) L{item['line']}: {item['message']} | `{item['snippet']}`")
        if len(by_file[rel]) > 25:
            lines.append(f"- ... 其余 {len(by_file[rel]) - 25} 条见 findings.json")
        lines.append("")
    return "\n".join(lines)


def scan_project(
    project_root: Path,
    assets_dir: Path = ASSETS_DEFAULT,
    strict_fp: bool = True,
    waivers: Optional[set[str]] = None,
    use_compiler: bool = False,
    compiler: str = "gfortran",
) -> Dict[str, Any]:
    rules = load_all_rules(assets_dir)
    waiver_set = waivers or set()
    findings: List[Dict[str, Any]] = []
    fortran_paths: List[Path] = []
    scanned_files = 0

    for root, dirs, files in os.walk(project_root):
        dirs[:] = sorted(d for d in dirs if d not in EXCLUDED_DIRS and not d.startswith("."))
        for fname in sorted(files):
            fpath = Path(root) / fname
            rel = fpath.relative_to(project_root).as_posix()
            suf = fpath.suffix.lower()
            low = fname.lower()
            if suf in FORTRAN_EXTS:
                scanned_files += 1
                fortran_paths.append(fpath)
                form = "fixed" if suf in FIXED_EXTS else "free"
                findings.extend(_scan_fortran_file(fpath, rel, form, rules))
            elif low in BUILD_NAMES or suf in (".cmake", ".mk", ".vfproj"):
                scanned_files += 1
                findings.extend(_scan_build_file(fpath, rel, rules, strict_fp, waiver_set))

    if use_compiler and fortran_paths:
        findings.extend(_run_compiler_syntax_probe(project_root, fortran_paths, compiler))

    # Deduplicate identical finding IDs
    dedup: Dict[str, Dict[str, Any]] = {}
    for f in findings:
        dedup.setdefault(f["id"], f)
    unique = list(dedup.values())

    counts: Dict[str, int] = {"build_break": 0, "silent_wrong": 0, "runtime": 0, "warn": 0}
    for f in unique:
        counts[f["severity"]] = counts.get(f["severity"], 0) + 1

    return {
        "schema_version": 1,
        "project_root": str(project_root),
        "scanned_files": scanned_files,
        "total_findings": len(unique),
        "severity_counts": counts,
        "findings": unique,
    }


def _normalize_dash_values(argv: List[str], value_flags: Tuple[str, ...]) -> List[str]:
    out: List[str] = []
    i = 0
    while i < len(argv):
        tok = argv[i]
        if tok in value_flags and i + 1 < len(argv):
            out.append(f"{tok}={argv[i + 1]}")
            i += 2
            continue
        out.append(tok)
        i += 1
    return out


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-root", type=Path, required=True)
    parser.add_argument("--work-dir", type=Path, help="Work directory to write reports/findings.json and findings_brief.md")
    parser.add_argument("--assets-dir", type=Path, default=ASSETS_DEFAULT)
    parser.add_argument("--no-strict-fp", action="store_true")
    parser.add_argument("--waiver", action="append", default=[], help="Registered compiler waiver flags")
    parser.add_argument("--use-compiler", action="store_true", help="Also run gfortran -fsyntax-only if installed")
    parser.add_argument("--compiler", default="gfortran")
    raw_argv = sys.argv[1:] if argv is None else argv
    args = parser.parse_args(_normalize_dash_values(list(raw_argv), ("--waiver",)))

    res = scan_project(
        args.project_root.resolve(),
        assets_dir=args.assets_dir.resolve(),
        strict_fp=not args.no_strict_fp,
        waivers=set(args.waiver),
        use_compiler=args.use_compiler,
        compiler=args.compiler,
    )
    if args.work_dir:
        rdir = args.work_dir.resolve() / "reports"
        rdir.mkdir(parents=True, exist_ok=True)
        (rdir / "findings.json").write_text(json.dumps(res, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        (rdir / "findings_brief.md").write_text(_render_brief(res["findings"]), encoding="utf-8")
    print(json.dumps({
        "status": "ok",
        "scanned_files": res["scanned_files"],
        "total_findings": res["total_findings"],
        "severity_counts": res["severity_counts"],
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
