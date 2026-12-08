#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""errno/返回值单一假设检测（PORT-ERRNO-008）：剥离注释后在函数体内识别
E1/E2/E3 候选点，结合等价组给出修复模板 → errno-workset.json。
规则与 schema 见 ../SKILL.md §5.4/§6.3/§7；AI 只回写 decision / identified_issues。
用法：python3 scan_errno.py --project-root <DIR> --work-dir <DIR> [--out <FILE>]
"""

import argparse
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common  # noqa: E402

# 等价 errno 组表（与 ../SKILL.md §5.4 保持一致）
ERRNO_EQUIV_GROUPS = {
    "perm": ("EACCES", "EPERM"),
    "again": ("EAGAIN", "EWOULDBLOCK"),
    "path": ("ENOENT", "ENOTDIR"),
    "space": ("ENOSPC", "EDQUOT"),
}

IF_RE = re.compile(r"\bif\s*\(([^()]*)\)")
ERRNO_CMP_RE = re.compile(r"\berrno\s*==\s*([A-Z][A-Z0-9_]*)")
RC_CMP_RE = re.compile(r"\b\w+\s*==\s*-?\d+")
SWITCH_ERRNO_RE = re.compile(r"\bswitch\s*\(\s*errno\s*\)\s*\{")
CASE_RE = re.compile(r"\bcase\s+([A-Z][A-Z0-9_]*)\s*:")
DEFAULT_RE = re.compile(r"\bdefault\s*:")


def group_of(errno_name):
    for g, members in ERRNO_EQUIV_GROUPS.items():
        if errno_name in members:
            return g
    return None


def partners_of(errno_name):
    g = group_of(errno_name)
    if not g:
        return []
    return [m for m in ERRNO_EQUIV_GROUPS[g] if m != errno_name]


def make_item(rel, original, lm, line_no, kind, errno_name, func_errnos,
              context, extra_site=None, has_default=None):
    """构造一个候选点 item（每个候选点独立一个 item，便于 AI 逐点回写 decision）。"""
    lines = original.splitlines()
    frag = lines[line_no - 1].strip() if 0 < line_no <= len(lines) else ""
    before = [lines[i].strip() for i in range(max(0, line_no - 3), line_no - 1)]
    after = [lines[i].strip() for i in range(line_no, min(len(lines), line_no + 2))]

    site = {
        "line": line_no,
        "kind": kind,
        "errno": errno_name,
        "func_errnos": sorted(func_errnos),
        "context": context,
        "group": group_of(errno_name),
        "has_default": has_default,
    }
    if extra_site:
        site.update(extra_site)

    g = group_of(errno_name)
    notes = []
    if kind == "E2":
        if g and not has_default:
            suggested, severity = "auto-fix", "medium"
            tpl = "case %s: %s; default: log + OTHER_ERROR" % (
                errno_name, " ".join("case %s:" % p for p in partners_of(errno_name)))
        else:
            suggested, severity = "confirm", "high"
            tpl = None
            notes.append("switch 单 case %s：风险高（无分组/无 default），需扩充分组与兜底" % errno_name)
    elif g is None:
        suggested, severity = "confirm", "high"
        tpl = None
        notes.append("errno=%s 不在等价组内，语义不明确，交用户确认" % errno_name)
    else:
        tpl = "%s||%s" % (errno_name, "|".join(partners_of(errno_name)))
        if kind == "E3":
            tpl = ("if (rc<0) { if (%s) ...; if (其他等价组) ...; log(errno); return OTHER; }"
                   % tpl)
        if context == "single-errno":
            suggested, severity = "auto-fix", "medium"
        else:
            suggested, severity = "auto-fix", "medium"
            notes.append("multi-errno: 函数内已存在多分支，建议人工复核是否仍有遗漏")

    return {
        "origin": "scanner",
        "path": rel,
        "source_fragment": frag,
        "context_before": "\n".join(before),
        "context_after": "\n".join(after),
        "candidate_sites": [site],
        "suggested_decision": suggested,
        "decision": None,
        "patch_tpl": tpl,
        "severity": severity,
        "notes": notes,
    }


def scan_file(abs_path, rel):
    original = common.read_text(abs_path)
    stripped = common.strip_comments_and_strings(original)
    lm = common.LineMap(original)
    items = []

    for fb in common.find_function_bodies(stripped):
        body = fb["body"]

        # 函数内 errno 集合：errno == X 判定 + switch(errno) 的 case 标签
        func_errnos = set(ERRNO_CMP_RE.findall(body))
        for sw in SWITCH_ERRNO_RE.finditer(body):
            close = common.match_brace(body, sw.end() - 1)
            block = body[sw.end(): close if close > 0 else len(body)]
            func_errnos.update(CASE_RE.findall(block))
        if not func_errnos:
            continue
        context = "single-errno" if len(func_errnos) == 1 else "multi-errno"

        # E1 / E3：if 条件分析（条件内不含嵌套括号）
        for m in IF_RE.finditer(body):
            cond = m.group(1)
            cmps = ERRNO_CMP_RE.findall(cond)
            if not cmps:
                continue
            if "||" in cond:
                continue  # 已合并多 errno，非单一假设
            line_no = lm.line_of(fb["open_off"] + m.start())
            for errno_name in cmps:
                if "&&" in cond and RC_CMP_RE.search(cond):
                    items.append(make_item(rel, original, lm, line_no, "E3",
                                           errno_name, func_errnos, context))
                elif "&&" not in cond:
                    items.append(make_item(rel, original, lm, line_no, "E1",
                                           errno_name, func_errnos, context))

        # E2：switch(errno) 单 case、无 default
        for sw in SWITCH_ERRNO_RE.finditer(body):
            close = common.match_brace(body, sw.end() - 1)
            if close < 0:
                continue
            block = body[sw.end():close]
            cases = CASE_RE.findall(block)
            has_default = bool(DEFAULT_RE.search(block))
            if len(cases) == 1:
                line_no = lm.line_of(fb["open_off"] + sw.start())
                items.append(make_item(rel, original, lm, line_no, "E2",
                                       cases[0], func_errnos, context,
                                       has_default=has_default))
    return items


def main():
    ap = argparse.ArgumentParser(description="errno/返回值候选点检测，产出 errno-workset.json")
    ap.add_argument("--project-root", required=True)
    ap.add_argument("--work-dir", required=True)
    ap.add_argument("--out", help="默认 $WORK_DIR/reports/errno-workset.json")
    args = ap.parse_args()

    root = Path(args.project_root).resolve()
    if not root.is_dir():
        print(json.dumps({"execution_status": "failed", "error": "project-root 不存在"}))
        return 1
    reports_dir = Path(args.work_dir) / "reports"
    reports_dir.mkdir(parents=True, exist_ok=True)
    out_path = Path(args.out) if args.out else reports_dir / "errno-workset.json"

    items = []
    n_auto = n_confirm = 0
    for abs_path, rel in common.iter_source_files(root):
        for item in scan_file(abs_path, rel):
            items.append(item)
            if item["suggested_decision"] == "auto-fix":
                n_auto += 1
            else:
                n_confirm += 1

    workset = {
        "workset": "errno",
        "rule_ids": ["PORT-ERRNO-008"],
        "source_root": str(root),
        "generated_by": "scan_errno.py",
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
        "items": len(items),
        "suggested": {"auto-fix": n_auto, "confirm": n_confirm},
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
