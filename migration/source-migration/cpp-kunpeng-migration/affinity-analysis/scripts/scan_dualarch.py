#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""场景 A/B 检测（PORT-DUALARCH-003 / PORT-STUB-006）：条件编译分支分类 +
构建路径证据判定 + ARM 占位实现识别 → dualarch-workset.json、excluded_files.txt。
规则与 schema 见 ../SKILL.md §5~§7；AI 只回写 items[].decision / identified_issues。
用法：python3 scan_dualarch.py --project-root <DIR> --work-dir <DIR> [--out <FILE>]

设计要点（与真实工程对齐）：
- 架构判定按“预处理分支”而非单行：续行 `\\` 会拼接，否定式提及（`!= ARM64`、
  `!defined`）不算实现分支，`#define` 行不当作分支。
- ABI/位宽判断（`__ILP32__`、`__WORDSIZE`、`SIZEOF_*`、`__BYTE_ORDER__`）与 x86
  宏同时出现时，视为“位宽适配”而非“x86 专属实现”，不计入 x86 命中。
- 构建证据解析 CMake 变量/派生架构变量/`include(*.cmake)`/`file(GLOB)` 与
  Autotools `*_SOURCES`（构建方言差异不写死到具体工程）。
- 空 ARM 分支（`#elif __aarch64__` 后无实质实现或仅 TODO）作为 B4 形态上报。
"""

import argparse
import fnmatch
import json
import posixpath
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common  # noqa: E402

# C 宏层面的架构标记（大小写敏感，用于行内文本命中）
X86_MACROS = ("__x86_64__", "__i386__", "_M_X64", "_M_IX86", "i686", "amd64", "x86_64")
ARM_MACROS = ("__aarch64__", "__arm__", "arm64")
PP_DIRECTIVE_RE = re.compile(r"^[ \t]*#[ \t]*(if|ifdef|ifndef|elif|else|endif)\b")
TRIGGER_RE = re.compile(r"aarch64|arm64|__aarch64__|__arm__|\bARM\b")
PLACEHOLDER_RE = re.compile(r"\b(?:TODO|FIXME|XXX|not implemented|N/A|stub)\b", re.I)
CONST_RET_RE = re.compile(r"return\s+(?:0|0L|0LL|-1|-1L|-1LL|NULL|nullptr|false|true)\s*;")
TRIGGER_WINDOW = 400

# 顶层无条件包含 x86 intrinsics 头：文件由构建目标选择、源码无架构宏时的兜底信号
X86_INTRIN_INCLUDE_RE = re.compile(
    r"^\s*#\s*include\s*[<\"](?:immintrin|x86intrin|emmintrin|smmintrin|nmmintrin|"
    r"tmmintrin|pmmintrin|mmintrin|ammintrin|bmiintrin|avxintrin|avx2intrin|"
    r"avx512\w*intrin)\.h[>\"]", re.I)
TRANSLATION_INCLUDE_RE = re.compile(r"simde|sse2neon|neon_sse|arm_neon\.h", re.I)
_GUARD_IF_RE = re.compile(
    r"^\s*#\s*(?:ifndef\s+(\w+)|if\s+!\s*defined\s*\(?\s*(\w+)\s*\)?)\s*$")
_DEFINE_RE = re.compile(r"^\s*#\s*define\s+(\w+)")

# 构建脚本里的架构判别（把 `_` 也当分隔符，覆盖 CPU_X86_64 / TARGET_ARCH 等派生变量）
X86_COND_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9])(?:__x86_64__|__amd64__?|__i[3-6]86__?|_m_x64|_m_ix86|"
    r"x86_64|amd64|i[3-6]86|x86|_m_amd64|__x86__)(?![A-Za-z0-9])")
ARM_COND_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9])(?:__aarch64__|_m_arm64|aarch64|arm64|__arm__|_m_arm|"
    r"arm|neon|sve2|sve)(?![A-Za-z0-9])")
# 源码预处理分支：只认编译器预定义/规范架构宏，避免把 TARGET_SIMD_X86、
# ENABLE_ARM_SIMD 这类“指令集特性开关”误判为目标架构分支。
X86_SRC_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9])(?:__x86_64__|__x86_64|__amd64__?|_m_x64|_m_amd64|"
    r"__i[3-6]86__?|__i386|x86_64|amd64|i[3-6]86|_m_ix86)(?![A-Za-z0-9])")
ARM_SRC_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9])(?:__aarch64__?|_m_arm64|aarch64|arm64|__arm__|"
    r"__arm64__|__arm_arch\w*|__arm_neon(?:__)?|__arm_feature_\w+|_m_arm)(?![A-Za-z0-9])")

# 位宽 / ABI / 字节序判别：与架构宏同时出现时不构成“架构专属实现”
ABI_TOKENS_RE = re.compile(
    r"(?i)__WORDSIZE|__SIZEOF_|SIZEOF_|__ILP32__|__LP64__|__BYTE_ORDER|"
    r"__ORDER_|__POINTER_WIDTH__")

X86_DIR_TOKENS = {"x86", "x86_64", "amd64", "i386", "i686", "sse", "sse2", "sse3",
                  "sse41", "sse42", "ssse3", "avx", "avx2", "avx512", "mmx"}
ARM_DIR_TOKENS = {"aarch64", "arm64", "arm", "neon", "sve", "sve2"}

VENDOR_TOKENS = {"thirdparty", "third_party", "3rdparty", "3rd_party", "vendor",
                 "vendored", "deps", "bundled"}
TEST_TOKENS = {"test", "tests", "testing", "perf", "bench", "benchmark", "benchmarks",
               "example", "examples", "sample", "samples", "demo", "demos", "fuzz",
               "fuzzer", "dev"}

SRC_TOKEN_RE = re.compile(r"[\w./+\-]+\.(?:c|cc|cpp|cxx|S|asm|ASM)\b")
BUILD_SOURCE_EXTS = set(common.SOURCE_EXTS) | {".asm"}


# ---------------------------------------------------------------------------
# 预处理条件判定
# ---------------------------------------------------------------------------

def _norm_defined(cond):
    return re.sub(r"\bdefined\s*\(\s*([^()]+?)\s*\)", r"\1", cond)


def _positive_hit(cond, pattern):
    """pattern 在条件中是否“肯定式”出现（排除 `!X`、`X !=`、`NOT X`）。"""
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
    """把 `!(...)`（含嵌套）替换为空格，避免组内架构宏被当成正向分支。"""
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


def _arch_of_cond(cond, x86_re=X86_COND_RE, arm_re=ARM_COND_RE):
    cond = _mask_negated_groups(cond)
    x = _positive_hit(cond, x86_re)
    a = _positive_hit(cond, arm_re)
    if x and a:
        return "both"
    if x:
        return "x86"
    if a:
        return "arm"
    return None


def _is_abi_nuance(cond):
    return ABI_TOKENS_RE.search(_norm_defined(cond)) is not None


def _directive_condition(kind, text):
    body = re.sub(r"^[ \t]*#[ \t]*(?:if|ifdef|ifndef|elif)\b", "", text, count=1).strip()
    if kind == "ifdef":
        body = "defined(" + body + ")"
    elif kind == "ifndef":
        body = "!defined(" + body + ")"
    return body


def classify_branch_arch(kind, text):
    if kind == "else":
        return "else"
    if kind == "endif":
        return "endif"
    return _arch_of_cond(_directive_condition(kind, text), X86_SRC_RE, ARM_SRC_RE)


def classify_guard(kind, text):
    """CMake/Make 守卫条件归类：x86 / arm / other。"""
    arch = _arch_of_cond(text)
    if arch == "both":
        return "other"
    return arch or "other"


# ---------------------------------------------------------------------------
# 预处理分支结构
# ---------------------------------------------------------------------------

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
    """返回 [#if 帧]，每帧 branches=[{arch,cond,start,body_start,end}]（0 基）。"""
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
            "cond": d["text"].strip(), "start": d["line"],
            "body_start": d["end"] + 1, "end": None}


