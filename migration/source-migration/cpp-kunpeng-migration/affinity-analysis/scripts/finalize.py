#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""finalize 收敛校验：status=ai-done 且无未判定项；errno 等价组覆盖完整、
主 errno 行为保留；内存序/生命周期的 auto-fix 仅限 A 档；identified_issues 与源码
一致。产出 errno_fix_list.txt / dualarch_fix_list.txt / memory_fix_list.txt，
回写 devkit_summary.json，工作集 status → finalized。
用法：python3 finalize.py --work-dir <DIR>
"""

import argparse
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common  # noqa: E402

_DATA_DIR = Path(__file__).resolve().parent.parent / "assets"
# 等价组与 check_done.py 共用同一份数据文件（scan_errno.py 已由 collect_errno.py + AI 判定取代）
ERRNO_EQUIV_GROUPS = {
    k: tuple(v) for k, v in json.loads(
        (_DATA_DIR / "errno_groups.json").read_text(encoding="utf-8"))["groups"].items()}


CHECK_WINDOW = 5  # 候选行 ±5 行内校验修复结果

MEMORY_RULES = {"PORT-MEMORDER-002", "SAFE-DOUBLEFREE-002", "SAFE-UAF-003",
                "SAFE-DANGLING-001"}
MEMORY_DECISIONS = {"auto-fix", "candidate", "needs-context", "no-change"}
DUALARCH_DECISIONS = {"drop", "misreport", "rewrite", "confirm", "skip"}
ERRNO_DECISIONS = {"auto-fix", "confirm", "skip"}


def _has_symbol(text, name):
    return re.search(r"\b" + re.escape(name) + r"\b", text) is not None


def item_key(ws_name, item):
    if ws_name == "errno":
        sites = item.get("candidate_sites") or []
        line = sites[0].get("line") if sites else item.get("line")
        kind = sites[0].get("kind") if sites else None
        return (item.get("path") or item.get("file"), line, kind)
    return (item.get("file"), item.get("line"),
            item.get("rule") or item.get("kind"))


def ai_item_problem(ws_name, item):
    if not item.get("note"):
        return "缺少 note"
    if ws_name == "memory":
        if item.get("rule") not in MEMORY_RULES:
            return "rule 非法"
        if not item.get("file") or not isinstance(item.get("line"), int):
            return "缺少 file/line"
        if item.get("tier") not in ("A", "B", "C"):
            return "tier 非法"
        if item.get("decision") not in MEMORY_DECISIONS:
            return "decision 非法"
    elif ws_name == "dualarch":
        if item.get("kind") not in ("dualarch", "stub"):
            return "kind 非法"
        if not item.get("file"):
            return "缺少 file"
        if item.get("decision") not in DUALARCH_DECISIONS:
            return "decision 非法"
    elif ws_name == "errno":
        if item.get("decision") not in ERRNO_DECISIONS:
            return "decision 非法"
        sites = item.get("candidate_sites") or []
        if not sites:
            return "缺少 candidate_sites"
        site = sites[0]
        if (not isinstance(site.get("line"), int) or not site.get("kind")
                or not site.get("errno")):
            return "candidate_sites[0] 缺少 line/kind/errno"
        if not (item.get("path") or item.get("file")):
            return "缺少 path"
    return None


def validate_origins(ws, failures, name):
    """scanner 项不可改；ai-semantic 可追加但须字段完整且不得与 scanner 重复。"""
    seen = {}
    n_ai = 0
    for item in ws.get("items", []):
        origin = item.get("origin", "scanner")
        key = item_key(name, item)
        if origin not in ("scanner", "ai-semantic"):
            failures.append("%s: %s 未知 origin=%s" % (name, key, origin))
            continue
        if origin == "ai-semantic":
            n_ai += 1
            problem = ai_item_problem(name, item)
            if problem:
                failures.append("%s: ai-semantic %s %s" % (name, key, problem))
        if key in seen:
            failures.append("%s: 重复项 %s（%s 与 %s）"
                            % (name, key, seen[key], origin))
        else:
            seen[key] = origin
    return n_ai


def load_workset(path):
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def check_pending(ws, failures, name):
    """status 与未判定项检查，返回是否可继续校验。"""
    if not ws.get("items"):
        # 零命中工作集无需 AI 判定；允许 pending-ai 直接收敛
        return ws.get("status") in ("pending-ai", "ai-done", "finalized")
    if ws["status"] != "ai-done":
        failures.append("%s: status=%s（应为 ai-done）" % (name, ws["status"]))
        return False
    undecided = [i for i in ws["items"] if i.get("decision") is None]
    if undecided:
        for i in undecided:
            key = i.get("file") or i.get("path")
            failures.append("%s: %s 存在未判定项（decision 为 null）" % (name, key))
        return False
    return True


def check_identified_issues(ws, failures, name):
    decided = sum(1 for i in ws["items"] if i.get("decision") not in (None, "skip"))
    logged = len(ws.get("identified_issues", []))
    if decided > logged:
        failures.append("%s: identified_issues 条目 %d 少于已判定项 %d，留痕不完整"
                        % (name, logged, decided))


def region_of(path, line_no, source_root):
    """定位候选行所在函数体（结构化，含 #if/#endif 与跨多行的 switch/default）；
    无函数包裹时退回 ±CHECK_WINDOW 行窗口。返回原文片段（含注释，调用方再剥离）。"""
    f = Path(source_root) / path
    if not f.is_file():
        return None
    raw = common.read_text(f)
    stripped = common.strip_comments_and_strings(raw)
    enclosing = None
    for b in common.find_function_bodies(stripped, raw):
        if b["open_line"] <= line_no <= b["close_line"]:
            if enclosing is None or (b["close_line"] - b["open_line"]
                                     < enclosing["close_line"] - enclosing["open_line"]):
                enclosing = b
    if enclosing is not None and enclosing["body_orig"] is not None:
        return enclosing["body_orig"]
    lines = raw.splitlines()
    lo = max(0, line_no - 1 - CHECK_WINDOW)
    hi = min(len(lines), line_no + CHECK_WINDOW)
    return "\n".join(lines[lo:hi])


def finalize_errno(ws, failures, report_lines):
    source_root = ws.get("source_root")
    n_fixed = 0
    for item in ws["items"]:
        sites = item.get("candidate_sites") or []
        if not sites:
            failures.append("errno %s:%s 缺少 candidate_sites"
                            % (item.get("path") or item.get("file"), item.get("line")))
            continue
        site = sites[0]
        decision = item.get("decision")
        path, line_no = item.get("path") or item.get("file"), site["line"]
        status = "OK"
        if decision == "auto-fix":
            region = region_of(path, line_no, source_root)
            if region is None:
                status = "FAIL: 源文件不存在"
            else:
                code = common.strip_comments_and_strings(region)
                main_errno = site["errno"]
                if not _has_symbol(code, main_errno):
                    status = "FAIL: 主 errno %s 未保留（主行为改变）" % main_errno
                else:
                    # 等价伙伴来自等价组（../SKILL.md §5.4），只在代码区匹配
                    group = site.get("group")
                    members = ERRNO_EQUIV_GROUPS.get(group, ())
                    partner_set = set(members) - {main_errno}
                    missing = [p for p in partner_set if not _has_symbol(code, p)]
                    if missing:
                        status = "FAIL: 等价组覆盖不完整（缺 %s）" % ",".join(missing)
                    elif site.get("kind") == "E2" and not _has_symbol(code, "default"):
                        status = "FAIL: E2 缺少 default 兜底"
                    else:
                        n_fixed += 1
        elif decision not in ("confirm", "skip"):
            status = "FAIL: 未知 decision=%s" % decision
        report_lines.append("%s:%d | %s | %s | %s | %s"
                            % (path, line_no, site["kind"], site["errno"],
                               decision, status))
        if status.startswith("FAIL"):
            failures.append("errno %s:%d %s" % (path, line_no, status))
    return n_fixed


def finalize_dualarch(ws, failures, report_lines):
    misreport_closed = 0
    stubs_completed = 0
    for item in ws["items"]:
        decision = item.get("decision")
        kind = item.get("kind", "dualarch")
        if kind == "dualarch" and decision in ("misreport", "drop"):
            misreport_closed += 1
        if kind == "stub" and decision == "rewrite":
            stubs_completed += 1
        if decision not in ("drop", "misreport", "rewrite", "confirm", "skip"):
            failures.append("dualarch %s: 未知 decision=%s"
                            % (item.get("file"), decision))
        report_lines.append("%s | %s:%s | %s | %s | %s"
                            % (kind, item.get("file"),
                               item.get("line", "-"), item.get("func", "-"),
                               decision, item.get("severity", "")))
    return misreport_closed, stubs_completed


def finalize_memory(ws, failures, report_lines):
    """内存序/生命周期：优先使用有依据的语义分级，兼容旧工作集。"""
    n_memorder = 0
    n_safety = 0
    for item in ws["items"]:
        decision = item.get("decision")
        if decision not in ("auto-fix", "candidate", "needs-context", "no-change"):
            failures.append("memory %s:%s 未知 decision=%s"
                            % (item.get("file"), item.get("line"), decision))
            continue
        tier, note = item.get("tier"), item.get("note", "")
        review = item.get("review")
        if review is not None:
            if (not isinstance(review, dict) or review.get("tier") not in ("A", "B", "C")
                    or not isinstance(review.get("evidence"), str)
                    or not review["evidence"].strip()):
                failures.append("memory %s:%s review 缺少有效分级或证据"
                                % (item.get("file"), item.get("line")))
                continue
            tier, note = review["tier"], " ".join(review["evidence"].splitlines())
        if decision == "auto-fix" and tier != "A":
            failures.append("memory %s:%s auto-fix 仅允许 A 档（当前 %s）"
                            % (item.get("file"), item.get("line"), tier))
            continue
        if decision == "auto-fix":
            if item.get("op") == "volatile-index" or item.get("alias_only"):
                failures.append("memory %s:%s volatile 索引和仅别名 UAF 不能自动修复"
                                % (item.get("file"), item.get("line")))
                continue
            if item.get("kind") == "memorder":
                n_memorder += 1
            else:
                n_safety += 1
        report_lines.append("%s | %s:%s | %s | %s | %s | %s | %s"
                            % (item.get("kind"), item.get("file"),
                               item.get("line"), item.get("rule"),
                               tier, decision, item.get("severity", ""), note))
    return n_memorder, n_safety


def update_devkit_summary(reports_dir, counters):
    """categories 回写：dict 则更新；否则降级写 enhancement_counters 顶层键。"""
    path = reports_dir / "devkit_summary.json"
    data = {}
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
    cats = data.get("categories")
    if isinstance(cats, dict):
        cats.update(counters)
    else:
        data.setdefault("enhancement_counters", {}).update(counters)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8")
    return path


def main():
    ap = argparse.ArgumentParser(description="finalize 收敛校验与计数回写")
    ap.add_argument("--work-dir", required=True)
    args = ap.parse_args()

    reports_dir = Path(args.work_dir) / "reports"
    if not reports_dir.is_dir():
        print(json.dumps({"execution_status": "failed",
                          "error": "reports 目录不存在"}))
        return 1

    dualarch = load_workset(reports_dir / "dualarch-workset.json")
    errno = load_workset(reports_dir / "errno-workset.json")
    memory = load_workset(reports_dir / "memory-workset.json")
    if dualarch is None and errno is None and memory is None:
        print(json.dumps({"execution_status": "failed",
                          "error": "未找到 dualarch-workset.json / errno-workset.json / "
                                   "memory-workset.json"}))
        return 1

    failures = []
    counters = {}
    ai_total = 0

    if errno is not None:
        ai_total += validate_origins(errno, failures, "errno")
        if check_pending(errno, failures, "errno"):
            check_identified_issues(errno, failures, "errno")
            report_lines = ["# errno 修复清单（path:line | kind | errno | decision | 校验）"]
            n_fixed = finalize_errno(errno, failures, report_lines)
            counters["ERRNO_AUTO_FIXED"] = n_fixed
            (reports_dir / "errno_fix_list.txt").write_text(
                "\n".join(report_lines) + "\n", encoding="utf-8")

    if dualarch is not None:
        ai_total += validate_origins(dualarch, failures, "dualarch")
        if check_pending(dualarch, failures, "dualarch"):
            check_identified_issues(dualarch, failures, "dualarch")
            report_lines = ["# dualarch 结论清单（kind | file:line | func | decision | severity）"]
            misreport_closed, stubs_completed = finalize_dualarch(
                dualarch, failures, report_lines)
            counters["DUALARCH_MISREPORT"] = misreport_closed
            counters["STUB_COMPLETED"] = stubs_completed
            (reports_dir / "dualarch_fix_list.txt").write_text(
                "\n".join(report_lines) + "\n", encoding="utf-8")

    if memory is not None:
        ai_total += validate_origins(memory, failures, "memory")
        if check_pending(memory, failures, "memory"):
            check_identified_issues(memory, failures, "memory")
            report_lines = ["# 并发/内存亲和性结论清单"
                            "（kind | file:line | rule | tier | decision | severity | note）"]
            n_memorder, n_safety = finalize_memory(memory, failures, report_lines)
            counters["MEMORDER_FIXED"] = n_memorder
            counters["SAFETY_FIXED"] = n_safety
            (reports_dir / "memory_fix_list.txt").write_text(
                "\n".join(report_lines) + "\n", encoding="utf-8")

    counters["AI_SEMANTIC_FINDINGS"] = ai_total
    summary_path = update_devkit_summary(reports_dir, counters)

    # 收敛通过：工作集置 finalized
    if not failures:
        for ws, name in ((dualarch, "dualarch-workset.json"),
                         (errno, "errno-workset.json"),
                         (memory, "memory-workset.json")):
            if ws is None:
                continue
            ws["status"] = "finalized"
            (reports_dir / name).write_text(
                json.dumps(ws, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    print(json.dumps({
        "execution_status": "ok" if not failures else "failed",
        "counters": counters,
        "devkit_summary": str(summary_path),
        "failures": failures[:20],
    }, ensure_ascii=False))
    return 0 if not failures else 1


if __name__ == "__main__":
    sys.exit(main())
