#!/usr/bin/env python3
"""Sniff upstream C/C++ generator sources for amd64 Plan 9 assembly files.

Detects origins such as c2goasm, asm2plan9s, clang/gcc -S build rules, and
`//go:build ignore` C source files inside the same or sibling generator dirs,
classifying candidates as portable-c, x86-intrinsic-c, or inline-asm-c.

Python 3.9+ compatible, stdlib only, read-only on target projects.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import sys
from typing import Any, Dict, List, Optional, Set, Tuple

sys.dont_write_bytecode = True
_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

try:
    from migration_workspace import EXCLUDED_DIRS, list_git_tracked_relpaths
except ImportError:
    EXCLUDED_DIRS = frozenset({
        ".git", ".svn", ".hg", ".idea", ".vscode", ".vs", ".zcode", ".opencode",
        ".claude", ".cursor", ".codex", ".continue", ".trae", ".gemini", ".dsh",
        "node_modules", ".venv", "venv", "__pycache__", ".cache",
    })

    def list_git_tracked_relpaths(root: Path) -> Optional[List[str]]:
        return None

C_SUFFIXES = (".c", ".cc", ".cpp", ".cxx")
COMMON_GEN_SUBDIRS = ("_c", "c", "csrc", "src", "asm", "gen", "_gen", "_src")
SKIP_DIRS = frozenset({".git", ".svn", ".hg", "vendor", "testdata", "node_modules"}) | EXCLUDED_DIRS

_C_COMMENT_OR_STR_RE = re.compile(
    r'"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'|//[^\n]*|/\*[\s\S]*?\*/'
)
_C_REF_RE = re.compile(r'([A-Za-z0-9_./-]+\.(?:c|cc|cpp|cxx))\b')
_TEXT_SYM_RE = re.compile(r"(?m)^\s*TEXT\s+([^\s(]+)")
_ARCH_SUFFIX_RE = re.compile(
    r"(?:_?(?:avx512\w*|avx2|avx|sse\d*|bmi2|bmi|amd64|x86_64|x64|asm))+$",
    re.I,
)
_X86_INTRINSIC_HDR_RE = re.compile(
    r'#\s*include\s*[<"](?:immintrin|x86intrin|emmintrin|pmmintrin|tmmintrin|smmintrin|nmmintrin|wmmintrin|avx\w*intrin|ammintrin)\.h[>"]'
)
_X86_INTRINSIC_TOK_RE = re.compile(r"\b(?:_mm|_mm256|_mm512|__m128|__m256|__m512)\w*")
_INLINE_ASM_RE = re.compile(r"\b(?:__asm__|asm\s+volatile|asm)\s*[({]")
_C_FUNC_DEF_RE = re.compile(
    r"(?m)^[ \t]*((?:static\s+|inline\s+|__inline__\s+|__attribute__\s*\(\([^)]*\)\)\s*|extern\s+|const\s+|volatile\s+|unsigned\s+|signed\s+|struct\s+|enum\s+)*"
    r"[A-Za-z_][A-Za-z0-9_*\s]*?)\s+([A-Za-z_][A-Za-z0-9_]*)\s*\(([^;{}]*)\)\s*\{"
)
_C_KEYWORDS = frozenset({"if", "for", "while", "switch", "return", "sizeof", "typeof", "else", "_Static_assert"})


def _strip_c_comments_keep_lines(text: str) -> str:
    def _repl(match: re.Match) -> str:
        tok = match.group(0)
        if tok.startswith(("//", "/*")):
            return "\n" * tok.count("\n")
        return tok

    return _C_COMMENT_OR_STR_RE.sub(_repl, text)


def _normalize_sym(name: str) -> str:
    s = name.lstrip("·").split("(", 1)[0].strip()
    s = _ARCH_SUFFIX_RE.sub("", s) or s
    return s.lower()


def _is_rel_skipped(rel: str) -> bool:
    return any(part in SKIP_DIRS for part in Path(rel).parts)


def _is_dir_skipped(directory: Path, root_res: Path) -> bool:
    try:
        rel_parts = directory.resolve().relative_to(root_res).parts
    except ValueError:
        return True
    return any(part in SKIP_DIRS for part in rel_parts)


def _dir_has_cgo(
    directory: Path,
    root_res: Optional[Path] = None,
    tracked_set: Optional[Set[str]] = None,
) -> bool:
    if not directory.is_dir():
        return False
    for gp in sorted(directory.glob("*.go")):
        if gp.name.endswith("_test.go"):
            continue
        if tracked_set is not None and root_res is not None:
            try:
                rel = gp.resolve().relative_to(root_res).as_posix()
            except ValueError:
                continue
            if rel not in tracked_set:
                continue
        txt = gp.read_text(encoding="utf-8", errors="ignore")
        if 'import "C"' in txt or "#cgo " in txt:
            return True
    return False


def _has_ignore_build_tag(text: str) -> bool:
    for line in text.splitlines()[:25]:
        s = line.strip()
        if s.startswith("//go:build") and "ignore" in s:
            return True
        if s.startswith("// +build") and "ignore" in s:
            return True
    return False


def _classify_c_source(text: str) -> Tuple[str, bool, bool]:
    stripped = _strip_c_comments_keep_lines(text)
    has_inline = bool(_INLINE_ASM_RE.search(stripped))
    has_x86 = bool(_X86_INTRINSIC_HDR_RE.search(stripped) or _X86_INTRINSIC_TOK_RE.search(stripped))
    if has_inline:
        return "inline-asm-c", has_x86, has_inline
    if has_x86:
        return "x86-intrinsic-c", has_x86, has_inline
    return "portable-c", has_x86, has_inline


def _extract_c_functions(text: str) -> List[Dict[str, Any]]:
    stripped = _strip_c_comments_keep_lines(text)
    funcs: List[Dict[str, Any]] = []
    seen: Set[Tuple[str, int]] = set()
    for m in _C_FUNC_DEF_RE.finditer(stripped):
        prefix = " ".join(m.group(1).split())
        fname = m.group(2)
        if fname in _C_KEYWORDS:
            continue
        # Ensure we are at top level (brace depth 0 before match)
        pre = stripped[: m.start()]
        if pre.count("{") != pre.count("}"):
            continue
        line_no = pre.count("\n") + 1
        if (fname, line_no) in seen:
            continue
        seen.add((fname, line_no))
        params = " ".join(m.group(3).split())
        funcs.append({
            "name": fname,
            "line": line_no,
            "is_static": bool(re.search(r"\bstatic\b", prefix)),
            "signature": f"{prefix} {fname}({params})".strip(),
        })
    return funcs


def _scan_origin_clues(
    project_root: Path,
    asm_path: Path,
    asm_text: str,
    tracked_set: Optional[Set[str]] = None,
) -> Tuple[str, List[str], List[Dict[str, Any]]]:
    """Scan .s header comments and sibling build/generate files for C generator clues."""
    root_res = project_root.resolve()
    tool = ""
    evidence: List[str] = []
    explicit_refs: List[Dict[str, Any]] = []
    seen_refs: Set[str] = set()

    def _record_ref(ref_str: str, base_dir: Path, src_label: str, clue_tool: str) -> None:
        raw = ref_str.strip()
        if not raw or raw.startswith("/"):
            return
        for cand_base in (base_dir, asm_path.parent, project_root):
            resolved = (cand_base / raw).resolve()
            try:
                rel = resolved.relative_to(root_res).as_posix()
            except ValueError:
                continue
            if _is_rel_skipped(rel):
                continue
            if tracked_set is not None and rel not in tracked_set:
                continue
            if resolved.is_file() and resolved.suffix.lower() in C_SUFFIXES and rel not in seen_refs:
                seen_refs.add(rel)
                explicit_refs.append({"rel": rel, "path": resolved, "via": src_label, "tool": clue_tool})
                break

    header_lines = asm_text.splitlines()[:40]
    for idx, line in enumerate(header_lines, start=1):
        low = line.lower()
        found_tool = ""
        for tname in ("c2goasm", "asm2plan9s", "clang", "gcc"):
            if tname in low:
                found_tool = tname
                break
        if found_tool and not tool:
            tool = found_tool
        has_origin_kw = any(k in low for k in ("c2goasm", "asm2plan9s", "generated from", "compiled from", "source:", "clang", "gcc"))
        refs = _C_REF_RE.findall(line)
        if has_origin_kw or refs:
            if has_origin_kw:
                evidence.append(f"{asm_path.name}:{idx}: {line.strip()}")
            for r in refs:
                _record_ref(r, asm_path.parent, f"{asm_path.name}:{idx}", found_tool)

    # Check Makefiles, shell scripts, and //go:generate lines in asm dir & parent dir
    scan_dirs = [asm_path.parent]
    if asm_path.parent != project_root and asm_path.parent.parent.is_dir():
        scan_dirs.append(asm_path.parent.parent)

    for sdir in scan_dirs:
        if _is_dir_skipped(sdir, root_res):
            continue
        for entry in sorted(sdir.iterdir()):
            if not entry.is_file() or entry.is_symlink():
                continue
            try:
                rel_src = entry.resolve().relative_to(root_res).as_posix()
            except ValueError:
                continue
            if _is_rel_skipped(rel_src):
                continue
            if tracked_set is not None and rel_src not in tracked_set:
                continue
            ename = entry.name
            is_build = ename in ("Makefile", "makefile", "GNUmakefile") or entry.suffix in (".mk", ".sh")
            is_go = entry.suffix == ".go" and not ename.endswith("_test.go")
            if not (is_build or is_go):
                continue
            txt = entry.read_text(encoding="utf-8", errors="ignore")
            for idx, line in enumerate(txt.splitlines(), start=1):
                if is_go and not line.lstrip().startswith("//go:generate"):
                    continue
                low = line.lower()
                clue_tool = ""
                for tname in ("c2goasm", "asm2plan9s", "clang", "gcc"):
                    if re.search(rf"\b{tname}\b", low):
                        clue_tool = tname
                        break
                refs = _C_REF_RE.findall(line)
                if not clue_tool or not (refs or "c2goasm" in low or "asm2plan9s" in low):
                    continue
                if clue_tool in ("c2goasm", "asm2plan9s") or tool == "":
                    tool = clue_tool
                evidence.append(f"{rel_src}:{idx}: {line.strip()}")
                for r in refs:
                    _record_ref(r, sdir, f"{rel_src}:{idx}", clue_tool)

    return tool, evidence, explicit_refs


def _collect_candidate_files(
    project_root: Path,
    asm_path: Path,
    explicit_refs: List[Dict[str, Any]],
    tracked_set: Optional[Set[str]] = None,
) -> Dict[str, Dict[str, Any]]:
    candidates: Dict[str, Dict[str, Any]] = {}
    root_res = project_root.resolve()

    for item in explicit_refs:
        candidates[item["rel"]] = {
            "rel": item["rel"],
            "path": item["path"],
            "explicit_ref": True,
            "via": item["via"],
        }

    search_dirs: List[Path] = [asm_path.parent]
    for sub in COMMON_GEN_SUBDIRS:
        p = asm_path.parent / sub
        if p.is_dir():
            search_dirs.append(p)
    if asm_path.parent != root_res and asm_path.parent.parent.is_dir():
        parent_dir = asm_path.parent.parent
        for sub in ("_c", "c", "csrc"):
            p = parent_dir / sub
            if p.is_dir():
                search_dirs.append(p)

    cgo_cache: Dict[Path, bool] = {}
    for sdir in search_dirs:
        if _is_dir_skipped(sdir, root_res):
            continue
        if sdir not in cgo_cache:
            cgo_cache[sdir] = _dir_has_cgo(sdir, root_res=root_res, tracked_set=tracked_set)
        has_cgo = cgo_cache[sdir]
        for cp in sorted(sdir.iterdir()):
            if not cp.is_file() or cp.is_symlink() or cp.suffix.lower() not in C_SUFFIXES:
                continue
            try:
                rel = cp.resolve().relative_to(root_res).as_posix()
            except ValueError:
                continue
            if _is_rel_skipped(rel) or (tracked_set is not None and rel not in tracked_set):
                continue
            if rel in candidates:
                continue
            txt = cp.read_text(encoding="utf-8", errors="ignore")
            is_ignored = _has_ignore_build_tag(txt)
            # In CGO packages, only treat //go:build ignore files (not active CGO C files) as Plan 9 origins
            if has_cgo and not is_ignored:
                continue
            candidates[rel] = {
                "rel": rel,
                "path": cp.resolve(),
                "explicit_ref": False,
                "via": "build-ignore-tag" if is_ignored else "sibling-c-dir",
            }
    return candidates


def sniff_asm_upstream_c(
    project_root: Path,
    asm_rel: str,
    text_symbols: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Sniff upstream C/C++ generator files for a Plan 9 amd64 .s file."""
    root = project_root.resolve()
    asm_path = Path(asm_rel) if Path(asm_rel).is_absolute() else (root / asm_rel)
    asm_path = asm_path.resolve()
    if not asm_path.is_file():
        raise FileNotFoundError(f"Assembly file not found: {asm_path}")

    asm_text = asm_path.read_text(encoding="utf-8", errors="ignore")
    if text_symbols is None:
        text_symbols = _TEXT_SYM_RE.findall(asm_text)

    tracked = list_git_tracked_relpaths(root)
    tracked_set: Optional[Set[str]] = set(tracked) if tracked is not None else None
    tool, evidence, explicit_refs = _scan_origin_clues(root, asm_path, asm_text, tracked_set=tracked_set)
    raw_cands = _collect_candidate_files(root, asm_path, explicit_refs, tracked_set=tracked_set)

    parsed_cands: List[Dict[str, Any]] = []
    fn_lookup: List[Tuple[Dict[str, Any], Dict[str, Any]]] = []
    for rel in sorted(raw_cands):
        info = raw_cands[rel]
        txt = info["path"].read_text(encoding="utf-8", errors="ignore")
        kind, has_x86, has_inline = _classify_c_source(txt)
        funcs = _extract_c_functions(txt)
        is_ignored = _has_ignore_build_tag(txt)
        cand_rec = {
            "file": rel,
            "kind": kind,
            "has_x86_intrinsics": has_x86,
            "has_inline_asm": has_inline,
            "has_ignore_tag": is_ignored,
            "explicit_ref": info["explicit_ref"],
            "via": info["via"],
            "functions": funcs,
        }
        parsed_cands.append(cand_rec)
        for fn in funcs:
            fn_lookup.append((cand_rec, fn))

    symbol_matches: Dict[str, Dict[str, Any]] = {}
    for sym in text_symbols:
        clean_sym = sym.lstrip("·")
        norm_sym = _normalize_sym(sym)
        compact_sym = norm_sym.replace("_", "")
        best: Optional[Tuple[int, Dict[str, Any]]] = None
        for cand_rec, fn in fn_lookup:
            fn_name = fn["name"]
            fn_low = fn_name.lower()
            fn_norm = _normalize_sym(fn_name)
            fn_compact = fn_norm.replace("_", "")
            score = 0
            if fn_name == clean_sym:
                score = 100
            elif fn_low == norm_sym:
                score = 90
            elif fn_norm == norm_sym:
                score = 80
            elif compact_sym and fn_compact == compact_sym:
                score = 70
            elif compact_sym and (compact_sym in fn_compact or fn_compact in compact_sym) and min(len(compact_sym), len(fn_compact)) >= 5:
                score = 50
            if score == 0:
                continue
            if not fn["is_static"]:
                score += 10
            if cand_rec["explicit_ref"] or cand_rec["has_ignore_tag"]:
                score += 10
            confidence = "high" if score >= 90 else ("medium" if score >= 70 else "low")
            cand_match = {
                "file": cand_rec["file"],
                "func": fn_name,
                "line": fn["line"],
                "kind": cand_rec["kind"],
                "confidence": confidence,
                "signature": fn["signature"],
                "evidence": evidence[:5] if evidence else [cand_rec["via"]],
            }
            if best is None or score > best[0]:
                best = (score, cand_match)
        if best is not None:
            symbol_matches[sym] = best[1]

    # Only keep candidates that are explicitly referenced, matched a symbol, or carry ignore/generator markers
    matched_files = {m["file"] for m in symbol_matches.values()}
    filtered_cands = [
        c for c in parsed_cands
        if c["explicit_ref"] or c["has_ignore_tag"] or c["file"] in matched_files
    ]
    found = bool(symbol_matches) or any(c["explicit_ref"] or c["has_ignore_tag"] for c in filtered_cands)

    return {
        "found": found,
        "file_scope": "git-tracked" if tracked_set is not None else "directory-walk",
        "asm_file": asm_path.relative_to(root).as_posix() if asm_path.is_relative_to(root) else str(asm_path),
        "generator_tool": tool,
        "evidence": evidence,
        "candidates": filtered_cands,
        "symbol_matches": symbol_matches,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--project-root", required=True, type=Path, help="Project root directory")
    ap.add_argument("--asm", required=True, help="Target amd64 .s path (relative to project-root or absolute)")
    ap.add_argument("--symbol", action="append", default=[], help="Optional TEXT symbol filter (repeatable)")
    ap.add_argument("--json", action="store_true", help="Emit JSON output (default)")
    args = ap.parse_args()

    try:
        res = sniff_asm_upstream_c(
            project_root=args.project_root,
            asm_rel=args.asm,
            text_symbols=(args.symbol or None),
        )
        sys.stdout.write(json.dumps(res, ensure_ascii=False, indent=2) + "\n")
        return 0
    except (FileNotFoundError, OSError, ValueError) as exc:
        sys.stderr.write(f"upstream_c_sniff: ERROR: {exc}\n")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