def top_level_x86_intrinsic_includes(stripped):
    """返回 include guard 之外（有效条件深度 0）的 x86 intrinsics 头包含。

    仅用于源码无架构宏、实现文件由构建目标选择的场景；include guard 不计入深度。
    """
    lines = stripped.splitlines()
    stack, out = [], []
    for i, ln in enumerate(lines):
        s = ln.strip()
        m = _GUARD_IF_RE.match(s)
        if m:
            name = m.group(1) or m.group(2)
            is_guard = False
            for j in range(i + 1, min(i + 6, len(lines))):
                d = _DEFINE_RE.match(lines[j].strip())
                if d:
                    is_guard = d.group(1) == name
                    break
                if lines[j].strip():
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
        if not any(not g for g in stack) and X86_INTRIN_INCLUDE_RE.search(s):
            out.append({"line": i + 1, "code": ln.strip(), "arch": "x86"})
    return out


def _branch_body(lines, b):
    end = b["end"] if b["end"] is not None else len(lines)
    return lines[b["body_start"]:end]


def _branch_has_impl(body_lines):
    """分支内是否有实质实现（函数体/语句），而非仅 #include/#define/声明。"""
    code = [ln for ln in body_lines if ln.strip() and not ln.lstrip().startswith("#")]
    if not code:
        return False
    joined = "\n".join(code)
    if "{" in joined:
        return True
    if re.search(r"\b(?:return|if|for|while|switch|do|goto)\b\s*[\(\{]", joined):
        return True
    if re.search(r"[^;{}]\s=\s[^=]", joined):
        return True
    return False


def classify_empty_branch(body_stripped, body_orig):
    """空 ARM 分支分类：None=非空；'placeholder'=仅 TODO；'empty'=空。

    带非占位注释的空分支视为作者有意为之（编译器 workaround 等），不再上报，
    避免把“解释性注释 + 空实现”误判为待补齐。
    """
    code = [ln for ln in body_stripped if ln.strip() and not ln.lstrip().startswith("#")]
    if code:
        return None
    for ln in body_stripped:
        if re.match(r"\s*#\s*(include|define|undef|pragma)\b", ln):
            return None
    orig_text = "\n".join(body_orig)
    if PLACEHOLDER_RE.search(orig_text):
        return "placeholder"
    if re.search(r"//|/\*", orig_text):
        return None  # 有解释性注释：视为有意空分支
    return "empty"


# ---------------------------------------------------------------------------
# 构建证据收集
# ---------------------------------------------------------------------------

def _iter_build_files(root, names, suffixes=()):
    for p in root.rglob("*"):
        if not p.is_file():
            continue
        if any(part in common.SKIP_DIRS for part in p.relative_to(root).parts):
            continue
        if p.name in names or p.suffix in suffixes:
            yield p


def _match_pair(text, open_pos):
    """从 '(' 位置做括号深度配对，跳过引号内容；返回 ')' 下标或 -1。"""
    depth, quote, i = 0, None, open_pos
    while i < len(text):
        c = text[i]
        if quote:
            if c == "\\":
                i += 2
                continue
            if c == quote:
                quote = None
        elif c in "'\"":
            quote = c
        elif c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return -1


