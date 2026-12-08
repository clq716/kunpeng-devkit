#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""共享工具：注释/字符串剥离（逐字符状态机，与原文等长，偏移行号对齐，避免
注释中的 errno / '#if' 干扰统计）、源文件遍历、行号映射、括号深度计数函数体捕获
（跳过 '#' 指令行，不用嵌套正则，规避 ReDOS 与函数体截断）。规则见 ../SKILL.md。"""

import bisect
import re
from pathlib import Path

SOURCE_EXTS = {".c", ".cc", ".cpp", ".cxx", ".h", ".hpp", ".hh", ".S"}
SKIP_DIRS = {".git", ".svn", ".hg", "build", "output", "reports", "downloads",
             "node_modules", "__pycache__"}


def iter_source_files(project_root):
    """遍历源码文件，返回 [(abs_path, rel_posix)]，按相对路径排序。"""
    root = Path(project_root)
    out = []
    for p in root.rglob("*"):
        if not p.is_file():
            continue
        rel_parts = p.relative_to(root).parts
        if any(part in SKIP_DIRS for part in rel_parts):
            continue
        if p.suffix in SOURCE_EXTS:
            out.append((p, p.relative_to(root).as_posix()))
    return sorted(out, key=lambda x: x[1])


def strip_comments_and_strings(text):
    """剥离注释与字符串/字符字面量，输出与原文等长（换行保留、其余以空格占位）。

    状态机：0 普通 / 1 行注释 / 2 块注释 / 3 字符串 / 4 字符字面量。
    每个分支保证"消费 N 字符 → 输出 N 字符"，偏移与行号完全对齐。
    """
    out = []
    i, n = 0, len(text)
    state = 0
    while i < n:
        c = text[i]
        nxt = text[i + 1] if i + 1 < n else ""
        if state == 0:
            if c == "/" and nxt == "/":
                out.append("  ")
                state = 1
                i += 2
            elif c == "/" and nxt == "*":
                out.append("  ")
                state = 2
                i += 2
            elif c == '"':
                out.append(c)
                state = 3
                i += 1
            elif c == "'":
                out.append(c)
                state = 4
                i += 1
            else:
                out.append(c)
                i += 1
        elif state == 1:  # 行注释
            if c == "\n":
                out.append("\n")
                state = 0
            else:
                out.append(" ")
            i += 1
        elif state == 2:  # 块注释
            if c == "*" and nxt == "/":
                out.append("  ")
                state = 0
                i += 2
            else:
                out.append("\n" if c == "\n" else " ")
                i += 1
        elif state == 3:  # 字符串
            if c == "\\" and nxt:
                out.append("  ")
                i += 2
            elif c == '"':
                out.append('"')
                state = 0
                i += 1
            else:
                out.append("\n" if c == "\n" else " ")
                i += 1
        else:  # 字符字面量
            if c == "\\" and nxt:
                out.append("  ")
                i += 2
            elif c == "'":
                out.append("'")
                state = 0
                i += 1
            else:
                out.append(" ")
                i += 1
    return "".join(out)


class LineMap:
    """偏移 → 1 起始行号。需在等长文本（原文或剥离文本）上使用。"""

    def __init__(self, text):
        self.starts = [0]
        for m in re.finditer(r"\n", text):
            self.starts.append(m.end())

    def line_of(self, offset):
        return bisect.bisect_right(self.starts, offset)


def match_brace(text, open_pos):
    """从 open_pos（'{'）做括号深度计数定位配对 '}'；跳过 '#' 预处理指令行。

    未找到配对返回 -1。指令行（列首 '#'）中的大括号不参与计数，
    支持 #if/#endif 分支内定义的函数体。
    """
    n = len(text)
    depth = 1
    i = open_pos + 1
    while i < n:
        c = text[i]
        if c == "\n":
            j = i + 1
            while j < n and text[j] in " \t":
                j += 1
            if j < n and text[j] == "#":
                nl = text.find("\n", j)
                if nl == -1:
                    return -1
                i = nl  # 停在指令行行尾换行符，下一轮跳过该行
            else:
                i += 1
            continue
        if c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return -1


_FUNC_SIG_RE = re.compile(r"\b([A-Za-z_]\w*)\s*\(([^;{}()]*)\)\s*(?:const\s*)?\{")
_CONTROL_KEYWORDS = {"if", "for", "while", "switch", "catch", "return", "do",
                     "else", "sizeof", "defined", "case", "new", "delete",
                     "throw", "elif"}


def find_function_bodies(stripped, original=None):
    """在剥离注释/字符串后的文本中捕获函数体。

    签名定位："返回类型 + 函数名 + 参数表 + {"（控制关键字过滤）；
    函数体用 match_brace 深度计数配对 '}'。

    返回 dict 列表：name / params / sig_off / open_off / close_off /
    open_line / close_line / body（剥离切片）/ body_orig（原文切片，可 None）。
    """
    lm = LineMap(stripped)
    bodies = []
    for m in _FUNC_SIG_RE.finditer(stripped):
        name = m.group(1)
        if name in _CONTROL_KEYWORDS:
            continue
        open_pos = m.end() - 1
        close = match_brace(stripped, open_pos)
        if close < 0:
            continue
        body_orig = None
        if original is not None:
            body_orig = original[open_pos:close + 1]
        bodies.append({
            "name": name,
            "params": m.group(2),
            "sig_off": m.start(),
            "open_off": open_pos,
            "close_off": close,
            "open_line": lm.line_of(open_pos),
            "close_line": lm.line_of(close),
            "body": stripped[open_pos:close + 1],
            "body_orig": body_orig,
        })
    return bodies


def read_text(path):
    return Path(path).read_text(encoding="utf-8", errors="replace")
