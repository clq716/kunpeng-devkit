#!/usr/bin/env python3
"""嗅探 amd64 Plan 9 汇编文件的上游 C/C++ 生成源码线索。

扫描汇编头注释、同级/父级构建规则与 `//go:build ignore` C 源码，识别 c2goasm、
asm2plan9s、clang/gcc -S 等来源，并将候选 C 文件归类为 portable-c、x86-intrinsic-c
或 inline-asm-c，供后续按符号直接适配到 `c2plan9.py`。只读，纯标准库，Python 3.9+。
"""

from __future__ import annotations

import argparse
from functools import lru_cache
import json
import os
from pathlib import Path
import re
import sys
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

sys.dont_write_bytecode = True
_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

from migration_workspace import EXCLUDED_DIRS, list_git_tracked_relpaths  # noqa: E402
from script_common import extract_build_tags  # noqa: E402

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
_INCLUDE_RE = re.compile(r'(?m)^[ \t]*#[ \t]*include[ \t]*(?:"([^"\n]+)"|<([^>\n]+)>)')
_INLINE_ASM_RE = re.compile(r"\b(?:__asm__|__asm|asm\s+volatile)\b|\basm\s*[({]")
_C_FUNC_DEF_RE = re.compile(
    r"(?m)^[ \t]*((?:static\s+|inline\s+|__inline__\s+|__attribute__\s*\(\([^)]*\)\)\s*|extern\s+|const\s+|volatile\s+|unsigned\s+|signed\s+|struct\s+|enum\s+)*"
    r"[A-Za-z_][A-Za-z0-9_*\s]*?)\s+([A-Za-z_][A-Za-z0-9_]*)\s*\(([^;{}]*)\)\s*\{"
)
_C_KEYWORDS = frozenset({"if", "for", "while", "switch", "return", "sizeof", "typeof", "else", "_Static_assert"})
_GEN_TOOLS = ("c2goasm", "asm2plan9s", "clang", "gcc")


def _strip_c_comments_keep_lines(text: str) -> str:
    """剔除 C 源码中的单行与块注释但保留原换行数，保证行号统计准确且不误伤字符串字面量。"""
    def _repl(match: re.Match) -> str:
        """将命中的注释替换成等量换行符，字符串原样保留。"""
        tok = match.group(0)
        if tok.startswith(("//", "/*")):
            return " " + "\n" * tok.count("\n")
        return tok

    return _C_COMMENT_OR_STR_RE.sub(_repl, text)


def _normalize_sym(name: str) -> str:
    """去除汇编符号前缀与 x86 架构/ISA 后缀并转小写，用于跨语言模糊匹配。"""
    s = name.lstrip("·").split("(", 1)[0].strip()
    s = _ARCH_SUFFIX_RE.sub("", s) or s
    return s.lower()


def _is_rel_skipped(rel: str) -> bool:
    """判断相对路径是否位于需跳过的目录（vendor/testdata/排除目录等）下。"""
    return any(part in SKIP_DIRS for part in Path(rel).parts)


def _is_dir_skipped(directory: Path, root_res: Path) -> bool:
    """判断目标目录是否在项目根外或命中跳过目录集合。"""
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
    """检查目录内非测试 Go 文件是否包含 CGO 引用，避免将活跃 CGO C 文件误判为 Plan 9 生成源。"""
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
    """判断源码头部构建约束是否包含 `ignore` 标记（绕过长许可头限制）。"""
    return any("ignore" in tag for tag in extract_build_tags(text))


@lru_cache(maxsize=1)
def _x86_patterns():
    """预检、上游 C 源匹配与 CGO 核验使用相同的头文件和标识符规则。"""
    path = _SCRIPT_DIR.parent / "assets/plan9-analysis/recognition/c-x86.json"
    rules = json.loads(path.read_text(encoding="utf-8"))
    if rules.get("schema_version") != 1:
        raise ValueError(f"Unsupported C recognition schema in {path}")
    for key in ("headers", "header_families", "tokens"):
        items = rules.get(key)
        if not isinstance(items, list) or not items or not all(isinstance(x, str) and x for x in items):
            raise ValueError(f"Invalid {key} in {path}")
    headers = [re.escape(h) for h in rules["headers"]] + rules["header_families"]
    return re.compile("|".join(headers), re.I), re.compile(r"\b(?:" + "|".join(rules["tokens"]) + r")\b")


def c_arch_signals(text: str) -> Tuple[bool, bool, List[str]]:
    """返回 x86 词法特征、内联汇编及字面量本地包含路径，不推断预处理条件。"""
    headers, tokens = _x86_patterns()
    source = _strip_c_comments_keep_lines(text.replace("\\\n", ""))
    includes = _INCLUDE_RE.findall(source)
    has_header = any(headers.fullmatch(local or system) for local, system in includes)
    code = _C_COMMENT_OR_STR_RE.sub(" ", source)
    return (has_header or bool(tokens.search(code)), bool(_INLINE_ASM_RE.search(code)),
            [local for local, _ in includes if local])