def _iter_calls(text, name):
    for m in re.finditer(r"\b" + re.escape(name) + r"\s*\(", text):
        op = m.end() - 1
        cp = _match_pair(text, op)
        if cp > 0:
            yield m.start(), op, cp


def _split_args(s):
    """按顶层逗号/空白拆分函数实参，尊重 (), [], {} 与引号。"""
    args, start, depth, quote, i = [], 0, 0, None, 0
    while i < len(s):
        c = s[i]
        if quote:
            if c == "\\":
                i += 2
                continue
            if c == quote:
                quote = None
        elif c in "'\"":
            quote = c
        elif c in "([{":
            depth += 1
        elif c in ")]}":
            depth -= 1
        elif c == "," and depth == 0:
            args.append(s[start:i].strip())
            start = i + 1
        i += 1
    args.append(s[start:].strip())
    return args


def _quoted_tokens(s):
    return re.findall(r"['\"]([^'\"]+)['\"]", s)


def _is_blade_project(root, build_file):
    """祖先目录存在 BLADE_ROOT 即视为 Blade 工程（Blade 的 BUILD 与 Bazel 同名）。"""
    d = build_file.parent
    while d == root or root in d.parents:
        if (d / "BLADE_ROOT").is_file():
            return True
        if d == root:
            return False
        d = d.parent
    return False


def _infer_name_arch(name):
    parts = re.split(r"[^A-Za-z0-9]+", name.lower())
    for p in parts:
        if p in X86_DIR_TOKENS or re.fullmatch(r"(?:sse|avx)\d*f?", p):
            return "x86"
    for p in parts:
        if p in ARM_DIR_TOKENS:
            return "arm"
    return None


def _path_parts(rel):
    return re.split(r"[^A-Za-z0-9]+", rel.lower().replace("\\", "/"))


def _is_x86_path(rel):
    return any(p in X86_DIR_TOKENS for p in _path_parts(rel))


def _is_arm_path(rel):
    return any(p in ARM_DIR_TOKENS for p in _path_parts(rel))


def _is_vendored(rel):
    """内嵌第三方代码：单独计数，不作为迁移阻塞项上报。"""
    return any(p in VENDOR_TOKENS for p in _path_parts(rel))


def _is_test_like(rel):
    return any(p in TEST_TOKENS for p in _path_parts(rel))


def _arch_from_paths(tokens):
    for t in tokens:
        if _is_x86_path(t):
            return "x86"
        if _is_arm_path(t):
            return "arm"
    return None


def _tag_arch(a):
    """无架构守卫/other 守卫下参与构建的文件视为 in_arm。"""
    return "arm" if a in (None, "none", "other") else a


def _detect_translation_layer(files_index):
    """SIMDe/sse2neon 等转译层：x86 intrinsics 在 ARM 上可被头文件转译。"""
    for rel in files_index:
        parts = set(_path_parts(rel))
        if parts & {"simde", "sse2neon", "neon2sse"}:
            return True
    return False


def _expand_glob(root, build_dir, pattern, files_index, recurse):
    pat = pattern.replace("\\", "/").strip()
    if not pat or pat.startswith("/"):
        return []
    try:
        base = build_dir.relative_to(root).as_posix()
    except ValueError:
        base = ""
    norm = posixpath.normpath(posixpath.join(base, pat)) if base else posixpath.normpath(pat)
    out = []
    if recurse:
        d = posixpath.dirname(norm)
        base_pat = posixpath.basename(norm)
        for rel in files_index:
            if rel.startswith(d + "/") and fnmatch.fnmatchcase(
                    posixpath.basename(rel), base_pat):
                out.append(rel)
    else:
        for rel in files_index:
            if fnmatch.fnmatchcase(rel, norm):
                out.append(rel)
    return out


