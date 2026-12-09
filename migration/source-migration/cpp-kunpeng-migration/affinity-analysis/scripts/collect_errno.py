#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""errno / 返回值判断的结构事实收集（PORT-ERRNO-008）。

只回答结构性问题，不给 E1/E2/E3 分类、等价组、修复模板：
  1. 函数内每个 if / else if / while 的完整条件原文（括号配对，含嵌套括号）、
     条件里出现的 E* 符号、数值比较（== -1、< 0、!= 0 …）、是否含 && / ||
  2. 每个 switch 的变量名、case 标签、是否有 default
  3. 函数内出现过的全部 E* 符号，以及提到 errno（或函数内 = errno 赋值过的变量）的代码行
E* 符号按形状匹配（E + 大写字母 + 字母数字），会混入 EOF 之类非 errno 的名字。

候选门槛（数据，不是代码）：函数内有 if/while/switch 的判断式提到 errno 别名或
assets/errno_names.json 里的标准 errno 符号（含 前缀_标准名 形式的别名）才是候选。
只是出现过 E* 符号或 errno 的函数列入 mention_only，不要求逐条判定，但不会隐藏。

用法：python3 collect_errno.py --project-root <DIR> [--out <FILE>]
"""

import argparse
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common  # noqa: E402
from build_refs import _match_pair  # noqa: E402
from collect_arch import index_functions  # noqa: E402

IF_RE = re.compile(r"\b(if|while)\s*\(")
SWITCH_RE = re.compile(r"\bswitch\s*\(\s*([A-Za-z_]\w*)\s*\)")
CASE_RE = re.compile(r"\bcase\s+([^:]+?)\s*:")
DEFAULT_RE = re.compile(r"\bdefault\s*:")
ERRNO_TOKEN_RE = re.compile(r"\bE[A-Z][A-Z0-9_]+\b|\bE2BIG\b")
ERRNO_ALIAS_RE = re.compile(r"\b[A-Za-z]+_(E[A-Z][A-Z0-9]+)\b")
DATA_DIR = Path(__file__).resolve().parent.parent / "assets"
NUM_CMP_RE = re.compile(
    r"(?<![A-Za-z0-9_])([A-Za-z_]\w*)\s*(==|!=|<=|>=|<|>)\s*(-?\d+|0[xX][0-9a-fA-F]+)")
ASSIGN_ERRNO_RE = re.compile(r"(?<![A-Za-z0-9_])([A-Za-z_]\w*)\s*=\s*errno\b")

MAX_CODE_LINES = 80
MAX_CODE_CHARS = 5000


def load_errno_names(path=None):
    return set(json.loads((path or DATA_DIR / "errno_names.json").read_text(
        encoding="utf-8"))["names"])


ERRNO_NAMES = load_errno_names()


def is_errno_symbol(tok):
    return tok in ERRNO_NAMES or (ERRNO_ALIAS_RE.fullmatch(tok) is not None
                                  and ERRNO_ALIAS_RE.fullmatch(tok).group(1) in ERRNO_NAMES)


def _ordered_unique(seq):
    seen, out = set(), []
    for x in seq:
        if x not in seen:
            seen.add(x)
            out.append(x)
    return out


def _squash(s):
    return re.sub(r"\s+", " ", s).strip()


def function_errno_facts(fb, rel, original):
    inner = fb["body"][1:-1]
    off0 = fb["open_off"] + 1
    base = fb["open_line"] - 1
    lm = common.LineMap(fb["body"])

    def line_of(offset):
        return base + lm.line_of(offset)
    aliases = set(ASSIGN_ERRNO_RE.findall(inner)) | {"errno"}
    alias_re = re.compile(r"\b(?:%s)\b" % "|".join(re.escape(a) for a in sorted(aliases)))
    in_lines = inner.splitlines()

    errno_uses = [{"name": m.group(0), "line": line_of(m.start())}
                  for m in ERRNO_TOKEN_RE.finditer(inner)]
    errno_lines = [{"line": i + 1, "text": ln.strip()[:160]}
                   for i, ln in enumerate(in_lines) if alias_re.search(ln)]

    sites = []
    for m in IF_RE.finditer(inner):
        op = m.start() + len(m.group(0)) - 1
        cp = _match_pair(inner, op)
        if cp < 0:
            continue
        cond = _squash(inner[op + 1:cp])
        sites.append({
            "line": line_of(m.start()), "end_line": line_of(cp),
            "keyword": m.group(1), "cond": cond,
            "errnos": _ordered_unique(ERRNO_TOKEN_RE.findall(cond)),
            "errno_symbols": [t for t in _ordered_unique(ERRNO_TOKEN_RE.findall(cond))
                              if is_errno_symbol(t)],
            "num_cmps": [{"var": c[0], "op": c[1], "value": c[2]}
                         for c in NUM_CMP_RE.findall(cond)],
            "has_and": "&&" in cond, "has_or": "||" in cond,
            "errno_in_cond": bool(alias_re.search(cond)),
            "depth": inner.count("{", 0, m.start()) - inner.count("}", 0, m.start()),
        })

    switches = []
    for m in SWITCH_RE.finditer(inner):
        bop = m.end()
        while bop < len(inner) and inner[bop].isspace():
            bop += 1
        if bop >= len(inner) or inner[bop] != "{":
            continue
        bcp = common.match_brace(inner, bop)
        if bcp < 0:
            continue
        block = inner[bop + 1:bcp]
        switches.append({
            "line": line_of(m.start()), "end_line": line_of(bcp),
            "var": m.group(1), "errno_var": m.group(1) in aliases,
            "cases": [_squash(c) for c in CASE_RE.findall(block)],
            "has_default": bool(DEFAULT_RE.search(block)),
            "errnos": _ordered_unique(ERRNO_TOKEN_RE.findall(block)),
            # switch 是否属于 errno 判断只看 case 标签，不看分支体里的语句
            "errno_symbols": [t for t in _ordered_unique(
                t for c in CASE_RE.findall(block) for t in ERRNO_TOKEN_RE.findall(c))
                if is_errno_symbol(t)],
        })

    if not errno_uses and not errno_lines and not switches:
        return None
    has_decision = any(s["errno_in_cond"] or s["errno_symbols"] for s in sites) or any(
        s["errno_var"] or s["errno_symbols"] for s in switches)
    o_lines = original.splitlines()
    code_lines = o_lines[fb["open_line"] - 1:fb["close_line"]]
    code = "\n".join(code_lines[:MAX_CODE_LINES])
    if len(code_lines) > MAX_CODE_LINES:
        code += "\n... (truncated)"
    return {
        "id": "errno:%s:%s" % (rel, fb["key"]),
        "kind": "errno",
        "file": rel,
        "func": fb["name"],
        "func_key": fb["key"],
        "line": fb["open_line"],
        "end_line": fb["close_line"],
        "errnos_in_function": _ordered_unique(u["name"] for u in errno_uses),
        "errno_uses": errno_uses,
        "errno_aliases": sorted(aliases),
        "errno_lines": errno_lines,
        "sites": sites,
        "switches": switches,
        "code": code[:MAX_CODE_CHARS],
        "has_errno_decision": has_decision,
    }


def mention_only(rec):
    return {"id": rec["id"], "file": rec["file"], "func": rec["func"], "func_key": rec["func_key"],
            "line": rec["line"], "errnos_in_function": rec["errnos_in_function"],
            "e_shaped_tokens_in_decisions": _ordered_unique(
                t for s in rec["sites"] + rec["switches"] for t in s["errnos"]),
            "reason": "函数内没有对 errno / 标准 E* 符号的判断，只是出现过 E 开头的符号或 errno"}


def file_errno_facts(root, rel):
    f = Path(root) / rel
    original = common.read_text(f)
    stripped = common.strip_comments_and_strings(original)
    out = []
    for fb in index_functions(stripped, original):
        rec = function_errno_facts(fb, rel, original)
        if rec is not None:
            out.append(rec)
    return out


def collect(root):
    root = Path(root).resolve()
    candidates, mention = [], []
    for abs_path, rel in common.iter_source_files(root):
        original = common.read_text(abs_path)
        stripped = common.strip_comments_and_strings(original)
        for fb in index_functions(stripped, original):
            rec = function_errno_facts(fb, rel, original)
            if rec is None:
                continue
            (candidates if rec["has_errno_decision"] else mention).append(rec)
    return {"source_root": str(root), "generated_by": "collect_errno.py",
            "candidates": candidates,
            "mention_only": [mention_only(r) for r in mention]}


def main():
    ap = argparse.ArgumentParser(description="errno / 返回值判断结构事实收集")
    ap.add_argument("--project-root", required=True)
    ap.add_argument("--out", help="默认输出到 stdout")
    args = ap.parse_args()
    root = Path(args.project_root).resolve()
    if not root.is_dir():
        print(json.dumps({"execution_status": "failed", "error": "project-root 不存在"}))
        return 1
    result = collect(root)
    out = json.dumps(result, ensure_ascii=False, indent=2) + "\n"
    if args.out:
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(out, encoding="utf-8")
        print(json.dumps({"execution_status": "ok", "out": args.out,
                          "candidates": len(result["candidates"]),
                          "mention_only": len(result["mention_only"])}, ensure_ascii=False))
    else:
        sys.stdout.write(out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