def classify_c_source(root: Path, path: Path, text: str, tracked_set: Optional[Set[str]]) -> Tuple[str, bool, bool]:
    """沿本项目的相对引号包含查找特征。头文件不参与入口及行号匹配。"""
    root = root.resolve()
    entry = path.resolve()
    seen = {entry}
    todo = [entry]
    has_x86 = has_inline = False
    while todo:
        current = todo.pop()
        body = text if current == entry else current.read_text(encoding="utf-8", errors="ignore")
        x86, inline, includes = c_arch_signals(body)
        has_x86 |= x86
        has_inline |= inline
        if has_x86 and has_inline:
            break
        for name in includes:
            if Path(name).is_absolute():
                continue
            header = current.parent / name
            try:
                resolved = header.resolve(strict=True)
                rel = resolved.relative_to(root).as_posix()
            except (OSError, ValueError, RuntimeError):
                continue
            if resolved != Path(os.path.abspath(header)) or resolved in seen:
                continue
            if _is_rel_skipped(rel) or not resolved.is_file():
                continue
            if tracked_set is not None and rel not in tracked_set:
                continue
            seen.add(resolved)
            todo.append(resolved)
    kind = "inline-asm-c" if has_inline else "x86-intrinsic-c" if has_x86 else "portable-c"
    return kind, has_x86, has_inline


def _extract_c_functions(text: str) -> List[Dict[str, Any]]:
    """提取 C 源码顶层函数定义（函数名、行号、static 标志与精简签名）。"""
    stripped = _strip_c_comments_keep_lines(text)
    funcs: List[Dict[str, Any]] = []
    seen: Set[Tuple[str, int]] = set()
    for m in _C_FUNC_DEF_RE.finditer(stripped):
        prefix = " ".join(m.group(1).split())
        fname = m.group(2)
        if fname in _C_KEYWORDS:
            continue
        # 仅采集花括号深度为 0 的顶层定义，避免误匹配函数体内的控制结构。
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


def _find_gen_tool(line_lower: str) -> str:
    """以词边界匹配生成工具名，避免将普通标识符子串误判为编译器名称。"""
    for tname in _GEN_TOOLS:
        if re.search(rf"\b{re.escape(tname)}\b", line_lower):
            return tname
    return ""


def _scan_asm_header_clues(
    asm_path: Path,
    asm_text: str,
    record_ref: Callable[[str, Path, str, str], None],
    evidence: List[str],
) -> str:
    """扫描 `.s` 文件前 40 行注释中的生成器工具线索与显式 C 文件引用。"""
    tool = ""
    for idx, line in enumerate(asm_text.splitlines()[:40], start=1):
        low = line.lower()
        found_tool = _find_gen_tool(low)
        if found_tool and not tool:
            tool = found_tool
        has_origin_kw = bool(found_tool) or any(k in low for k in ("generated from", "compiled from", "source:"))
        refs = _C_REF_RE.findall(line)
        if has_origin_kw or refs:
            if has_origin_kw:
                evidence.append(f"{asm_path.name}:{idx}: {line.strip()}")
            for r in refs:
                record_ref(r, asm_path.parent, f"{asm_path.name}:{idx}", found_tool)
    return tool


def _scan_build_file_clues(
    project_root: Path,
    root_res: Path,
    asm_path: Path,
    tracked_set: Optional[Set[str]],
    tool: str,
    record_ref: Callable[[str, Path, str, str], None],
    evidence: List[str],
) -> str:
    """扫描同级与父级目录中的 Makefile、脚本与 `//go:generate` 指令以发现生成规则。"""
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
            if _is_rel_skipped(rel_src) or (tracked_set is not None and rel_src not in tracked_set):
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
                clue_tool = _find_gen_tool(low)
                refs = _C_REF_RE.findall(line)
                if not clue_tool or not (refs or "c2goasm" in low or "asm2plan9s" in low):
                    continue
                if clue_tool in ("c2goasm", "asm2plan9s") or tool == "":
                    tool = clue_tool
                evidence.append(f"{rel_src}:{idx}: {line.strip()}")
                for r in refs:
                    record_ref(r, sdir, f"{rel_src}:{idx}", clue_tool)
    return tool


def _scan_origin_clues(
    project_root: Path,
    asm_path: Path,
    asm_text: str,
    tracked_set: Optional[Set[str]] = None,
) -> Tuple[str, List[str], List[Dict[str, Any]]]:
    """综合 `.s` 头注释与周边构建脚本，返回 `(生成器工具, 证据行, 显式 C 引用列表)`。"""
    root_res = project_root.resolve()
    evidence: List[str] = []
    explicit_refs: List[Dict[str, Any]] = []
    seen_refs: Set[str] = set()

    def _record_ref(ref_str: str, base_dir: Path, src_label: str, clue_tool: str) -> None:
        """解析候选 C 文件相对引用，在项目根范围内去重登记。"""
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

    tool = _scan_asm_header_clues(asm_path, asm_text, _record_ref, evidence)
    tool = _scan_build_file_clues(project_root, root_res, asm_path, tracked_set, tool, _record_ref, evidence)
    return tool, evidence, explicit_refs


