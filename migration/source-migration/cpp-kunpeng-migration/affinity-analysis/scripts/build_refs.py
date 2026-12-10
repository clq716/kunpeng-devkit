#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""构建引用解析：只回答"哪些构建规则、在哪一行、什么条件下、引用了哪些源文件"。

每条引用记录：文件、构建脚本、行号、机制（bazel:select / bazel:glob / bazel:list /
bazel:excludes / blade:list / blade:if_else / cmake:* / make:* / ignore）、条件原文、
由条件原文提取的架构提示。不输出"是否纳入 ARM 构建"的结论，结论由 AI 给出。

用法：python3 build_refs.py --project-root <DIR> [--out <FILE>]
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

BUILD_SOURCE_EXTS = set(common.SOURCE_EXTS) | {".asm"}
SRC_TOKEN_RE = re.compile(r"[\w./+\-]+\.(?:c|cc|cpp|cxx|S|asm|ASM)\b")

X86_COND_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9])(?:__x86_64__|__amd64__?|__i[3-6]86__?|_m_x64|_m_ix86|"
    r"x86_64|amd64|i[3-6]86|x86|_m_amd64|__x86__)(?![A-Za-z0-9])")
ARM_COND_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9])(?:__aarch64__|_m_arm64|aarch64|arm64|__arm__|_m_arm|"
    r"arm)(?![A-Za-z0-9])")

X86_DIR_TOKENS = {"x86", "x86_64", "amd64", "i386", "i686", "sse", "sse2", "sse3",
                  "sse41", "sse42", "ssse3", "avx", "avx2", "avx512", "mmx"}
ARM_DIR_TOKENS = {"aarch64", "arm64", "arm", "neon", "sve", "sve2"}


def _match_pair(text, open_pos):
    """从 '(' 做括号配对，跳过引号内容；返回 ')' 下标或 -1。"""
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
    """按顶层逗号拆分实参，尊重 (), [], {} 与引号。"""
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


def _split_cmake_args(s):
    """CMake 参数按空格和逗号拆分（depth==0），尊重 (), [], {} 与引号。"""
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
        elif depth == 0 and (c == "," or c.isspace()):
            arg = s[start:i].strip()
            if arg:
                args.append(arg)
            start = i + 1
        i += 1
    arg = s[start:].strip()
    if arg:
        args.append(arg)
    return args


def _quoted_tokens(s):
    return re.findall(r"['\"]([^'\"]+)['\"]", s)


def _blank_selects(text):
    """把 select(...) 整体替换为等长空白（保留换行），行号偏移不变。"""
    return re.sub(r"select\s*\(\s*\{.*?\}\s*\)",
                  lambda m: re.sub(r"[^\n]", " ", m.group(0)), text, flags=re.S)


def _arch_hint(cond):
    """条件原文里出现的架构词：arm / x86 / both / None。"""
    if cond is None:
        return None
    a = bool(ARM_COND_RE.search(cond))
    x = bool(X86_COND_RE.search(cond))
    if a and x:
        return "both"
    return "arm" if a else ("x86" if x else None)


def _infer_name_arch(name):
    parts = re.split(r"[^A-Za-z0-9]+", name.lower())
    for p in parts:
        if p in X86_DIR_TOKENS:
            return "x86"
    for p in parts:
        if p in ARM_DIR_TOKENS:
            return "arm"
    return None


def _path_parts(rel):
    return re.split(r"[^A-Za-z0-9]+", rel.lower().replace("\\", "/"))


def _arch_from_path(rel):
    parts = _path_parts(rel)
    if any(p in X86_DIR_TOKENS for p in parts):
        return "x86"
    if any(p in ARM_DIR_TOKENS for p in parts):
        return "arm"
    return None