def collect_build_evidence(root, files_index):
    """返回 (evidence, in_arm_bazel, not_in_arm_bazel, in_arm_cfg, not_in_arm_cfg,
    not_in_arm_src, translated)。"""
    evidence = []
    in_arm_bazel, not_in_arm_bazel = set(), set()
    in_arm_cfg, not_in_arm_cfg = set(), set()
    not_in_arm_src = {}
    translated = set()
    root = Path(root)
    base_map = {}
    for rel in files_index:
        base_map.setdefault(Path(rel).name, []).append(rel)
    translation_layer = _detect_translation_layer(files_index)

    def resolve(token, build_dir):
        token = token.replace("\\", "/").strip()
        if not token or token.startswith("/") or "$" in token or ".." in token.split("/"):
            return None
        if Path(token).suffix not in BUILD_SOURCE_EXTS:
            return None
        cand = root / token
        if cand.is_file():
            return token
        cand = build_dir / token
        if cand.is_file():
            try:
                return cand.resolve().relative_to(root.resolve()).as_posix()
            except ValueError:
                pass
        for rel in base_map.get(Path(token).name, []):
            return rel
        return None

    def tag(rel, arch, source):
        if not rel:
            return
        if arch == "arm":
            in_arm_cfg.add(rel)
        elif arch == "x86":
            if translation_layer and _is_x86_path(rel):
                translated.add(rel)
                not_in_arm_src.setdefault(rel, set()).add(source + "|translated")
            else:
                not_in_arm_cfg.add(rel)
                not_in_arm_src.setdefault(rel, set()).add(source)

    # ---- 优先级 1：Bazel / Blade（BUILD 同名，按工程标记与内容识别方言）----
    build_files = list(_iter_build_files(root, {"BUILD", "BUILD.bazel", ".bazelrc"}, {".bzl"}))
    for bf in build_files:
        text = common.read_text(bf)
        bdir = bf.parent
        rel_bf = bf.relative_to(root).as_posix()
        is_blade = (bf.name == "BUILD"
                    and (bool(re.search(r"\bif_else\s*\(|\benv\.get\s*\(", text))
                         or _is_blade_project(root, bf)))
        touched = False
        if is_blade:
            # Blade：srcs/hdrs 无条件进入构建；if_else(cond, arm, other) 按 ARCH 分支
            for s_m in re.finditer(r"(?:srcs|hdrs)\s*=\s*\[(.*?)\]", text, re.S):
                for tok in _quoted_tokens(s_m.group(1)):
                    rel = resolve(tok, bdir)
                    if rel:
                        in_arm_bazel.add(rel)
                        touched = True
            for _, op, cp in _iter_calls(text, "if_else"):
                args = _split_args(text[op + 1:cp])
                if len(args) < 3:
                    continue
                cond = args[0]
                if re.search(r"aarch64|arm64", cond):
                    arm_arg, other_arg = args[1], args[2]
                elif re.search(r"x86_64|amd64|i686|\bx86\b", cond):
                    arm_arg, other_arg = args[2], args[1]
                else:
                    continue
                for tok in _quoted_tokens(arm_arg):
                    rel = resolve(tok, bdir)
                    if rel:
                        in_arm_bazel.add(rel)
                        touched = True
                for tok in _quoted_tokens(other_arg):
                    rel = resolve(tok, bdir)
                    if rel:
                        not_in_arm_bazel.add(rel)
                        not_in_arm_src.setdefault(rel, set()).add("blade:if_else@" + rel_bf)
                        touched = True
        else:
            # select() 条件分支
            for sel_m in re.finditer(r"select\s*\(\s*\{(.*?)\}\s*\)", text, re.S):
                block = sel_m.group(1)
                entries = re.findall(r"['\"]([^'\"]+)['\"]\s*:\s*\[(.*?)\]", block, re.S)
                has_arm_key = any(("aarch64" in k or "arm64" in k) for k, _ in entries)
                for key, files_str in entries:
                    for tok in re.findall(r"['\"]([^'\"]+)['\"]", files_str):
                        rel = resolve(tok, bdir)
                        if not rel:
                            continue
                        if "aarch64" in key or "arm64" in key:
                            in_arm_bazel.add(rel)
                        elif has_arm_key:  # 同一 select 存在 ARM 分支 → 其余分支未纳入 ARM 构建
                            not_in_arm_bazel.add(rel)
                            not_in_arm_src.setdefault(rel, set()).add("bazel:select@" + rel_bf)
                        touched = True
            # glob() / srcs/hdrs 普通列表（剥离 select 块后解析，视为无条件进入构建）
            text_wo_select = re.sub(r"select\s*\(\s*\{.*?\}\s*\)", " ", text, flags=re.S)
            for g_m in re.finditer(r"glob\s*\(\s*\[(.*?)\]", text_wo_select, re.S):
                for pat in re.findall(r"['\"]([^'\"]+)['\"]", g_m.group(1)):
                    for rel in files_index:
                        if (fnmatch.fnmatch(rel, pat)
                                or fnmatch.fnmatch(Path(rel).name, pat)):
                            in_arm_bazel.add(rel)
                            touched = True
            for s_m in re.finditer(r"(?:srcs|hdrs)\s*=\s*\[(.*?)\]", text_wo_select, re.S):
                for tok in re.findall(r"['\"]([^'\"]+)['\"]", s_m.group(1)):
                    rel = resolve(tok, bdir)
                    if rel:
                        in_arm_bazel.add(rel)
                        touched = True
            # excludes 过滤
            for e_m in re.finditer(r"excludes\s*=\s*\[(.*?)\]", text, re.S):
                for pat in re.findall(r"['\"]([^'\"]+)['\"]", e_m.group(1)):
                    for rel in files_index:
                        if (fnmatch.fnmatch(rel, pat)
                                or fnmatch.fnmatch(Path(rel).name, pat)
                                or rel.startswith(pat.rstrip("/") + "/")):
                            not_in_arm_bazel.add(rel)
                            not_in_arm_src.setdefault(rel, set()).add("bazel:excludes@" + rel_bf)
                            touched = True
        if touched:
            evidence.append({"source": ("blade:" if is_blade else "bazel:") + rel_bf,
                             "decided": "arm_config_resolved"})

    # ---- 优先级 2：CMake（含 *.cmake 模块）----
    cmake_files = list(_iter_build_files(root, {"CMakeLists.txt"}, {".cmake"}))
    for cf in cmake_files:
        _parse_cmake(cf, root, files_index, base_map, translation_layer,
                     in_arm_cfg, not_in_arm_cfg, not_in_arm_src, translated, evidence)

    # ---- 优先级 3：Make / Autotools（含 Makefile.am 的 *_SOURCES）----
    make_files = list(_iter_build_files(
        root, {"Makefile", "makefile", "GNUmakefile", "Makefile.am"}))
    for mf in make_files:
        _parse_make(mf, root, base_map, translation_layer,
                    in_arm_cfg, not_in_arm_cfg, not_in_arm_src, translated, evidence)

    # ---- 优先级 4：排除规则 ----
    for name in (".bazelignore", ".gitignore"):
        f = root / name
        if not f.is_file():
            continue
        for line in f.read_text(encoding="utf-8", errors="replace").splitlines():
            pat = line.strip()
            if not pat or pat.startswith("#"):
                continue
            prefix = pat.rstrip("/")
            for rel in files_index:
                if (rel == pat or rel.startswith(prefix + "/")
                        or fnmatch.fnmatch(rel, pat)):
                    not_in_arm_bazel.add(rel)
                    not_in_arm_src.setdefault(rel, set()).add("ignore:" + name)
    return (evidence, in_arm_bazel, not_in_arm_bazel, in_arm_cfg, not_in_arm_cfg,
            not_in_arm_src, translated)


