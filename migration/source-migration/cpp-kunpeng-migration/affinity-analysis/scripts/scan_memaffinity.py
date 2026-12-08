#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""并发与内存亲和性候选检测（PORT-MEMORDER-002 / SAFE-DOUBLEFREE-002 /
SAFE-UAF-003 / SAFE-DANGLING-001）→ memory-workset.json。

只做确定性证据收集：无锁队列 relaxed 索引位置、同函数多释放路径、释放后使用、
close/destroy 类函数释放成员未置空。AI 回写 decision 和可选的 review，
原始扫描 tier 保留，规则见 ../references/memory-affinity.md。
用法：python3 scan_memaffinity.py --project-root <DIR> --work-dir <DIR> [--out <FILE>]
"""

import argparse
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common  # noqa: E402

FREE_RE = re.compile(r"\bfree\s*\(\s*([A-Za-z_]\w*(?:\s*->\s*[A-Za-z_]\w*)?)\s*\)")
DELETE_ARRAY_RE = re.compile(r"\bdelete\s*\[\s*\]\s*([A-Za-z_]\w*(?:\s*->\s*[A-Za-z_]\w*)?)")
DELETE_RE = re.compile(r"\bdelete\s+(?!\[)([A-Za-z_]\w*(?:\s*->\s*[A-Za-z_]\w*)?)")
CUSTOM_FREE_RE = re.compile(
    r"\b([A-Za-z_]\w*(?:_drop|_free|_destroy|_release|_close))\s*"
    r"\(\s*([A-Za-z_]\w*(?:\s*->\s*[A-Za-z_]\w*)?)\s*\)")
DIRECT_RELEASES = {"free", "delete", "delete[]"}
_SCALAR_DECL = (r"(?:(?:const|volatile|static)\s+)*(?:(?:signed|unsigned)\s+)?"
                r"(?:int|short|long|long long|bool|size_t|ssize_t)\s+([A-Za-z_]\w*)\b")
SCALAR_PARAM_RE = re.compile(_SCALAR_DECL)
SCALAR_LOCAL_RE = re.compile(r"(?:^\{|;)\s*" + _SCALAR_DECL + r"\s*(?==|;)")
SCOPE_BOUNDARY_RE = re.compile(r"[{}#]|\b(?:if|for|while|switch|catch|do)\b")
GOTO_RE = re.compile(r"\bgoto\s+([A-Za-z_]\w*)\s*;")
IMMEDIATE_RETURN_RE = re.compile(r"\s*;\s*return\b\s*(?:[+-]?\d+|true|false|NULL|nullptr)?\s*;")
ALIAS_RE = re.compile(r"\b([A-Za-z_]\w*)\s*=\s*([A-Za-z_]\w*)\s*;")
CLOSE_FUNC_RE = re.compile(r"(?:close|destroy|drop|_free|release)$", re.I)

CPP_RELAXED_RE = re.compile(
    r"\b([A-Za-z_]\w*)\s*\.\s*(load|store|fetch_add|fetch_sub|exchange)\s*"
    r"\([^;{}]*?std::memory_order_relaxed")
C11_RELAXED_RE = re.compile(
    r"\batomic_(load|store|exchange)_explicit\s*\(\s*&?\s*"
    r"([A-Za-z_]\w*(?:\s*->\s*[A-Za-z_]\w*)?)\s*,[^;{}]*?memory_order_relaxed")
CPP_ATOMIC_MEMBER_RE = re.compile(r"\b(?:std::)?atomic\s*<[^>;{}]+>\s*([A-Za-z_]\w*)")
C11_ATOMIC_DECL_RE = re.compile(r"_Atomic\s+[\w\s]+?\s+([A-Za-z_]\w*(?:\s*,\s*[A-Za-z_]\w*)*)\s*;")
SLOT_RE = re.compile(
    r"std::array\s*<|\b[A-Za-z_]\w*\s+[A-Za-z_]\w*\s*\[\s*(?:\d+|[A-Za-z_]\w*)\s*\]")
VOLATILE_DECL_RE = re.compile(r"\bvolatile\b[^;{}]*;")
QUEUE_INDEX_RE = re.compile(r"(?P<prefix>\w+_)?(?P<role>head|tail)(?P<suffix>_\w*)?")
SYNC_CAS_RE = re.compile(
    r"\b(?:__sync_\w+|__atomic_\w+|compare_exchange_(?:weak|strong))\s*\(")
_TYPE_WORDS = {"unsigned", "signed", "int", "long", "short", "char", "bool",
               "float", "double", "size_t", "ssize_t", "uint8_t", "uint16_t",
               "uint32_t", "uint64_t", "int8_t", "int16_t", "int32_t", "int64_t",
               "const", "volatile", "struct", "class"}


def norm(var):
    return re.sub(r"\s+", "", var)


def release_sites(body, params=""):
    """返回 [(var, start, end, kind)]，kind ∈ free/delete/delete[]/wrapper。"""
    sites = []
    for regex, kind in ((FREE_RE, "free"), (DELETE_ARRAY_RE, "delete[]"),
                        (DELETE_RE, "delete")):
        for m in regex.finditer(body):
            sites.append((norm(m.group(1)), m.start(), m.end(), kind))
    wrappers = list(CUSTOM_FREE_RE.finditer(body))
    if wrappers:
        # 只用参数和直线代码中的明确标量声明排除封装，避开同名遮蔽及条件编译。
        boundary = SCOPE_BOUNDARY_RE.search(body, 1)
        scope_end = boundary.start() if boundary else len(body)
        scalar_bindings = {}
        for param in params.split(","):
            decl = SCALAR_PARAM_RE.fullmatch(param.strip())
            if decl:
                scalar_bindings[decl.group(1)] = 0
        for decl in SCALAR_LOCAL_RE.finditer(body[:scope_end]):
            scalar_bindings[decl.group(1)] = decl.end()
        for m in wrappers:
            var = norm(m.group(2))
            decl_end = scalar_bindings.get(var)
            if decl_end is not None and decl_end <= m.start() < scope_end:
                continue
            sites.append((var, m.start(), m.end(), m.group(1)))
    return sorted(sites, key=lambda s: s[1])


def alias_of(body, var):
    return [norm(m.group(1)) for m in ALIAS_RE.finditer(body)
            if norm(m.group(2)) == var and norm(m.group(1)) != var]


def used_after(remainder, names):
    """释放后是否仍有使用（排除重新赋值与释放调用本身）。"""
    for name in names:
        pat = re.compile(r"\b" + re.escape(name) + r"\b")
        for m in pat.finditer(remainder):
            line_start = remainder.rfind("\n", 0, m.start()) + 1
            line_end = remainder.find("\n", m.end())
            line = remainder[line_start:line_end if line_end > 0 else len(remainder)]
            if re.search(r"\b(?:free|delete)\b", line):
                continue
            if re.search(re.escape(name) + r"\s*=(?!=)", line):
                continue
            return True
    return False


def immediately_reallocated(tail, var):
    """识别释放后紧接分配新对象的赋值；赋值右侧仍引用旧指针时不排除。"""
    target = r"\s*->\s*".join(map(re.escape, var.split("->")))
    assignment = re.match(
        r"\s*;\s*" + target + r"\s*=\s*((?:new\b(?!\s*\()|(?:std\s*::\s*)?"
        r"(?:malloc|calloc)\s*\()[^;{}]*);", tail)
    return bool(assignment and not re.search(r"\b" + target + r"\b", assignment.group(1)))


def scan_safety(body, lm, base_off, func, rel, params=""):
    items = []
    sites = release_sites(body, params)
    by_var = {}
    for var, s, e, kind in sites:
        by_var.setdefault(var, []).append((s, e, kind))

    for var, hits in by_var.items():
        first, last = hits[0], hits[-1]
        first_line = lm.line_of(base_off + first[0])
        aliases = alias_of(body, var)
        # 释放后立即 return 的路径不会到达后续清理；goto 仍需复核。
        unsafe_pairs = 0
        for (s1, e1, _), (s2, _, _) in zip(hits, hits[1:]):
            between = body[e1:s2]
            if IMMEDIATE_RETURN_RE.match(between):
                continue
            if not re.search(r"\belse\b", between) and \
                    not re.search(re.escape(var) + r"\s*=(?!=)", between):
                unsafe_pairs += 1
        # 1) 同一函数内多次释放（含 goto cleanup 形态）
        if unsafe_pairs:
            has_goto = bool(GOTO_RE.search(body))
            direct = all(hit[2] in DIRECT_RELEASES for hit in hits)
            items.append({
                "kind": "safety", "origin": "scanner", "rule": "SAFE-DOUBLEFREE-002",
                "file": rel, "line": first_line, "func": func, "var": var,
                "code": body[first[0]:first[1]].strip(),
                "release_paths": len(hits), "goto_cleanup": has_goto,
                "aliases": aliases, "tier": "A" if direct else "B",
                "suggested_decision": "auto-fix" if direct else "candidate", "decision": None,
                "severity": "high",
                "note": ("封装名称仅作线索，需确认封装释放的是同一所有者的内存"
                         if not direct else "释放后未置空，公共 cleanup 再次释放"
                         if has_goto else "同一指针存在多条可达释放路径"),
            })
            continue
        tail = body[last[1]:]
        # 2) 释放后使用（别名 UAF 按 B 档），从最后一次释放算起
        reallocated = immediately_reallocated(tail, var)
        direct_use = not reallocated and used_after(tail, [var])
        if reallocated:
            aliases = alias_of(body[:last[0]], var)
        if direct_use or used_after(tail, aliases):
            is_alias = not direct_use
            direct = last[2] in DIRECT_RELEASES
            auto_fix = direct and not is_alias
            items.append({
                "kind": "safety", "origin": "scanner", "rule": "SAFE-UAF-003",
                "file": rel, "line": lm.line_of(base_off + last[0]), "func": func, "var": var,
                "code": body[last[0]:last[1]].strip(),
                "aliases": aliases, "alias_only": is_alias, "tier": "A" if auto_fix else "B",
                "suggested_decision": "auto-fix" if auto_fix else "candidate",
                "decision": None, "severity": "high" if auto_fix else "medium",
                "note": ("别名指针在释放后仍被使用，候选应保持可观测结果"
                         if is_alias else "释放后仍被读取或传递"
                         if direct else "封装后仍被读取或传递，需确认参数类型与释放契约"),
            })
            continue
        # 3) close/destroy 类函数释放成员但未置空（持久句柄残留）
        if "->" in var and not reallocated and CLOSE_FUNC_RE.search(func):
            if not re.search(re.escape(var) + r"\s*=\s*(?:NULL|nullptr|0)\s*;", tail):
                items.append({
                    "kind": "safety", "origin": "scanner", "rule": "SAFE-DANGLING-001",
                    "file": rel, "line": lm.line_of(base_off + last[0]), "func": func, "var": var,
                    "code": body[last[0]:last[1]].strip(),
                    "aliases": aliases, "tier": "B",
                    "suggested_decision": "candidate", "decision": None,
                    "severity": "medium",
                    "note": "清理函数释放成员后未置空，调用方可能再次清理（需跨函数确认）",
                })
    return items


def scan_memorder(text, lm, rel, spsc_shaped, func_names):
    items = []
    # 文件内已存在 release/acquire：relaxed 很可能只用于本线程自身索引，
    # 只出候选交由 AI 确认，避免把正确实现误判为可自动修改。
    has_sync = bool(re.search(r"memory_order_(?:release|acquire)", text))
    for regex, kind in ((CPP_RELAXED_RE, "cpp"), (C11_RELAXED_RE, "c11")):
        for m in regex.finditer(text):
            if kind == "cpp":
                symbol, op = m.group(1), m.group(2)
            else:
                op, symbol = m.group(1), m.group(2)
            line = lm.line_of(m.start())
            func = _enclosing(text, m.start(), func_names)
            if spsc_shaped and not has_sync and op in ("load", "store", "exchange"):
                tier = "A"
            elif spsc_shaped:
                tier = "B"
            else:
                tier = "C"
            items.append({
                "kind": "memorder", "origin": "scanner", "rule": "PORT-MEMORDER-002",
                "file": rel, "line": line, "func": func,
                "symbol": norm(symbol), "op": op, "lang": kind,
                "spsc_shaped": spsc_shaped, "file_has_release_acquire": has_sync,
                "tier": tier,
                "suggested_decision": {"A": "auto-fix", "B": "candidate",
                                       "C": "needs-context"}[tier],
                "decision": None,
                "severity": "high" if tier == "A" else "medium",
                "note": ("队列索引均为 relaxed 且无 release/acquire：确认发布/观察关系后改序"
                         if tier == "A" else
                         "文件已有 release/acquire，relaxed 可能为本线程索引，须确认后再定"
                         if spsc_shaped else
                         "非队列形状或线程角色未知：不得按关键字改序，需补充契约"),
            })
    return items


def scan_volatile_queue(text, lm, rel, func_names):
    """非原子队列：volatile 索引 + 槽位数组 + CAS/同步内建 → 只能标 C 档候选。"""
    if not (SLOT_RE.search(text) and SYNC_CAS_RE.search(text)):
        return []
    items, seen = [], set()
    previous = None
    for m in VOLATILE_DECL_RE.finditer(text):
        body = re.sub(r"\bvolatile\b", "", m.group(0)).rstrip(";")
        names = []
        for part in body.split(","):
            nm = re.search(r"([A-Za-z_]\w*)\s*(?:=[^,]*)?$", part.strip())
            if nm and nm.group(1) not in _TYPE_WORDS:
                names.append(nm.group(1))
        names = list(dict.fromkeys(names))
        start = m.start()
        if len(names) == 1:
            index = QUEUE_INDEX_RE.fullmatch(names[0].lower())
            if not index or not previous:
                previous = (m, names[0], index) if index else None
                continue
            prior_decl, prior_name, prior_index = previous
            if (text[prior_decl.end():start].strip()
                    or any(index[part] != prior_index[part] for part in ("prefix", "suffix"))
                    or index["role"] == prior_index["role"]):
                previous = (m, names[0], index)
                continue
            start = prior_decl.start()
            names.insert(0, prior_name)
        previous = None
        if not names:
            continue
        line = lm.line_of(start)
        key = (line, tuple(names))
        if key in seen:
            continue
        seen.add(key)
        items.append({
            "kind": "memorder", "origin": "scanner", "rule": "PORT-MEMORDER-002",
            "file": rel, "line": line,
            "func": _enclosing(text, start, func_names),
            "symbol": ",".join(names), "op": "volatile-index", "lang": "non-atomic",
            "atomic": False, "spsc_shaped": True, "file_has_release_acquire": False,
            "tier": "C", "suggested_decision": "needs-context", "decision": None,
            "severity": "medium",
            "note": "volatile 索引不提供发布/观察同步；线程角色与所有权未知，不得按关键字改序",
        })
    return items


def _enclosing(text, off, funcs):
    best = ""
    for name, start, end in funcs:
        if start <= off <= end:
            best = name
    return best


def file_shape(stripped):
    counters = set(CPP_ATOMIC_MEMBER_RE.findall(stripped))
    for m in C11_ATOMIC_DECL_RE.finditer(stripped):
        counters.update(x.strip() for x in m.group(1).split(","))
    has_slots = bool(SLOT_RE.search(stripped))
    return len(counters) >= 2 and has_slots


def main():
    ap = argparse.ArgumentParser(description="并发与内存亲和性候选检测，产出 memory-workset.json")
    ap.add_argument("--project-root", required=True)
    ap.add_argument("--work-dir", required=True)
    ap.add_argument("--out", help="默认 $WORK_DIR/reports/memory-workset.json")
    args = ap.parse_args()

    root = Path(args.project_root).resolve()
    if not root.is_dir():
        print(json.dumps({"execution_status": "failed", "error": "project-root 不存在"}))
        return 1
    reports_dir = Path(args.work_dir) / "reports"
    reports_dir.mkdir(parents=True, exist_ok=True)
    out_path = Path(args.out) if args.out else reports_dir / "memory-workset.json"

    items = []
    for abs_path, rel in common.iter_source_files(root):
        original = common.read_text(abs_path)
        stripped = common.strip_comments_and_strings(original)
        lm = common.LineMap(original)
        spsc_shaped = file_shape(stripped)
        bodies = common.find_function_bodies(stripped)
        func_names = [(b["name"], b["open_off"], b["close_off"]) for b in bodies]

        for fb in bodies:
            items.extend(scan_safety(fb["body"], lm, fb["open_off"], fb["name"], rel, fb["params"]))
        if "atomic" in stripped or "memory_order" in stripped:
            items.extend(scan_memorder(stripped, lm, rel, spsc_shaped, func_names))
        items.extend(scan_volatile_queue(stripped, lm, rel, func_names))

    # 去重（同一规则/位置/变量）
    seen, unique = set(), []
    for it in items:
        key = (it["rule"], it["file"], it["line"], it.get("var") or it.get("symbol"))
        if key not in seen:
            seen.add(key)
            unique.append(it)

    workset = {
        "workset": "memory",
        "rule_ids": ["PORT-MEMORDER-002", "SAFE-DOUBLEFREE-002",
                     "SAFE-UAF-003", "SAFE-DANGLING-001"],
        "source_root": str(root),
        "generated_by": "scan_memaffinity.py",
        "items": unique,
        "identified_issues": [],
        "status": "pending-ai" if unique else "ai-done",
    }
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(workset, ensure_ascii=False, indent=2) + "\n",
                        encoding="utf-8")
    by_rule = {}
    for it in unique:
        by_rule[it["rule"]] = by_rule.get(it["rule"], 0) + 1
    print(json.dumps({"execution_status": "ok", "workset": str(out_path),
                      "items": len(unique), "by_rule": by_rule}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