def _bazel_glob(root, build_dir, pattern, files_index, package_dirs):
    """Bazel glob：只在 BUILD 所在包目录内匹配，`**/` 才递归，且不跨子包。"""
    pat = pattern.replace("\\", "/").strip()
    try:
        base = build_dir.relative_to(root).as_posix()
    except ValueError:
        base = ""
    norm = posixpath.normpath(posixpath.join(base, pat)) if base else posixpath.normpath(pat)
    d, leaf = posixpath.dirname(norm), posixpath.basename(norm)
    top = d[:-3] if d.endswith("/**") else d
    out = []
    for rel in files_index:
        if not fnmatch.fnmatchcase(posixpath.basename(rel), leaf):
            continue
        rdir = posixpath.dirname(rel)
        if rdir != top and not (d.endswith("/**") and rdir.startswith(top + "/")):
            continue
        if base and any(rdir.startswith(pd + "/") for pd in package_dirs):
            continue
        out.append(rel)
    return out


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
        d, base_pat = posixpath.dirname(norm), posixpath.basename(norm)
        for rel in files_index:
            if rel.startswith(d + "/") and fnmatch.fnmatchcase(posixpath.basename(rel), base_pat):
                out.append(rel)
    else:
        for rel in files_index:
            if fnmatch.fnmatchcase(rel, norm):
                out.append(rel)
    return out


def _iter_build_files(root, names, suffixes=()):
    for p in root.rglob("*"):
        if not p.is_file():
            continue
        if any(part in common.SKIP_DIRS for part in p.relative_to(root).parts):
            continue
        if p.name in names or p.suffix in suffixes:
            yield p


def _is_blade_project(root, build_file):
    d = build_file.parent
    while d == root or root in d.parents:
        if (d / "BLADE_ROOT").is_file():
            return True
        if d == root:
            return False
        d = d.parent
    return False


