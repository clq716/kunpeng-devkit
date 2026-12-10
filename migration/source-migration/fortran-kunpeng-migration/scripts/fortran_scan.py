#!/usr/bin/env python3
"""Format-aware and multi-line logical-statement Fortran migration scanner across 6 domains."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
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

FIXED_EXTS = {".f", ".for", ".ftn", ".f77"}
FREE_EXTS = {".f90", ".f95", ".f03", ".f08", ".f18"}
FORTRAN_EXTS = FIXED_EXTS | FREE_EXTS | {".fpp", ".inc"}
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


def _extract_physical_line(raw_line: str, form: str) -> Tuple[str, bool, Optional[str], bool]:
    """Return (active_code, is_directive, col72_overflow, is_fixed_d_debug)."""
    if DIRECTIVE_RE.match(raw_line):
        return raw_line, True, None, False

    if form == "fixed":
        if not raw_line:
            return "", False, None, False
        if raw_line[0] in ("d", "D"):
            return "", False, None, True
        if raw_line[0] in ("c", "C", "*", "!"):
            return "", False, None, False
        prefix_72 = raw_line[:72]
        code_72, had_bang = _split_inline_comment(prefix_72)
        overflow = None
        if not had_bang and len(raw_line) > 72:
            tail = raw_line[72:]
            stripped_tail = tail.strip()
            if stripped_tail and not stripped_tail.startswith("!") and not re.fullmatch(r"\d{1,8}", stripped_tail):
                overflow = tail.rstrip()
        return code_72, False, overflow, False

    code, _ = _split_inline_comment(raw_line)
    return code, False, None, False


def _build_logical_statements(raw_lines: List[str], form: str) -> List[Tuple[int, str, bool]]:
    """Join fixed-form col-6 and free-form '&' continuations into logical statements (start_line, text, is_directive)."""
    stmts: List[Tuple[int, str, bool]] = []
    cur_line = 0
    cur_parts: List[str] = []
    expecting_free_cont = False

    def flush() -> None:
        nonlocal cur_line, cur_parts, expecting_free_cont
        if cur_parts:
            stmts.append((cur_line, " ".join(cur_parts), False))
        cur_line = 0
        cur_parts = []
        expecting_free_cont = False

    for lineno, raw_line in enumerate(raw_lines, 1):
        code, is_dir, _, _ = _extract_physical_line(raw_line, form)
        if is_dir:
            flush()
            stmts.append((lineno, code, True))
            continue
        if not code.strip():
            continue

        if form == "fixed":
            is_cont = len(code) >= 6 and code[:5].strip() == "" and code[5] not in (" ", "0", "\t")
            if is_cont and cur_parts:
                cur_parts.append(code[6:].strip())
            else:
                flush()
                cur_line = lineno
                cur_parts = [code.strip()]
        else:
            stripped = code.strip()
            if expecting_free_cont and cur_parts:
                if stripped.startswith("&"):
                    stripped = stripped[1:].lstrip()
                has_more = stripped.endswith("&")
                if has_more:
                    stripped = stripped[:-1].rstrip()
                cur_parts.append(stripped)
                expecting_free_cont = has_more
                if not has_more:
                    flush()
            else:
                flush()
                has_more = stripped.endswith("&")
                body = stripped[:-1].rstrip() if has_more else stripped
                cur_line = lineno
                cur_parts = [body]
                expecting_free_cont = has_more
                if not has_more:
                    flush()

    flush()
    return stmts


def _finding_id(rule_id: str, rel_path: str, normalized_line: str) -> str:
    payload = f"{rule_id}|{rel_path}|{normalized_line.strip()}".encode("utf-8", errors="ignore")
    return hashlib.sha1(payload).hexdigest()[:12]


def _compile_rule_regex(rule: Dict[str, Any], key: str = "pattern") -> Optional[re.Pattern[str]]:
    pat = rule.get(key)
    if not pat:
        return None
    flags = re.IGNORECASE if "IGNORECASE" in str(rule.get("flags", "")) else 0
    return re.compile(pat, flags)


def _scan_fortran_file(fpath: Path, rel: str, form: str, rules: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    raw_lines = fpath.read_text(encoding="utf-8", errors="ignore").splitlines()
    findings: List[Dict[str, Any]] = []
    is_lowercase_ext = fpath.suffix in {".f", ".for", ".ftn", ".f77", ".f90", ".f95", ".f03", ".f08", ".f18"}

    col72_rule = next((r for r in rules if r.get("detector") == "fixed_col72_code"), None)
    tab_rule = next((r for r in rules if r.get("detector") == "fixed_leading_tab"), None)
    d_debug_rule = next((r for r in rules if r.get("detector") == "fixed_d_debug_line"), None)
    raw_rules = [
        (r, _compile_rule_regex(r))
        for r in rules
        if r.get("detector") == "regex_raw"
        and (r.get("applies_to") != "fortran_lowercase" or is_lowercase_ext)
    ]

    # Pass 1: physical line checks
    for lineno, raw_line in enumerate(raw_lines, 1):
        _, _, overflow, is_d_debug = _extract_physical_line(raw_line, form)
        if tab_rule and form == "fixed" and raw_line and raw_line[0] not in ("c", "C", "*", "!", "d", "D") and "\t" in raw_line[:6]:
            findings.append({
                "id": _finding_id(tab_rule["id"], rel, raw_line),
                "rule_id": tab_rule["id"],
                "severity": tab_rule["severity"],
                "category": tab_rule.get("category", "format"),
                "file": rel,
                "line": lineno,
                "snippet": raw_line.strip()[:160],
                "message": tab_rule["message"],
                "fix_guidance": tab_rule["fix_guidance"],
                "status": "open",
            })
        if d_debug_rule and is_d_debug:
            findings.append({
                "id": _finding_id(d_debug_rule["id"], rel, raw_line),
                "rule_id": d_debug_rule["id"],
                "severity": d_debug_rule["severity"],
                "category": d_debug_rule.get("category", "dialect"),
                "file": rel,
                "line": lineno,
                "snippet": raw_line.strip()[:160],
                "message": d_debug_rule["message"],
                "fix_guidance": d_debug_rule["fix_guidance"],
                "status": "open",
            })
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
        for rule, rx in raw_rules:
            if rx and rx.search(raw_line):
                findings.append({
                    "id": _finding_id(rule["id"], rel, raw_line),
                    "rule_id": rule["id"],
                    "severity": rule["severity"],
                    "category": rule.get("category", "preprocess"),
                    "file": rel,
                    "line": lineno,
                    "snippet": raw_line.strip()[:160],
                    "message": rule["message"],
                    "fix_guidance": rule["fix_guidance"],
                    "status": "open",
                })

    # Pass 2: multi-line logical statements
    regex_rules = [
        (r, _compile_rule_regex(r))
        for r in rules
        if r.get("detector") in ("regex_code", "compiler_or_regex")
        and r.get("applies_to") in ("fortran", "fortran_or_build", "c_interop")
    ]
    for start_line, stmt, is_dir in _build_logical_statements(raw_lines, form):
        if not stmt.strip():
            continue
        stmt_no_str = _strip_string_literals(stmt)
        for rule, rx in regex_rules:
            if rx is None:
                continue
            if rule["id"] == "FRT-DIA-001" and not is_dir:
                continue
            haystack = stmt if rule.get("inspect_strings") else stmt_no_str
            if rx.search(haystack):
                findings.append({
                    "id": _finding_id(rule["id"], rel, stmt),
                    "rule_id": rule["id"],
                    "severity": rule["severity"],
                    "category": rule.get("category", "dialect"),
                    "file": rel,
                    "line": start_line,
                    "snippet": stmt.strip()[:160],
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
    waiver_rule = next((r for r in rules if r.get("forbidden_unwaived_flags")), None)
    fp_rule = next((r for r in rules if r.get("required_flag") == "-ffp-contract=off"), None)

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
                        "category": "implicit_audit",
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
            "category": "implicit_float",
            "file": rel,
            "line": 1,
            "snippet": "Fortran flags defined without -ffp-contract=off",
            "message": fp_rule["message"],
            "fix_guidance": fp_rule["fix_guidance"],
            "status": "open",
        })
    return findings


def _classify_compiler_diag(line: str) -> Optional[Tuple[str, str, str, str]]:
    low = line.lower()
    if "operands of comparison operator" in low and "logical" in low:
        return ("FRT-DIA-002", "build_break", "dialect", "Replace LOGICAL == or /= with .EQV. or .NEQV.")
    if "type mismatch" in low or "rank mismatch" in low or "too few elements" in low:
        return ("FRT-DIA-005", "build_break", "interface", "Fix actual/dummy argument mismatch or add explicit interface.")
    if "array temporary" in low:
        return ("FRT-SEM-002", "warn", "implicit_copy", "Review non-contiguous array slice copy-in/copy-out semantics.")
    if "used uninitialized" in low or "may be used uninitialized" in low:
        return ("FRT-SEM-003", "warn", "implicit_init", "Initialize variable explicitly instead of relying on compiler zero-init.")
    if "error:" in low:
        return ("FRT-DIA-005", "build_break", "dialect", "Resolve compiler frontend syntax/semantic error.")
    return None


def _run_compiler_syntax_probe(project_root: Path, files: List[Path], compiler: str) -> List[Dict[str, Any]]:
    exe = shutil.which(compiler)
    if not exe:
        return []
    findings: List[Dict[str, Any]] = []
    for fpath in files[:50]:
        rel = fpath.relative_to(project_root).as_posix()
        try:
            proc = subprocess.run(
                [exe, "-fsyntax-only", "-Wall", "-Wextra", "-Wargument-mismatch", "-Wuninitialized", "-Warray-temporaries", str(fpath)],
                capture_output=True,
                text=True,
                timeout=30,
                cwd=str(fpath.parent),
            )
        except (OSError, subprocess.SubprocessError):
            continue
        for line in (proc.stderr or "").splitlines():
            classified = _classify_compiler_diag(line)
            if not classified:
                continue
            rid, sev, cat, guidance = classified
            findings.append({
                "id": _finding_id(rid, rel, line),
                "rule_id": rid,
                "severity": sev,
                "category": cat,
                "file": rel,
                "line": 1,
                "snippet": line.strip()[:160],
                "message": "Diagnostic reported by target Fortran compiler frontend.",
                "fix_guidance": guidance,
                "status": "open",
            })
    return findings


def _ingest_devkit_summary(path: Path) -> List[Dict[str, Any]]:
    if not path.is_file():
        return []
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    out: List[Dict[str, Any]] = []
    for item in doc.get("items") or doc.get("rules") or []:
        if not isinstance(item, dict):
            continue
        rel = str(item.get("file") or item.get("path") or "devkit")
        line = int(item.get("line") or 1)
        desc = str(item.get("description") or item.get("message") or item.get("category") or "DevKit finding")
        out.append({
            "id": _finding_id("DEVKIT-SRC-MIG", rel, f"{line}:{desc}"),
            "rule_id": "DEVKIT-SRC-MIG",
            "severity": "warn",
            "category": "devkit_official",
            "file": rel,
            "line": line,
            "snippet": desc[:160],
            "message": desc,
            "fix_guidance": str(item.get("suggestion") or "Review DevKit official scan item and verify against M0 calibrated rules."),
            "status": "open",
        })
    return out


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
    devkit_summary: Optional[Path] = None,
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

    if devkit_summary:
        findings.extend(_ingest_devkit_summary(devkit_summary))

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
    parser.add_argument("--use-compiler", action="store_true", help="Also run target compiler -fsyntax-only diagnostics")
    parser.add_argument("--compiler", default="gfortran")
    parser.add_argument("--devkit-summary", type=Path, help="Optional DevKit devkit_summary.json to merge")
    raw_argv = sys.argv[1:] if argv is None else argv
    args = parser.parse_args(_normalize_dash_values(list(raw_argv), ("--waiver",)))

    res = scan_project(
        args.project_root.resolve(),
        assets_dir=args.assets_dir.resolve(),
        strict_fp=not args.no_strict_fp,
        waivers=set(args.waiver),
        use_compiler=args.use_compiler,
        compiler=args.compiler,
        devkit_summary=args.devkit_summary.resolve() if args.devkit_summary else None,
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
