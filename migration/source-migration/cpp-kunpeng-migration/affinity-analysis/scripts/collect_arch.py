#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""双架构 / 占位实现的结构事实收集（PORT-DUALARCH-003 / PORT-STUB-006）。

只回答结构性问题，不给 severity / decision / 建议文案：
  1. 文件里有哪些条件分支：条件原文、行范围、体内代码行数、体内 #error/#if 0、
     占位注释、兄弟分支
  2. 候选函数的函数体形态（仅常量 return / 空 / 其它）、return 语句、所在分支、
     附近占位注释、同名符号在其它位置的出现形态（定义 / 声明 / 调用 / 初始化）
  3. 文件被哪些构建规则引用（build_refs.py）
候选 id 用文件路径 + 函数名 + 条件原文定位，修复后行号变化不影响匹配。

用法：python3 collect_arch.py --project-root <DIR> [--out <FILE>]
"""

import argparse
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common  # noqa: E402
from build_refs import (collect_build_refs, _match_pair,  # noqa: E402
                        _arch_from_path)

X86_SRC_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:__x86_64__?|__x86_64|__amd64__?|"
    r"_M_X64|_M_AMD64|"
    r"__i[3-6]86__?|__i386|x86_64|amd64|i[3-6]86|_M_IX86)(?![A-Za-z0-9])")
ARM_SRC_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:__aarch64__?|_M_ARM64|aarch64|arm64|__arm__|"
    r"__arm64__|__arm_arch\w*|__ARM_ARCH\w*|"
    r"__arm_neon(?:__)?|__ARM_NEON(?:__)?|"
    r"__arm_feature_\w+|__ARM_FEATURE_\w+|_M_ARM)(?![A-Za-z0-9])")
ABI_TOKENS_RE = re.compile(
    r"(?i)__WORDSIZE|__SIZEOF_|SIZEOF_|__ILP32__|__LP64__|__BYTE_ORDER|"
    r"__ORDER_|__POINTER_WIDTH__")
PP_DIRECTIVE_RE = re.compile(r"^[ \t]*#[ \t]*(if|ifdef|ifndef|elif|else|endif)\b")
PP_COND_RE = re.compile(r"^[ \t]*#[ \t]*(?:if|ifdef|ifndef|elif|else|endif)\b")

MARKER_RE = re.compile(r"\b(?:TODO|FIXME|XXX|HACK|stub|placeholder|unimplemented|"
                       r"not implemented)\w*", re.I)
ARCH_WORD_RE = re.compile(r"aarch64|arm64|\barm\b|__arm__|x86_64|\bx86\b|amd64|i386|i686", re.I)
CONST_RET_RE = re.compile(r"return\s+(?:0|0L|0LL|-1|-1L|-1LL|NULL|nullptr|false|true)\s*;")
RETURN_RE = re.compile(r"return\s+([^;]*);")
ERROR_DIRECTIVE_RE = re.compile(r"#\s*(?:error|warning|if\s+0)\b")

X86_INTRIN_INCLUDE_RE = re.compile(
    r"^\s*#\s*include\s*[<\"](?:immintrin|x86intrin|emmintrin|smmintrin|nmmintrin|"
    r"tmmintrin|pmmintrin|mmintrin|ammintrin|bmiintrin|avxintrin|avx2intrin|"
    r"avx512\w*intrin)\.h[>\"]", re.I)
_GUARD_IF_RE = re.compile(r"^\s*#\s*(?:ifndef\s+(\w+)|if\s+!\s*defined\s*\(?\s*(\w+)\s*\)?)\s*$")
_DEFINE_RE = re.compile(r"^\s*#\s*define\s+(\w+)")
SYMBOL_CALL_RE = re.compile(r"\b([A-Za-z_]\w*)\s*\(")
# 只含取反 ARM 宏的条件：`#ifndef __aarch64__` / `#if !defined(__aarch64__)`
NEG_ARM_ONLY_RE = re.compile(
    r"^\s*#\s*(?:ifndef\s+(?:__aarch64__?|_m_arm64|__arm64__?|__arm__|_m_arm)\s*$"
    r"|if\s+!\s*defined\s*\(?\s*(?:__aarch64__?|_m_arm64|__arm64__?|__arm__|_m_arm)\s*\)?\s*$)",
    re.I)

MARKER_WINDOW = 400
SMALL_STMT_COUNT = 4
MAX_CODE_LINES = 60
MAX_CODE_CHARS = 4000


# ---------------------------------------------------------------------------
# 预处理分支
# ---------------------------------------------------------------------------

def _norm_defined(cond):
    return re.sub(r"\bdefined\s*\(\s*([^()]+?)\s*\)", r"\1", cond)


def _positive_hit(cond, pattern):
    norm = _norm_defined(cond)
    for m in pattern.finditer(norm):
        pre = norm[max(0, m.start() - 5):m.start()]
        post = norm[m.end():m.end() + 5]
        if re.search(r"!\s*$|\bNOT\s*$", pre, re.I):
            continue
        if re.match(r"\s*!=", post):
            continue
        return True
    return False


def _mask_negated_groups(cond):
    chars = list(cond)
    i = 0
    while i < len(cond):
        if cond[i] == "!" and (i + 1 >= len(cond) or cond[i + 1] != "="):
            j = i + 1
            while j < len(cond) and cond[j].isspace():
                j += 1
            if j < len(cond) and cond[j] == "(":
                depth, k = 0, j
                while k < len(cond):
                    if cond[k] == "(":
                        depth += 1
                    elif cond[k] == ")":
                        depth -= 1
                        if depth == 0:
                            break
                    k += 1
                for t in range(i, min(k + 1, len(chars))):
                    chars[t] = " "
                i = k + 1
                continue
        i += 1
    return "".join(chars)


def _arch_of_cond(cond):
    cond = _mask_negated_groups(cond)
    x = _positive_hit(cond, X86_SRC_RE)
    a = _positive_hit(cond, ARM_SRC_RE)
    if x and a:
        return "both"
    return "x86" if x else ("arm" if a else None)


def _directive_condition(kind, text):
    body = re.sub(r"^[ \t]*#[ \t]*(?:if|ifdef|ifndef|elif)\b", "", text, count=1).strip()
    if kind == "ifdef":
        body = "defined(" + body + ")"
    elif kind == "ifndef":
        body = "!defined(" + body + ")"
    return body


def classify_branch_arch(kind, text):
    """条件分支里出现的架构宏：x86 / arm / both / None；else / endif 原样返回。"""
    if kind in ("else", "endif"):
        return kind
    return _arch_of_cond(_directive_condition(kind, text))


def _pp_directives(lines):
    out, i = [], 0
    while i < len(lines):
        m = PP_DIRECTIVE_RE.match(lines[i])
        if not m:
            i += 1
            continue
        start, buf = i, lines[i]
        while buf.rstrip().endswith("\\") and i + 1 < len(lines):
            i += 1
            buf = buf.rstrip()[:-1] + " " + lines[i]
        out.append({"line": start, "end": i, "kind": m.group(1), "text": buf})
        i += 1
    return out


def parse_pp_frames(stripped):
    """返回 [#if 帧]，每帧 branches=[{arch,cond,kind,start,body_start,end}]（0 基）。"""
    slines = stripped.splitlines()
    frames, stack = [], []
    for d in _pp_directives(slines):
        k = d["kind"]
        if k in ("if", "ifdef", "ifndef"):
            fr = {"branches": []}
            stack.append(fr)
            frames.append(fr)
            fr["branches"].append(_new_branch(k, d))
        elif k in ("elif", "else"):
            if not stack:
                continue
            fr = stack[-1]
            if fr["branches"]:
                fr["branches"][-1]["end"] = d["line"]
            fr["branches"].append(_new_branch(k, d))
        elif k == "endif":
            if not stack:
                continue
            fr = stack.pop()
            if fr["branches"] and fr["branches"][-1]["end"] is None:
                fr["branches"][-1]["end"] = d["line"]
    for fr in frames:
        if fr["branches"] and fr["branches"][-1]["end"] is None:
            fr["branches"][-1]["end"] = len(slines)
    return frames


def _new_branch(kind, d):
    return {"arch": classify_branch_arch(kind, d["text"]),
            "cond": d["text"].strip(), "kind": kind, "start": d["line"],
            "body_start": d["end"] + 1, "end": None}


def comment_only_text(original, stripped):
    """只保留注释文字（代码与空白置空格），行号与原文对齐。"""
    out = []
    for oc, sc in zip(original, stripped):
        if oc == "\n":
            out.append("\n")
        elif sc in " \t" and oc not in " \t\n":
            out.append(oc)
        else:
            out.append(" ")
    return "".join(out)


def markers_in_lines(lines, first_line):
    out = []
    for i, ln in enumerate(lines):
        content = re.sub(r'^[\s/*#]+', '', ln).strip()
        m = MARKER_RE.match(content)
        if m:
            text = ln.strip()
            out.append({"line": first_line + i, "marker": m.group(0),
                        "text": text[:160],
                        "arch_words": ARCH_WORD_RE.findall(text)})
    return out


def _sample(code_lines):
    return [ln.strip()[:120] for ln in code_lines[:8]]


def _mark_negated_arm(frames):
    """`#ifndef __aarch64__ A #else B #endif`：A 是非 ARM 侧，B 是 ARM 侧（词法推断）。"""
    for fr in frames:
        b = fr["branches"]
        if len(b) == 2 and b[0]["arch"] is None and b[1]["kind"] == "else" \
                and NEG_ARM_ONLY_RE.match(b[0]["cond"]):
            b[0]["arch"], b[0]["arch_via"] = "x86", "negated-arm"
            b[1]["arch"], b[1]["arch_via"] = "arm", "negated-arm-else"


def branch_facts(original, stripped, comment, frames):
    """展开所有条件分支的结构事实。"""
    _mark_negated_arm(frames)
    s_lines, o_lines, c_lines = stripped.splitlines(), original.splitlines(), comment.splitlines()
    out = []
    for fi, fr in enumerate(frames):
        sib = [{"index": bi, "kind": b["kind"], "arch": b["arch"],
                "arch_via": b.get("arch_via"), "cond": b["cond"]}
               for bi, b in enumerate(fr["branches"])]
        for bi, b in enumerate(fr["branches"]):
            end = b["end"] if b["end"] is not None else len(s_lines)
            body = s_lines[b["body_start"]:end]
            code = [ln for ln in body if ln.strip() and not ln.lstrip().startswith("#")]
            directives = [ln.strip() for ln in body if ln.lstrip().startswith("#")]
            content = [d for d in directives if not PP_COND_RE.match(d)]
            out.append({
                "id": "branch:%s:f%db%d" % ("%s", fi, bi),
                "frame": fi, "index": bi, "kind": b["kind"],
                "line": b["start"] + 1, "body_first_line": b["body_start"] + 1,
                "body_last_line": end, "cond": b["cond"], "arch": b["arch"],
                "arch_via": b.get("arch_via"),
                "abi_tokens": sorted(set(ABI_TOKENS_RE.findall(_norm_defined(b["cond"])))),
                "code_lines": len(code),
                "body_shape": _code_shape(code) if (code or not content) else "directive-only",
                "content_directives": len(content),
                "content_sample": content[:6],
                "error_directives": [d for d in directives if ERROR_DIRECTIVE_RE.search(d)],
                "directive_count": len(directives),
                "code_sample": _sample(code),
                "markers": markers_in_lines(c_lines[b["body_start"]:end], b["body_start"] + 1),
                "siblings": sib,
            })
    return out


def x86_intrinsic_includes(original, stripped):
    o_lines, s_lines = original.splitlines(), stripped.splitlines()
    stack, top_level, out = [], set(), []
    for i, ln in enumerate(s_lines):
        s = ln.strip()
        m = _GUARD_IF_RE.match(s)
        if m:
            name = m.group(1) or m.group(2)
            is_guard = False
            for j in range(i + 1, min(i + 6, len(s_lines))):
                d = _DEFINE_RE.match(s_lines[j].strip())
                if d:
                    is_guard = d.group(1) == name
                    break
                if s_lines[j].strip():
                    break
            stack.append(is_guard)
            continue
        if re.match(r"#\s*(?:if|ifdef)\b", s):
            stack.append(False)
            continue
        if re.match(r"#\s*endif\b", s):
            if stack:
                stack.pop()
            continue
        if re.match(r"#\s*include\b", s) and i < len(o_lines) and X86_INTRIN_INCLUDE_RE.search(o_lines[i]):
            rec = {"line": i + 1, "code": o_lines[i].strip(),
                   "top_level": not any(not g for g in stack)}
            out.append(rec)
    return out


def _code_shape(code_lines):
    """一段代码的形态：empty / const-return（只有常量 return 语句）/ other。"""
    joined = "\n".join(code_lines)
    if not joined.strip():
        return "empty"
    if CONST_RET_RE.search(joined) and re.sub(r"[\s{};]", "", CONST_RET_RE.sub("", joined)) == "":
        return "const-return"
    return "other"


def _body_shape(fb):
    inner = fb["body"][1:-1] if fb["body"].startswith("{") else fb["body"]
    return _code_shape(inner.splitlines())


def index_functions(stripped, original):
    """函数体列表；同文件同名函数依次加 #2、#3 后缀作为稳定键。"""
    seen, out = {}, []
    for fb in common.find_function_bodies(stripped, original):
        n = seen.get(fb["name"], 0) + 1
        seen[fb["name"]] = n
        fb = dict(fb)
        fb["key"] = fb["name"] if n == 1 else "%s#%d" % (fb["name"], n)
        out.append(fb)
    return out


def find_function(stripped, original, func_key):
    for fb in index_functions(stripped, original):
        if fb["key"] == func_key:
            return fb
    return None


def load_function(root, rel, func_key):
    f = Path(root) / rel
    if not f.is_file():
        return None
    original = common.read_text(f)
    stripped = common.strip_comments_and_strings(original)
    return find_function(stripped, original, func_key)


def _enclosing(branches, open_line):
    idx = open_line - 1
    best = None
    for br in branches:
        if br["body_first_line"] - 1 <= idx < br["body_last_line"]:
            if best is None or (br["body_last_line"] - br["body_first_line"]
                                < best["body_last_line"] - best["body_first_line"]):
                best = br
    if best is None:
        return None
    head = min((b for b in branches if b["frame"] == best["frame"]),
               key=lambda b: b["index"])
    rec = {k: best[k] for k in ("frame", "index", "kind", "line", "cond", "arch")}
    rec["frame_cond"] = head["cond"]
    rec["frame_cond_arch"] = head["arch"]
    return rec


def _classify_use(d, start, paren_off, name):
    s, lm = d["stripped"], d["lm"]
    for b in d["funcs"]:
        if b["sig_off"] <= start <= b["open_off"]:
            return "definition", b["open_line"]
        if b["open_off"] < start < b["close_off"]:
            return "call", lm.line_of(start)
    cp = _match_pair(s, paren_off)
    tail = s[cp + 1:cp + 400] if cp > 0 else s[paren_off + 1:paren_off + 401]
    mm = re.search(r"[;{=]", tail)
    if mm and mm.group(0) == "{":
        return "definition", lm.line_of(start)
    if mm and mm.group(0) == "=":
        return "initializer", lm.line_of(start)
    return "declaration", lm.line_of(start)


def build_symbol_index(data):
    """name -> [(rel, offset)]：全部"标识符 + ("出现位置，一次扫描建好索引。"""
    idx = {}
    for rel in sorted(data):
        for m in SYMBOL_CALL_RE.finditer(data[rel]["stripped"]):
            idx.setdefault(m.group(1), []).append((rel, m.start(1)))
    return idx


def symbol_occurrences(name, rel, self_open_off, data, sym_index=None):
    if sym_index is None:
        sym_index = build_symbol_index(data)
    out = []
    for rel2, start in sym_index.get(name, []):
        if rel2 == rel and start == self_open_off:
            continue
        d = data[rel2]
        paren = start + len(name)
        while paren < len(d["stripped"]) and d["stripped"][paren].isspace():
            paren += 1
        kind, line = _classify_use(d, start, paren, name)
        out.append({"file": rel2, "line": line, "kind": kind})
    return out


def function_facts(fb, rel, original, stripped, comment, branches, build_refs, data, sym_index):
    inner = fb["body"][1:-1]
    prev_end = 0
    for other in data[rel]["funcs"]:
        if other["close_off"] < fb["sig_off"]:
            prev_end = max(prev_end, other["close_off"])
    win_start = max(prev_end + 1, fb["sig_off"] - MARKER_WINDOW)
    c_lines = comment[win_start:fb["close_off"] + 1].splitlines()
    markers = markers_in_lines(c_lines, data[rel]["lm"].line_of(win_start))
    o_lines = original.splitlines()
    code = "\n".join(o_lines[fb["open_line"] - 1:fb["close_line"]])
    if len(o_lines[fb["open_line"] - 1:fb["close_line"]]) > MAX_CODE_LINES:
        code = "\n".join(o_lines[fb["open_line"] - 1:fb["open_line"] - 1 + MAX_CODE_LINES])
        code += "\n... (truncated)"
    rec = {
        "id": "stub:%s:%s" % (rel, fb["key"]),
        "kind": "stub",
        "file": rel,
        "func": fb["name"],
        "func_key": fb["key"],
        "line": fb["open_line"],
        "end_line": fb["close_line"],
        "body_shape": _body_shape(fb),
        "returns": [r.strip() for r in RETURN_RE.findall(inner)],
        "stmt_count": inner.count(";"),
        "enclosing_branch": _enclosing(branches, fb["open_line"]),
        "markers": markers,
        "build_refs": build_refs,
        "code": code[:MAX_CODE_CHARS],
    }
    rec["same_name_elsewhere"] = symbol_occurrences(
        fb["name"], rel, fb["sig_off"], data, sym_index)
    rec["in_function_branches"] = [
        {k: b[k] for k in ("id", "frame", "line", "cond", "arch", "arch_via", "code_lines",
                           "body_shape", "markers", "error_directives", "code_sample")}
        for b in branches if fb["open_line"] <= b["line"] <= fb["close_line"]]
    rec["placeholder_branches"] = _placeholder_branches(rec["in_function_branches"], branches)
    return rec


def _placeholder_branches(inner, branches):
    """函数内"常量 return / 空"的条件分支（带 #error 的不算），并标出占位在哪一侧。"""
    out = []
    for b in inner:
        if b["arch"] not in ("arm", "both", "else") or b["body_shape"] == "other" \
                or b["error_directives"]:
            continue
        side = "arm"
        if b["arch"] != "arm":
            sib = sorted(set(x["arch"] for x in branches
                             if x["frame"] == b["frame"] and x["line"] != b["line"]
                             and x["arch"] not in ("else", None)))
            has_x86, has_arm = "x86" in sib, "arm" in sib
            if has_arm and not has_x86:
                side = "x86-side"
            elif has_x86 and not has_arm:
                side = "non-x86-side"
            elif has_x86 and has_arm:
                side = "other-arch"
            else:
                side = "unknown"
        head = min((x for x in branches if x["frame"] == b["frame"]),
                   key=lambda x: x["index"])
        out.append({"id": b.get("id"), "line": b["line"], "cond": b["cond"], "arch": b["arch"],
                    "frame_cond": head["cond"], "frame_cond_arch": head["arch"],
                    "arch_via": b["arch_via"], "side": side, "code_lines": b["code_lines"],
                    "body_shape": b["body_shape"], "code_sample": b["code_sample"],
                    "markers": b["markers"]})
    return out


def _emit_function(rec):
    enc = rec["enclosing_branch"]
    in_cond = bool(enc) and enc["arch"] in ("arm", "else", "both")
    if rec["placeholder_branches"]:
        return True
    if rec["body_shape"] != "other":
        return bool(rec["markers"]) or in_cond
    return in_cond and bool(rec["markers"])


def analyze_file(root, rel, data, build, sym_index):
    d = data[rel]
    original, stripped = d["original"], d["stripped"]
    comment = comment_only_text(original, stripped)
    frames = parse_pp_frames(stripped)
    branches = branch_facts(original, stripped, comment, frames)
    for br in branches:
        br["id"] = "branch:%s:f%db%d" % (rel, br["frame"], br["index"])
    refs = build["refs"].get(rel, [])
    candidates = []

    includes = x86_intrinsic_includes(original, stripped)
    x86_branches = [b for b in branches if b["arch"] in ("x86", "both")]
    implicit = _implicit_opposite_frames(branches)
    if x86_branches or includes or implicit:
        candidates.append({
            "id": "file:%s" % rel, "kind": "file", "file": rel,
            "x86_branches": [_slim(b) for b in x86_branches],
            "arm_branches": [_slim(b) for b in branches if b["arch"] in ("arm", "both")],
            "other_branches": [_slim(b) for b in branches
                               if b["arch"] not in ("x86", "both", "arm")],
            "x86_intrinsic_includes": includes,
            "implicit_opposite_frames": implicit,
            "path_arch": _arch_from_path(rel),
            "build_refs": refs,
        })

    for br in branches:
        if br["arch"] in ("arm", "both") and br["code_lines"] == 0:
            candidates.append({
                "id": br["id"], "kind": "branch", "file": rel,
                "line": br["line"], "cond": br["cond"], "branch_kind": br["kind"],
                "arch": br["arch"], "code_lines": 0, "body_shape": br["body_shape"],
                "error_directives": br["error_directives"],
                "markers": br["markers"],
                "code_sample": br["code_sample"],
                "siblings": br["siblings"],
                "build_refs": refs,
            })

    for fb in d["funcs"]:
        rec = function_facts(fb, rel, original, stripped, comment, branches, refs, data,
                                 sym_index)
        if _emit_function(rec):
            candidates.append(rec)
    return candidates, branches


def _implicit_opposite_frames(branches):
    """含 ARM 分支、且同一帧里还有 #else / 无架构词 #elif 的帧号。

    这类帧的另一侧没有显式 x86 宏（如 `#if defined(__aarch64__) ... #else rdtsc`），
    是否含 x86-only 代码需要读分支原文才能判断。
    """
    frames = {}
    for b in branches:
        frames.setdefault(b["frame"], set()).add(b["arch"])
    return sorted(f for f, arches in frames.items()
                  if "arm" in arches and (arches & {"else", None}))


def _slim(b):
    return {k: b[k] for k in ("id", "frame", "index", "kind", "line", "body_first_line",
                              "body_last_line", "cond", "arch", "arch_via", "abi_tokens",
                              "code_lines", "body_shape", "error_directives", "code_sample")}


def collect(root):
    root = Path(root).resolve()
    files = common.iter_source_files(root)
    files_index = [rel for _, rel in files]
    build = collect_build_refs(root, files_index)
    data = {}
    for abs_path, rel in files:
        original = common.read_text(abs_path)
        stripped = common.strip_comments_and_strings(original)
        data[rel] = {"original": original, "stripped": stripped,
                     "lm": common.LineMap(original),
                     "funcs": index_functions(stripped, original)}
    sym_index = build_symbol_index(data)
    candidates, files_out = [], {}
    for abs_path, rel in files:
        cands, branches = analyze_file(root, rel, data, build, sym_index)
        candidates.extend(cands)
        files_out[rel] = {
            "path_arch": _arch_from_path(rel),
            "build_ref_count": len(build["refs"].get(rel, [])),
            "branch_count": len(branches),
            "arch_branches": {a: sum(1 for b in branches if b["arch"] == a)
                              for a in ("x86", "arm", "both", "else")},
        }
    return {
        "source_root": str(root),
        "generated_by": "collect_arch.py",
        "build_files": build["build_files"],
        "unreferenced_files": build["unreferenced"],
        "files": files_out,
        "candidates": candidates,
    }


def main():
    ap = argparse.ArgumentParser(description="双架构 / 占位实现结构事实收集")
    ap.add_argument("--project-root", required=True)
    ap.add_argument("--out", help="默认输出到 stdout")
    args = ap.parse_args()
    root = Path(args.project_root).resolve()
    if not root.is_dir():
        print(json.dumps({"execution_status": "failed", "error": "project-root 不存在"}))
        return 1
    result = collect(root)
    out = json.dumps(result, ensure_ascii=False, indent=2) + "\n"
    by_kind = {k: sum(1 for c in result["candidates"] if c["kind"] == k)
               for k in ("file", "stub", "branch")}
    if args.out:
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(out, encoding="utf-8")
        print(json.dumps({"execution_status": "ok", "out": args.out,
                          "files_scanned": len(result["files"]),
                          "candidates": len(result["candidates"]),
                          "by_kind": by_kind}, ensure_ascii=False))
    else:
        sys.stdout.write(out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