def collect_build_refs(root, files_index):
    """返回 {"build_files": [...], "refs": {源文件: [引用记录...]}}。"""
    root = Path(root)
    refs = {}
    base_map = {}
    for rel in files_index:
        base_map.setdefault(Path(rel).name, []).append(rel)

    def add(rel, build, line, mechanism, cond=None, arch_hint=None, included=True,
            detail=None, exact=True, **extra):
        if not rel:
            return
        rec = {"file": rel, "build": build, "line": line, "mechanism": mechanism,
               "included": included, "exact": exact}
        if cond is not None:
            rec["cond"] = cond
        if arch_hint is not None:
            rec["arch_hint"] = arch_hint
        if detail is not None:
            rec["detail"] = detail
        rec.update(extra)
        refs.setdefault(rel, []).append(rec)

    def resolve(token, build_dir):
        token = token.replace("\\", "/").strip()
        if not token or token.startswith("/") or "$" in token or ".." in token.split("/"):
            return None, True
        if Path(token).suffix not in BUILD_SOURCE_EXTS:
            return None, True
        cand = root / token
        if cand.is_file():
            return token, True
        cand = build_dir / token
        if cand.is_file():
            try:
                return cand.resolve().relative_to(root.resolve()).as_posix(), True
            except ValueError:
                return None, True
        same = base_map.get(Path(token).name, [])
        if len(same) == 1:
            return same[0], False
        return None, True

    # ---- Bazel / Blade（BUILD 同名，按工程标记与内容识别方言）----
    build_files = sorted(_iter_build_files(root, {"BUILD", "BUILD.bazel"}, {".bzl"}))
    package_dirs = {bf.parent.relative_to(root).as_posix()
                    for bf in build_files if bf.name.startswith("BUILD")}
    for bf in build_files:
        text = common.read_text(bf)
        lm = common.LineMap(text)
        bdir = bf.parent
        rel_bf = bf.relative_to(root).as_posix()
        is_blade = (bf.name == "BUILD"
                    and (bool(re.search(r"\bif_else\s*\(|\benv\.get\s*\(", text))
                         or _is_blade_project(root, bf)))
        mechanism_prefix = "blade:" if is_blade else "bazel:"
        for sel_m in re.finditer(r"select\s*\(\s*\{(.*?)\}\s*\)", text, re.S):
            entries = re.findall(r"['\"]([^'\"]+)['\"]\s*:\s*\[(.*?)\]", sel_m.group(1), re.S)
            has_arm_key = any(_arch_hint(k) == "arm" for k, _ in entries)
            for key, files_str in entries:
                line = lm.line_of(max(0, text.find(key, sel_m.start())))
                for tok in re.findall(r"['\"]([^'\"]+)['\"]", files_str):
                    rel, exact = resolve(tok, bdir)
                    add(rel, rel_bf, line, mechanism_prefix + "select", cond=key,
                        arch_hint=_arch_hint(key), select_has_arm_key=has_arm_key,
                        exact=exact)
        for st, op, cp in _iter_calls(text, "glob"):
            line = lm.line_of(st)
            args = _split_args(text[op + 1:cp])
            pats = _quoted_tokens(args[0]) if args else []
            excludes = []
            for a in args[1:]:
                if re.match(r"exclude\s*=", a):
                    excludes += _quoted_tokens(a.split("=", 1)[1])
            excluded = set()
            for pat in excludes:
                excluded.update(_bazel_glob(root, bdir, pat, files_index, package_dirs))
            for pat in pats:
                for rel in _bazel_glob(root, bdir, pat, files_index, package_dirs):
                    if rel not in excluded:
                        add(rel, rel_bf, line, mechanism_prefix + "glob", detail=pat)
        t2 = _blank_selects(text)
        for s_m in re.finditer(r"(?:srcs|hdrs)\s*=\s*\[(.*?)\]", t2, re.S):
            line = lm.line_of(s_m.start())
            for tok in re.findall(r"['\"]([^'\"]+)['\"]", s_m.group(1)):
                rel, exact = resolve(tok, bdir)
                add(rel, rel_bf, line, mechanism_prefix + "list", exact=exact)
        if not is_blade:
            for e_m in re.finditer(r"excludes\s*=\s*\[(.*?)\]", text, re.S):
                line = lm.line_of(e_m.start())
                for pat in re.findall(r"['\"]([^'\"]+)['\"]", e_m.group(1)):
                    for rel in files_index:
                        if (fnmatch.fnmatch(rel, pat) or fnmatch.fnmatch(Path(rel).name, pat)
                                or rel.startswith(pat.rstrip("/") + "/")):
                            add(rel, rel_bf, line, "bazel:excludes", included=False, detail=pat)
        else:
            for st, op, cp in _iter_calls(text, "if_else"):
                line = lm.line_of(st)
                args = _split_args(text[op + 1:cp])
                if len(args) < 3:
                    continue
                cond = args[0]
                for idx in (1, 2):
                    if _arch_hint(cond) == "arm":
                        hint = "arm" if idx == 1 else "x86"
                    elif _arch_hint(cond) == "x86":
                        hint = "x86" if idx == 1 else "arm"
                    else:
                        hint = None
                    for tok in _quoted_tokens(args[idx]):
                        rel, exact = resolve(tok, bdir)
                        add(rel, rel_bf, line, "blade:if_else", cond=cond,
                            arch_hint=hint, arg_index=idx, exact=exact)

    # ---- CMake（含 *.cmake 模块）----
    for cf in sorted(_iter_build_files(root, {"CMakeLists.txt"}, {".cmake"})):
        _parse_cmake(cf, root, files_index, base_map, add, resolve)

    # ---- Make / Autotools ----
    for mf in sorted(_iter_build_files(
            root, {"Makefile", "makefile", "GNUmakefile", "Makefile.am"})):
        _parse_make(mf, root, base_map, add, resolve)

    # ---- 排除规则文件 ----
    for name in (".bazelignore", ".gitignore"):
        f = root / name
        if not f.is_file():
            continue
        for ln, line in enumerate(f.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
            pat = line.strip()
            if not pat or pat.startswith("#"):
                continue
            prefix = pat.rstrip("/")
            for rel in files_index:
                if rel == pat or rel.startswith(prefix + "/") or fnmatch.fnmatch(rel, pat):
                    add(rel, name, ln, "ignore:" + name, included=False, detail=pat)

    return {"build_files": [bf.relative_to(root).as_posix() for bf in build_files
                            + sorted(_iter_build_files(root, {"CMakeLists.txt"}, {".cmake"}))
                            + sorted(_iter_build_files(
                                root, {"Makefile", "makefile", "GNUmakefile", "Makefile.am"}))],
            "refs": {rel: refs[rel] for rel in sorted(refs)},
            "unreferenced": [rel for rel in files_index if rel not in refs]}


def _parse_cmake(cf, root, files_index, base_map, add, resolve):
    text = common.read_text(cf)
    rel_cf = cf.relative_to(root).as_posix()
    lines = text.splitlines()
    lm = common.LineMap(text)

    def resolve_cmake(token):
        token = token.replace("\\", "/").strip()
        if not token or token.startswith("/") or "$" in token or ".." in token.split("/"):
            return None, True
        if Path(token).suffix not in BUILD_SOURCE_EXTS:
            return None, True
        cand = root / token
        if cand.is_file():
            return token, True
        cand = cf.parent / token
        if cand.is_file():
            try:
                return cand.resolve().relative_to(root.resolve()).as_posix(), True
            except ValueError:
                return None, True
        same = base_map.get(Path(token).name, [])
        if len(same) == 1:
            return same[0], False
        return None, True

    def emit(tok, line, mechanism, guard, var=None):
        rel, exact = resolve_cmake(tok)
        extra = {}
        if var is not None:
            extra["var_arch"] = _infer_name_arch(var)
        extra["path_arch"] = _arch_from_path(tok)
        add(rel, rel_cf, line, mechanism, cond=guard[1], arch_hint=guard[0], exact=exact, **extra)

    calls_by_line, covered = {}, set()
    for name in ("set", "list", "file"):
        for start, op, cp in _iter_calls(text, name):
            sl, el = lm.line_of(start), lm.line_of(cp)
            calls_by_line.setdefault(sl, []).append((name, _split_cmake_args(text[op + 1:cp])))
            for ln in range(sl, el + 1):
                covered.add(ln)

    def handle_call(name, args, line, guard):
        if name == "list":
            if len(args) < 2 or args[0].lower() not in ("append", "prepend"):
                return
            var, toks = args[1], args[2:]
            for tok in toks:
                for t in _quoted_tokens(tok) or SRC_TOKEN_RE.findall(tok):
                    emit(t, line, "cmake:list:%s" % var, guard, var)
            return
        if name == "file":
            if not args or args[0].upper() not in ("GLOB", "GLOB_RECURSE"):
                return
            recurse = args[0].upper() == "GLOB_RECURSE"
            var = args[1] if len(args) > 1 else ""
            pats = [t for a in args[2:] if a.upper() != "CONFIGURE_DEPENDS"
                    for t in _quoted_tokens(a)]
            for pat in pats:
                for rel in _expand_glob(root, cf.parent, pat, files_index, recurse):
                    add(rel, rel_cf, line, "cmake:glob:%s" % var, cond=guard[1],
                        arch_hint=guard[0], var_arch=_infer_name_arch(var),
                        path_arch=_arch_from_path(pat), detail=pat)
            return
        if not args:
            return
        var, toks = args[0], args[1:]
        raw = [t for a in toks for t in (_quoted_tokens(a) or [a])]
        for t in raw:
            for tok in SRC_TOKEN_RE.findall(t):
                emit(tok, line, "cmake:set:%s" % var, guard, var)

    guard = []  # 每项 (arch_hint, 条件原文)

    def invert(kind):
        anc = next((g[0] for g in reversed(guard[:-1]) if g[0] in ("arm", "x86")), None)
        if kind == "x86":
            return "x86" if anc == "x86" else "arm"
        if kind == "arm":
            return "arm" if anc == "arm" else "x86"
        return "other"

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
            g = (_arch_hint(cond) or "other", re.sub(r"\s+", " ", cond).strip())
            if m_if:
                guard.append(g)
            elif guard:
                guard[-1] = g
            i = lm.line_of(cp) if cp > 0 else i + 1
            continue
        if re.match(r"\s*else\s*\(", line):
            if guard:
                guard[-1] = (invert(guard[-1][0]), "else of (%s)" % guard[-1][1])
            i += 1
            continue
        if re.match(r"\s*endif\s*\(", line):
            if guard:
                guard.pop()
            i += 1
            continue
        if ln in covered:
            for name, args in calls_by_line.get(ln, []):
                handle_call(name, args, ln, guard[-1] if guard else (None, None))
            i += 1
            continue
        for tok in SRC_TOKEN_RE.findall(line):
            emit(tok, ln, "cmake:text", guard[-1] if guard else (None, None))
        i += 1


def _parse_make(mf, root, base_map, add, resolve_outer):
    text = common.read_text(mf)
    rel_mf = mf.relative_to(root).as_posix()
    lm = common.LineMap(text)

    def resolve(token):
        token = token.replace("\\", "/").strip()
        if not token or token.startswith("/") or "$" in token or ".." in token.split("/"):
            return None, True
        if Path(token).suffix not in BUILD_SOURCE_EXTS:
            return None, True
        cand = root / token
        if cand.is_file():
            return token, True
        cand = mf.parent / token
        if cand.is_file():
            try:
                return cand.resolve().relative_to(root.resolve()).as_posix(), True
            except ValueError:
                return None, True
        same = base_map.get(Path(token).name, [])
        if len(same) == 1:
            return same[0], False
        return None, True

    def emit(tok, line, mechanism, guard=None):
        rel, exact = resolve(tok)
        add(rel, rel_mf, line, mechanism, cond=guard[1] if guard else None,
            arch_hint=guard[0] if guard else None, path_arch=_arch_from_path(tok),
            exact=exact)

    guard, in_assign = None, False
    for ln, line in enumerate(text.splitlines(), 1):
        if in_assign:
            in_assign = line.rstrip().endswith("\\")
            continue
        m_assign = re.match(r"^\s*([A-Za-z0-9_]+)\s*[:+]?=", line)
        if m_assign and (_infer_name_arch(m_assign.group(1))
                         or m_assign.group(1).upper().endswith("_SOURCES")):
            in_assign = line.rstrip().endswith("\\")
            continue
        m_if = re.match(r"\s*if(?:eq|neq)\b(.*)", line)
        if m_if:
            guard = (_arch_hint(m_if.group(1)) or "other", line.strip())
            continue
        if re.match(r"\s*else\b", line):
            if guard:
                flip = {"arm": "x86", "x86": "arm"}.get(guard[0], "other")
                guard = (flip, "else of (%s)" % guard[1])
            continue
        if re.match(r"\s*endif\b", line):
            guard = None
            continue
        for tok in SRC_TOKEN_RE.findall(line):
            emit(tok, ln, "make:text", guard)

    # Automake：*_SOURCES 与架构命名的变量
    logical = text.replace("\\\n", " ")
    for m in re.finditer(r"^\s*([A-Za-z0-9_]+)\s*[:+]?=\s*(.*)$", logical, re.M):
        var, body = m.group(1), m.group(2)
        varch = _infer_name_arch(var)
        if not varch and not var.upper().endswith("_SOURCES"):
            continue
        for tok in SRC_TOKEN_RE.findall(body):
            rel, exact = resolve(tok)
            add(rel, rel_mf, lm.line_of(m.start()), "make:var:%s" % var,
                arch_hint=varch, path_arch=_arch_from_path(tok), exact=exact)


def main():
    ap = argparse.ArgumentParser(description="构建引用解析（结构事实）")
    ap.add_argument("--project-root", required=True)
    ap.add_argument("--out", help="默认输出到 stdout")
    args = ap.parse_args()
    root = Path(args.project_root).resolve()
    if not root.is_dir():
        print(json.dumps({"execution_status": "failed", "error": "project-root 不存在"}))
        return 1
    files_index = [rel for _, rel in common.iter_source_files(root)]
    result = collect_build_refs(root, files_index)
    result["source_root"] = str(root)
    result["generated_by"] = "build_refs.py"
    result["files_indexed"] = len(files_index)
    out = json.dumps(result, ensure_ascii=False, indent=2) + "\n"
    if args.out:
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(out, encoding="utf-8")
        print(json.dumps({"execution_status": "ok", "out": args.out,
                          "build_files": len(result["build_files"]),
                          "referenced_files": len(result["refs"]),
                          "unreferenced_files": len(result["unreferenced"])},
                         ensure_ascii=False))
    else:
        sys.stdout.write(out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