def _parse_cmake(cf, root, files_index, base_map, translation_layer,
                 in_arm_cfg, not_in_arm_cfg, not_in_arm_src, translated, evidence):
    text = common.read_text(cf)
    rel_cf = cf.relative_to(root).as_posix()
    lines = text.splitlines()
    lm = common.LineMap(text)

    def resolve(token):
        token = token.replace("\\", "/").strip()
        if not token or token.startswith("/") or "$" in token or ".." in token.split("/"):
            return None
        if Path(token).suffix not in BUILD_SOURCE_EXTS:
            return None
        cand = root / token
        if cand.is_file():
            return token
        cand = cf.parent / token
        if cand.is_file():
            try:
                return cand.resolve().relative_to(root.resolve()).as_posix()
            except ValueError:
                pass
        for rel in base_map.get(Path(token).name, []):
            return rel
        return None

    def tag(rel, arch, source):
        if not rel:
            return
        if arch == "arm":
            in_arm_cfg.add(rel)
        elif arch == "x86":
            if translation_layer and _is_x86_path(rel):
                translated.add(rel)
                not_in_arm_src.setdefault(rel, set()).add(source + "|translated")
            else:
                not_in_arm_cfg.add(rel)
                not_in_arm_src.setdefault(rel, set()).add(source)

    # 预扫描 set/list/file 调用，按变量名/路径/所在守卫判定架构
    calls_by_line, covered = {}, set()
    for name in ("set", "list", "file"):
        for start, op, cp in _iter_calls(text, name):
            sl, el = lm.line_of(start), lm.line_of(cp)
            calls_by_line.setdefault(sl, []).append((name, _split_args(text[op + 1:cp])))
            for ln in range(sl, el + 1):
                covered.add(ln)

    guard, arm_aware = [], False

    def top():
        return guard[-1] if guard else None

    def invert(kind):
        anc = next((g for g in reversed(guard[:-1]) if g in ("arm", "x86")), None)
        if kind == "x86":
            return "x86" if anc == "x86" else "arm"
        if kind == "arm":
            return "arm" if anc == "arm" else "x86"
        return "other"

    def handle_call(name, args, gkind):
        if name == "list":
            if len(args) < 2 or args[0].lower() not in ("append", "prepend"):
                return
            var, toks = args[1], args[2:]
            arch = _tag_arch(_infer_name_arch(var) or _arch_from_paths(
                [t for a in toks for t in _quoted_tokens(a) or [a]]) or gkind)
            for tok in toks:
                for t in _quoted_tokens(tok) or SRC_TOKEN_RE.findall(tok):
                    tag(resolve(t), arch, "cmake:list:%s@%s" % (var, rel_cf))
            return
        if name == "file":
            if not args or args[0].upper() not in ("GLOB", "GLOB_RECURSE"):
                return
            recurse = args[0].upper() == "GLOB_RECURSE"
            var = args[1] if len(args) > 1 else ""
            pats = [t for a in args[2:] if a.upper() != "CONFIGURE_DEPENDS"
                    for t in _quoted_tokens(a)]
            arch = _tag_arch(_infer_name_arch(var) or _arch_from_paths(pats) or gkind)
            for pat in pats:
                for rel in _expand_glob(root, cf.parent, pat, files_index, recurse):
                    tag(rel, arch, "cmake:glob:%s@%s" % (var, rel_cf))
            return
        # set(VAR ...)
        if not args:
            return
        var, toks = args[0], args[1:]
        raw = [t for a in toks for t in (_quoted_tokens(a) or [a])]
        arch = _tag_arch(_infer_name_arch(var) or _arch_from_paths(raw) or gkind)
        for t in raw:
            for tok in SRC_TOKEN_RE.findall(t):
                tag(resolve(tok), arch, "cmake:set:%s@%s" % (var, rel_cf))

    i = 0
    while i < len(lines):
        line = lines[i]
        ln = i + 1
        m_elseif = re.match(r"\s*elseif\s*\(", line)
        m_if = re.match(r"\s*if\s*\(", line)
        if m_elseif or m_if:
            off = lm.starts[i] + (m_elseif.end() if m_elseif else m_if.end()) - 1
            cp = _match_pair(text, off)
            cond = text[off + 1:cp] if cp > 0 else line
            gkind = classify_guard("if", cond)
            if m_if:
                guard.append(gkind)
            elif guard:
                guard[-1] = gkind
            if gkind != "other":
                arm_aware = True
            if cp > 0:
                i = lm.line_of(cp)
                continue
            i += 1
            continue
        if re.match(r"\s*else\s*\(", line):
            if guard:
                guard[-1] = invert(guard[-1])
            i += 1
            continue
        if re.match(r"\s*endif\s*\(", line):
            if guard:
                arm_aware = arm_aware or any(g in ("arm", "x86") for g in guard)
                guard.pop()
            i += 1
            continue
        if ln in covered:
            for name, args in calls_by_line.get(ln, []):
                handle_call(name, args, top())
            i += 1
            continue
        gkind = top()
        for tok in SRC_TOKEN_RE.findall(line):
            tag(resolve(tok), _tag_arch(gkind), "cmake:guard@%s" % rel_cf)
        i += 1
    if arm_aware:
        evidence.append({"source": "cmake:" + rel_cf, "decided": "arm_config_found"})