def _collect_candidate_files(
    project_root: Path,
    asm_path: Path,
    explicit_refs: List[Dict[str, Any]],
    tracked_set: Optional[Set[str]] = None,
) -> Dict[str, Dict[str, Any]]:
    """合并显式引用与常见生成器子目录中的候选 C/C++ 文件，并过滤 CGO 包内的活跃 C 文件。"""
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
            if _is_rel_skipped(rel) or (tracked_set is not None and rel not in tracked_set) or rel in candidates:
                continue
            txt = cp.read_text(encoding="utf-8", errors="ignore")
            is_ignored = _has_ignore_build_tag(txt)
            # 在 CGO 包内，只有带 //go:build ignore 的 C 文件才可能是 Plan 9 汇编的离线生成源。
            if has_cgo and not is_ignored:
                continue
            candidates[rel] = {
                "rel": rel,
                "path": cp.resolve(),
                "explicit_ref": False,
                "via": "build-ignore-tag" if is_ignored else "sibling-c-dir",
            }
    return candidates


def _parse_c_candidates(
    root: Path, tracked_set: Optional[Set[str]],
    raw_cands: Dict[str, Dict[str, Any]],
) -> Tuple[List[Dict[str, Any]], List[Tuple[Dict[str, Any], Dict[str, Any]]]]:
    """解析全部候选 C 文件的类型与函数列表，返回 `(候选记录列表, (候选, 函数) 查找表)`。"""
    parsed_cands: List[Dict[str, Any]] = []
    fn_lookup: List[Tuple[Dict[str, Any], Dict[str, Any]]] = []
    for rel in sorted(raw_cands):
        info = raw_cands[rel]
        txt = info["path"].read_text(encoding="utf-8", errors="ignore")
        kind, has_x86, has_inline = classify_c_source(root, info["path"], txt, tracked_set)
        funcs = _extract_c_functions(txt)
        cand_rec = {
            "file": rel,
            "kind": kind,
            "has_x86_intrinsics": has_x86,
            "has_inline_asm": has_inline,
            "has_ignore_tag": _has_ignore_build_tag(txt),
            "explicit_ref": info["explicit_ref"],
            "via": info["via"],
            "functions": funcs,
        }
        parsed_cands.append(cand_rec)
        for fn in funcs:
            fn_lookup.append((cand_rec, fn))
    return parsed_cands, fn_lookup


def _match_symbols_to_c(
    text_symbols: List[str],
    fn_lookup: List[Tuple[Dict[str, Any], Dict[str, Any]]],
    evidence: List[str],
) -> Dict[str, Dict[str, Any]]:
    """按精确/归一化/紧凑名打分为每个汇编 TEXT 符号选出置信度最高的候选 C 函数。"""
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
    return symbol_matches


def sniff_asm_upstream_c(
    project_root: Path,
    asm_rel: str,
    text_symbols: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """为指定 amd64 Plan 9 `.s` 文件嗅探上游 C/C++ 生成源码并按符号返回匹配置信度。"""
    root = project_root.resolve()
    asm_path = (Path(asm_rel) if Path(asm_rel).is_absolute() else (root / asm_rel)).resolve()
    if not asm_path.is_file():
        raise FileNotFoundError(f"Assembly file not found: {asm_path}")

    asm_text = asm_path.read_text(encoding="utf-8", errors="ignore")
    if text_symbols is None:
        text_symbols = _TEXT_SYM_RE.findall(asm_text)

    tracked = list_git_tracked_relpaths(root)
    tracked_set: Optional[Set[str]] = set(tracked) if tracked is not None else None
    tool, evidence, explicit_refs = _scan_origin_clues(root, asm_path, asm_text, tracked_set=tracked_set)
    raw_cands = _collect_candidate_files(root, asm_path, explicit_refs, tracked_set=tracked_set)
    parsed_cands, fn_lookup = _parse_c_candidates(root, tracked_set, raw_cands)
    symbol_matches = _match_symbols_to_c(text_symbols, fn_lookup, evidence)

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
    """命令行入口：解析项目与目标 `.s` 路径并输出 JSON 嗅探结果。"""
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--project-root", required=True, type=Path, help="Project root directory")
    ap.add_argument("--asm", required=True, help="Target amd64 .s path (relative to project-root or absolute)")
    ap.add_argument("--symbol", action="append", default=[], help="Optional TEXT symbol filter (repeatable)")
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