def _parse_make(mf, root, base_map, translation_layer,
                in_arm_cfg, not_in_arm_cfg, not_in_arm_src, translated, evidence):
    text = common.read_text(mf)
    rel_mf = mf.relative_to(root).as_posix()

    def resolve(token):
        token = token.replace("\\", "/").strip()
        if not token or token.startswith("/") or "$" in token or ".." in token.split("/"):
            return None
        if Path(token).suffix not in BUILD_SOURCE_EXTS:
            return None
        cand = root / token
        if cand.is_file():
            return token
        cand = mf.parent / token
        if cand.is_file():
            try:
                return cand.resolve().relative_to(root.resolve()).as_posix()
            except ValueError:
                pass
        for rel in base_map.get(Path(token).name, []):
            return rel
        return None

    def tag(rel, arch, source):
        if not rel:
            return
        if arch == "arm":
            in_arm_cfg.add(rel)
        elif arch == "x86":
            if translation_layer and _is_x86_path(rel):
                translated.add(rel)
                not_in_arm_src.setdefault(rel, set()).add(source + "|translated")
            else:
                not_in_arm_cfg.add(rel)
                not_in_arm_src.setdefault(rel, set()).add(source)

    guard = None
    arch_aware = False
    in_assign = False
    for line in text.splitlines():
        if in_assign:
            in_assign = line.rstrip().endswith("\\")
            continue
        m_assign = re.match(r"^\s*([A-Za-z0-9_]+)\s*[:+]?=", line)
        if m_assign and (_infer_name_arch(m_assign.group(1))
                         or m_assign.group(1).upper().endswith("_SOURCES")):
            in_assign = line.rstrip().endswith("\\")
            continue
        if re.match(r"\s*if(?:eq|neq)\b", line):
            arm = bool(ARM_COND_RE.search(line))
            x86 = bool(X86_COND_RE.search(line))
            if arm and not x86:
                guard = "arm"
            elif x86 and not arm:
                guard = "x86"
            else:
                guard = "other"
            if guard != "other":
                arch_aware = True
            continue
        if re.match(r"\s*else\b", line):
            if guard == "arm":
                guard = "x86"
            elif guard == "x86":
                guard = "arm"
            continue
        if re.match(r"\s*endif\b", line):
            guard = None
            continue
        for tok in SRC_TOKEN_RE.findall(line):
            tag(resolve(tok), _tag_arch(guard), "make:guard@%s" % rel_mf)

    # Autotools / automake：*_SOURCES 参与编译；架构命名的变量（lsrc_x86_64、
    # lsrc_aarch64 等）按变量名判定架构，覆盖 configure 选择架构源列表的写法。
    logical = text.replace("\\\n", " ")
    for m in re.finditer(r"^\s*([A-Za-z0-9_]+)\s*[:+]?=\s*(.*)$", logical, re.M):
        var, body = m.group(1), m.group(2)
        varch = _infer_name_arch(var)
        if not varch and not var.upper().endswith("_SOURCES"):
            continue
        if varch:
            arch_aware = True
        arch = _tag_arch(varch)
        for tok in SRC_TOKEN_RE.findall(body):
            tag(resolve(tok), arch, "make:var:%s@%s" % (var, rel_mf))
    if arch_aware or "aarch64" in text:
        evidence.append({"source": "make:" + rel_mf, "decided": "arm_config_found"})


def decide_build_path(rel, category, in_arm_bazel, not_in_arm_bazel,
                      in_arm_cfg, not_in_arm_cfg, translated):
    """证据优先级：显式排除/分支 > CMake/Make 引用 > 文件内宏组合 > 目录弱信号。"""
    if rel in not_in_arm_bazel:
        return "not_in_arm_build"
    if rel in in_arm_bazel or rel in in_arm_cfg:
        return "in_arm_build"
    if rel in not_in_arm_cfg:
        if rel in translated:
            return "unknown"
        return "not_in_arm_build"
    if category in ("dual-arch", "arm-only"):
        return "in_arm_build"  # 文件已含 ARM 分支，表明其被纳入 ARM 编译
    if _is_arm_path(rel):
        return "in_arm_build"
    return "unknown"


# ---------------------------------------------------------------------------
# 场景 A 决策矩阵（suggested_decision, severity, note）
# ---------------------------------------------------------------------------

def suggest_for_dualarch(category, build_path, actionable):
    if build_path == "not_in_arm_build":
        return ("drop", "info", "构建证据：文件未纳入 ARM 构建，整条不报")
    if category == "dual-arch":
        return ("misreport", "info",
                "已有可用 ARM 分支，x86 分支为 x86-only 历史代码，请确认构建未纳入")
    if build_path == "in_arm_build":
        if actionable:
            return ("rewrite", "high",
                    "x86-only 实现参与 ARM 构建且无对等分支，需生成 #if aarch64 实现")
        return ("skip", "info",
                "x86 条件仅用于特性/ABI/include 判断或已有非 x86 回退，无需改写")
    if actionable:
        return ("confirm", "high",
                "构建路径未解析，且存在无对等分支的 x86 实现，需人工确认")
    return ("skip", "info",
            "x86 条件为特性/ABI/include 判断且构建路径未解析，保守跳过")


def suggest_for_stub(build_path, has_reference):
    if build_path == "not_in_arm_build":
        return ("skip", "info", "未进入 ARM 构建路径的占位实现，不进入补齐流程")
    if build_path == "unknown":
        return ("confirm", "high", "构建路径未知，交用户确认是否补齐")
    if has_reference is None:
        return ("rewrite", "high", "无参考实现：给出实现方案并标 high，要求用户确认")
    return ("rewrite", "medium", "有参考实现：按补齐流程生成 ARM64 对等实现")


# ---------------------------------------------------------------------------
# 场景 B：占位实现识别
# ---------------------------------------------------------------------------

def detect_stub_forms(fb, window):
    """返回 forms ⊆ {'B1','B2','B3'}。

    B1：剥离注释后函数体全部语句为常量 return；
    B2：剥离注释后函数体为空；
    B3：占位注释（TODO/FIXME 等）出现在签名/函数体邻近窗口内，
        且函数体本身为 B1/B2 平凡体（避免"实现完整但带 TODO"被误判）。
    """
    inner = fb["body"][1:-1] if fb["body"].startswith("{") else fb["body"]
    stripped_inner = inner.strip()
    forms = []
    if not stripped_inner:
        forms.append("B2")
    remainder = CONST_RET_RE.sub("", inner)
    if CONST_RET_RE.search(inner) and re.sub(r"[\s{};]", "", remainder) == "":
        forms.append("B1")
    if forms and PLACEHOLDER_RE.search(window):
        forms.append("B3")
    return forms


def find_stub_reference(name, category, rel, files_data):
    """参考实现候选：优先同文件 x86 分支；否则跨文件同名符号。"""
    if category == "dual-arch":
        return "same-file: x86 分支（#else / #elif __x86_64__）"
    pat = re.compile(r"\b" + re.escape(name) + r"\s*\(")
    for rel2 in sorted(files_data):
        if rel2 == rel:
            continue
        data = files_data[rel2]
        m = pat.search(data["stripped"])
        if m:
            return "%s:%d" % (rel2, data["lm"].line_of(m.start()))
    return None


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------

def main():
    ap = argparse.ArgumentParser(description="场景 A/B 检测，产出 dualarch-workset.json")
    ap.add_argument("--project-root", required=True, help="源码根目录（建议为工作目录下的副本）")
    ap.add_argument("--work-dir", required=True, help="工作目录，工作集默认写 reports/ 下")
    ap.add_argument("--out", help="工作集输出路径（默认 $WORK_DIR/reports/dualarch-workset.json）")
    args = ap.parse_args()

    root = Path(args.project_root).resolve()
    if not root.is_dir():
        print(json.dumps({"execution_status": "failed", "error": "project-root 不存在"}))
        return 1
    reports_dir = Path(args.work_dir) / "reports"
    reports_dir.mkdir(parents=True, exist_ok=True)
    out_path = Path(args.out) if args.out else reports_dir / "dualarch-workset.json"

    files = common.iter_source_files(root)
    files_index = [rel for _, rel in files]
    (evidence, in_arm_bazel, not_in_arm_bazel, in_arm_cfg, not_in_arm_cfg,
     not_in_arm_src, translated) = collect_build_evidence(root, files_index)

    # 排除扫描对象清单（含证据来源）
    excluded_lines = []
    for rel in sorted(not_in_arm_src):
        excluded_lines.append("%s | %s" % (rel, "; ".join(sorted(not_in_arm_src[rel]))))
    (reports_dir / "excluded_files.txt").write_text(
        "\n".join(excluded_lines) + ("\n" if excluded_lines else ""),
        encoding="utf-8")

    # 先为全部文件建立剥离文本/行号索引，再检测；跨文件参考不依赖遍历顺序
    files_data = {}
    for abs_path, rel in files:
        original = common.read_text(abs_path)
        files_data[rel] = {"original": original,
                           "stripped": common.strip_comments_and_strings(original),
                           "lm": common.LineMap(original)}

    items = []
    n_misreport = n_drop = n_rewrite = n_skip = n_stub = n_abi = n_vendored = 0
    for abs_path, rel in files:
        data = files_data[rel]
        original = data["original"]
        stripped = data["stripped"]

        frames = parse_pp_frames(stripped)
        s_lines = stripped.splitlines()
        o_lines = original.splitlines()

        # 场景 A：真·x86 实现分支（排除 ABI 位宽/否定式/注释）
        x86_hits, arm_present, actionable = [], False, False
        for d in _pp_directives(s_lines):
            arch = classify_branch_arch(d["kind"], d["text"])
            if arch not in ("x86", "both"):
                continue
            if _is_abi_nuance(d["text"]):
                n_abi += 1
                continue
            orig = o_lines[d["line"]] if d["line"] < len(o_lines) else d["text"]
            x86_hits.append({"line": d["line"] + 1, "code": orig.strip(), "arch": "x86"})
        for fr in frames:
            for b in fr["branches"]:
                if b["arch"] in ("arm", "both") and not _is_abi_nuance(b["cond"]):
                    arm_present = True
                if (b["arch"] in ("x86", "both") and len(fr["branches"]) == 1
                        and _branch_has_impl(_branch_body(s_lines, b))
                        and not _is_abi_nuance(b["cond"])):
                    actionable = True

        # 兜底：无架构宏、但顶层无条件包含 x86 intrinsics 头（实现文件由构建目标挑选）
        include_hit = False
        if not x86_hits and not _is_x86_path(rel) and not TRANSLATION_INCLUDE_RE.search(stripped):
            inc = top_level_x86_intrinsic_includes(stripped)
            if inc:
                x86_hits, actionable, include_hit = inc, True, True

        if x86_hits and arm_present:
            category = "dual-arch"
        elif x86_hits:
            category = "x86-only"
        elif arm_present:
            category = "arm-only"
        else:
            category = None

        build_path = decide_build_path(rel, category, in_arm_bazel, not_in_arm_bazel,
                                       in_arm_cfg, not_in_arm_cfg, translated)
        ev_for_file = []
        if rel in not_in_arm_src:
            ev_for_file.extend(sorted(not_in_arm_src[rel]))
        if build_path == "in_arm_build":
            ev_for_file.append("macro:has_arm_branch" if category in ("dual-arch", "arm-only")
                               else "build:referenced")
        if _is_arm_path(rel):
            ev_for_file.append("path:arm-dir")
        if _is_x86_path(rel):
            ev_for_file.append("path:x86-dir")
        if rel in translated:
            ev_for_file.append("simde:possible_translation")
        if include_hit:
            ev_for_file.append("include:x86-intrinsics@L%d" % x86_hits[0]["line"])
            ev_for_file.append("macro:none")

        # 内嵌第三方代码不计入迁移阻塞（x86/arm 由上游维护），仅计数，排除清单仍保留
        if _is_vendored(rel) and (x86_hits or arm_present or frames):
            n_vendored += 1
            continue

        # 场景 A：x86 命中项
        if x86_hits:
            sd, sev, note = suggest_for_dualarch(category, build_path, actionable)
            if _is_test_like(rel) and sd in ("rewrite", "confirm"):
                sd, sev, note = ("skip", "info",
                                 "测试/基准/示例代码，x86 专属分支不阻塞迁移；" + note)
            if sd == "drop":
                n_drop += 1
            elif sd == "misreport":
                n_misreport += 1
            elif sd == "rewrite":
                n_rewrite += 1
            else:
                n_skip += 1
            items.append({
                "kind": "dualarch",
                "origin": "scanner",
                "file": rel,
                "hits": x86_hits,
                "category": category,
                "actionable_x86": actionable,
                "build_path": build_path,
                "evidence": ev_for_file,
                "suggested_decision": sd,
                "decision": None,
                "reference": None,
                "severity": sev,
                "note": note,
            })

        # 场景 B：占位实现（须有 ARM 触发标记）
        for fb in common.find_function_bodies(stripped, original):
            window = original[max(0, fb["sig_off"] - TRIGGER_WINDOW): fb["close_off"] + 1]
            trig = TRIGGER_RE.search(window)
            if not trig:
                continue
            forms = detect_stub_forms(fb, window)
            if not forms:
                continue
            reference = find_stub_reference(fb["name"], category, rel, files_data)
            sd, sev, note = suggest_for_stub(build_path, reference)
            if _is_test_like(rel) and sd in ("rewrite", "confirm"):
                sd, sev, note = ("skip", "info",
                                 "测试/基准/示例代码，占位实现不阻塞迁移；" + note)
            n_stub += 1
            items.append({
                "kind": "stub",
                "origin": "scanner",
                "file": rel,
                "func": fb["name"],
                "line": fb["open_line"],
                "forms": forms,
                "trigger": trig.group(0),
                "category": category or "none",
                "build_path": build_path,
                "evidence": ev_for_file,
                "suggested_decision": sd,
                "decision": None,
                "reference": reference,
                "severity": sev,
                "note": note,
            })

        # 场景 B（B4）：空 ARM 分支 / 仅占位的 #elif __aarch64__
        for fr in frames:
            for b in fr["branches"]:
                if b["arch"] not in ("arm", "both"):
                    continue
                if _is_abi_nuance(b["cond"]):
                    continue
                empty_kind = classify_empty_branch(_branch_body(s_lines, b),
                                                   _branch_body(o_lines, b))
                if empty_kind is None:
                    continue
                ref = None
                for ob in fr["branches"]:
                    if ob is b:
                        continue
                    if ob["arch"] == "x86":
                        ref = "same-file: x86 分支 @L%d" % (ob["start"] + 1)
                        break
                sd, sev, note = suggest_for_stub(build_path, ref)
                if _is_test_like(rel) and sd == "rewrite":
                    sd, sev, note = ("skip", "info",
                                     "测试/基准/示例代码，空 ARM 分支不阻塞迁移；" + note)
                n_stub += 1
                items.append({
                    "kind": "stub",
                    "origin": "scanner",
                    "file": rel,
                    "func": None,
                    "line": b["start"] + 1,
                    "forms": ["B4"],
                    "trigger": "aarch64",
                    "category": category or "arm-only",
                    "build_path": build_path,
                    "evidence": ev_for_file,
                    "suggested_decision": sd,
                    "decision": None,
                    "reference": ref,
                    "severity": sev,
                    "note": "空 ARM 分支（%s）：%s" % (empty_kind, note),
                })

    # 同文件已有可执行 stub 项时，丢弃文件级 misreport（信息性、无动作）避免同文件双报
    stub_files = {it["file"] for it in items
                  if it["kind"] == "stub" and it["suggested_decision"] in ("rewrite", "confirm")}
    if stub_files:
        kept = []
        for it in items:
            if (it["kind"] == "dualarch" and it["file"] in stub_files
                    and it["suggested_decision"] == "misreport"):
                n_misreport -= 1
                continue
            kept.append(it)
        items = kept

    workset = {
        "workset": "dualarch",
        "rule_ids": ["PORT-DUALARCH-003", "PORT-STUB-006"],
        "source_root": str(root),
        "generated_by": "scan_dualarch.py",
        "build_evidence": evidence,
        "abi_nuance_skipped": n_abi,
        "vendored_skipped": n_vendored,
        "items": items,
        "identified_issues": [],
        "status": "pending-ai" if items else "ai-done",
    }
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(workset, ensure_ascii=False, indent=2) + "\n",
                        encoding="utf-8")
    print(json.dumps({
        "execution_status": "ok",
        "workset": str(out_path),
        "files_scanned": len(files),
        "items": len(items),
        "suggested": {"misreport": n_misreport, "drop": n_drop,
                      "rewrite": n_rewrite, "skip": n_skip, "stub": n_stub,
                      "abi_nuance_skipped": n_abi,
                      "vendored_skipped": n_vendored},
        "excluded_files": str(reports_dir / "excluded_files.txt"),
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
