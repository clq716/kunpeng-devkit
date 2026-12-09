#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""机械核对（不做语义判定）：AI 写的 decisions.json 是否齐全、是否符合需求口径，
以及 AI 声称"已修复"的内容在当前源码里是否成立。

脚本会针对 --project-root 重新收集事实，所以"修复后才出现的候选"若没有 decision
也会被拦下。语义判断（是不是误报、要不要补、合并哪些 errno）全部来自 decisions.json；
本脚本只核对格式、口径和源码一致性。

拦截条件：
  1. 当前源码的候选没有 decision（含修复后新出现的候选）
  2. decision 不在规则允许值内；severity 违反 data/rule_policy.json；缺 note；
     非 skip 项缺 message（客户文案）
  3. PORT-STUB-006 rewrite：按函数名回查，函数体仍是常量 return / 空
     （或条件分支仍为空）
  4. PORT-DUALARCH-003 rewrite：当前文件没有带实现的 ARM 分支
  5. PORT-ERRNO-008 auto-fix：未声明 verify.symbols_present；声明的符号没有出现在
     当前函数代码（已剥注释与字符串）里；声明 default_present 却没有 default；
     等价组伙伴缺失且无 group_exceptions 说明；函数级已覆盖，但个别语句
     （if / else if / 三元 / 返回值判断）只含组内一个成员——同函数有判断点漏合并
  6. confirm 项没有 resolved: true（用户尚未确认）

用法：python3 check_done.py --project-root <DIR> --decisions <FILE> --out-dir <DIR>
输出：<out-dir>/fix_list.md、<out-dir>/summary.json；exit 0 表示收敛。
"""

import argparse
import json
import re
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common  # noqa: E402
import collect_arch  # noqa: E402
import collect_errno  # noqa: E402

DATA_DIR = Path(__file__).resolve().parent.parent / "assets"
SEV_RANK = {"high": 0, "medium": 1, "low": 2, "info": 3}
KIND_RULE = {"file": "PORT-DUALARCH-003", "stub": "PORT-STUB-006",
             "branch": "PORT-STUB-006", "errno": "PORT-ERRNO-008"}
RULE_TITLE = {
    "PORT-DUALARCH-003": "PORT-DUALARCH-003 双架构文件的 x86 分支（误报治理）",
    "PORT-STUB-006": "PORT-STUB-006 过编译占位实现",
    "PORT-ERRNO-008": "PORT-ERRNO-008 errno / 返回值单一假设",
}


def parse_id(cid):
    parts = cid.split(":", 2)
    if len(parts) == 3:
        return parts[0], parts[1], parts[2]
    if len(parts) == 2:
        return parts[0], parts[1], None
    return None, None, None


def load_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _branches_of(root, rel):
    f = Path(root) / rel
    if not f.is_file():
        return None
    original = common.read_text(f)
    stripped = common.strip_comments_and_strings(original)
    comment = collect_arch.comment_only_text(original, stripped)
    return collect_arch.branch_facts(original, stripped, comment,
                                     collect_arch.parse_pp_frames(stripped))


def _file_placeholders(root, rel, open_line=None, close_line=None):
    branches = _branches_of(root, rel) or []
    inner = branches
    if open_line is not None:
        inner = [b for b in branches if open_line <= b["line"] <= close_line]
    return collect_arch._placeholder_branches(inner, branches)


def _judge_placeholders(where, placeholders, warnings):
    """占位在 ARM 侧 / 非 x86 侧 / x86 侧都算未修复；归属不明的只告警。"""
    for p in placeholders:
        desc = "%s（%s:L%d，%s）" % (p["cond"], where, p["line"], p["body_shape"])
        if p["side"] == "x86-side":
            return "FAIL: x86 侧仍为占位 %s：项目由 x86 迁移而来，x86 侧不能只剩常量 return/空" % desc
        if p["side"] == "arm":
            return "FAIL: 函数内 %s 仍为占位" % desc
        if p["side"] == "non-x86-side":
            return "FAIL: 函数内 #else %s 仍为占位（x86 之外的架构走这里）" % desc
        if p["side"] == "other-arch":
            continue
        warnings.append("%s: #else %s 为常量 return/空，但同级分支没有架构宏，归属需人工确认"
                        % (where, desc))
    return None


def verify_stub_function(root, rel, key, warnings):
    fb = collect_arch.load_function(root, rel, key)
    if fb is None:
        return "FAIL: 函数 %s 在当前源码中不存在（改名或删除需人工确认）" % key
    shape = collect_arch._body_shape(fb)
    if shape != "other":
        return "FAIL: 函数体仍为占位（body_shape=%s）" % shape
    verdict = _judge_placeholders(key, _file_placeholders(root, rel, fb["open_line"],
                                                          fb["close_line"]), warnings)
    if verdict:
        return verdict
    return "OK: 函数体已有实现，且函数内没有占位分支（%s:L%d）" % (rel, fb["open_line"])


def verify_branch(root, rel, kind, cond):
    if not cond:
        return "FAIL: 无法定位分支（候选已变化，且 decision 未提供 verify.cond）"
    branches = _branches_of(root, rel)
    if branches is None:
        return "FAIL: 源文件不存在"
    still = [b for b in branches if b["kind"] == kind and b["cond"] == cond
             and b["code_lines"] == 0]
    if still:
        return "FAIL: 条件分支仍为空（%s:L%d %s）" % (rel, still[0]["line"], cond)
    return "OK: 条件分支已有实现"


def verify_file_rewrite(root, rel, verify):
    if not (verify or {}).get("arm_branch_with_code"):
        return "FAIL: 缺少 verify.arm_branch_with_code=true（无法核对是否补了 ARM 实现）"
    branches = _branches_of(root, rel)
    if branches is None:
        return "FAIL: 源文件不存在"
    ok = [b for b in branches if b["arch"] in ("arm", "both") and b["code_lines"] > 0]
    placeholders = _file_placeholders(root, rel)
    for p in placeholders:
        if p["side"] == "x86-side":
            return ("FAIL: x86 侧仍为占位 %s（L%d，%s）：项目由 x86 迁移而来，x86 侧不能只剩常量 return/空"
                    % (p["cond"], p["line"], p["body_shape"]))
        if p["side"] == "non-x86-side":
            return "FAIL: 当前文件 x86 帧的 #else 仍为占位 %s（L%d，%s）" % (
                p["cond"], p["line"], p["body_shape"])
    if ok:
        return "OK: 已有带实现的 ARM 分支（%s:L%d）" % (rel, ok[0]["line"])
    # 修复形态二：x86 代码被 x86 宏守住，回退实现放在同一帧的 #else 里（没有 ARM 宏）
    x86_frames = {b["frame"] for b in branches if b["arch"] == "x86"}
    fallback = [b for b in branches if b["arch"] == "else" and b["kind"] == "else"
                and b["frame"] in x86_frames and b["code_lines"] > 0 and b["body_shape"] == "other"]
    if fallback:
        return ("OK: ARM 走 x86 帧的 #else 实现（%s:L%d，未标 ARM 宏）"
                % (rel, fallback[0]["line"]))
    return "FAIL: 当前文件没有带实现的 ARM 分支（也没有 x86 帧 #else 侧的实现）"


def verify_errno(root, rel, key, verify, groups, same_value, warnings, where):
    verify = verify or {}
    syms = verify.get("symbols_present")
    if not isinstance(syms, list) or not syms:
        return "FAIL: 缺少 verify.symbols_present（无法核对修复结果）"
    fb = collect_arch.load_function(root, rel, key)
    if fb is None:
        return "FAIL: 函数 %s 在当前源码中不存在（改名或删除需人工确认）" % key
    code = fb["body"]
    missing = [s for s in syms if not re.search(r"\b%s\b" % re.escape(s), code)]
    if missing:
        return "FAIL: 声明已处理的符号未出现在当前函数代码中（缺 %s）" % ",".join(missing)
    if verify.get("default_present"):
        switches = []
        for rec in collect_errno.file_errno_facts(root, rel):
            if rec["func_key"] == key:
                switches.extend(rec["switches"])
        if not any(s["has_default"] for s in switches):
            return "FAIL: 声明有 default 兜底，但当前函数的 switch 没有 default"
    present = set(collect_errno.ERRNO_TOKEN_RE.findall(code))
    exceptions = verify.get("group_exceptions") or {}
    for name in sorted(present):
        for gname, members in groups.items():
            if name not in members:
                continue
            for m in members:
                if m in present or m in syms:
                    continue
                reason = exceptions.get(m) or exceptions.get(gname)
                if reason:
                    warnings.append("%s: 等价组 %s 缺 %s，已记录例外：%s"
                                    % (where, gname, m, reason))
                elif gname in same_value:
                    warnings.append("%s: 等价组 %s 缺 %s（同值组，不合并）" % (where, gname, m))
                else:
                    return "FAIL: 等价组 %s 覆盖不完整（缺 %s）" % (gname, m)
    partial = _partial_group_statements(code, groups, same_value, exceptions)
    if partial:
        return ("FAIL: 函数级已处理等价组，但有 %d 处语句只含组内一个成员（如 %s），"
                "同函数其它判断点仍会漏掉伙伴 errno；逐处合并，或在 verify.group_exceptions 说明"
                % (len(partial), partial[0]))
    return "OK: 已处理符号 %s 均在当前函数代码中" % ",".join(syms)


def _partial_group_statements(code, groups, same_value, exceptions):
    """语句级核对：带 ==/!= 比较的语句里出现等价组成员却缺伙伴，说明同函数有判断点没合并。
    switch 的 case 标签不含比较运算，不在此列（由函数级核对负责）。"""
    partial = []
    for stmt in re.split(r"[;{}]", code):
        if not re.search(r"==|!=", stmt):
            continue
        toks = set(t for t in collect_errno.ERRNO_TOKEN_RE.findall(stmt)
                   if collect_errno.is_errno_symbol(t))
        for gname, members in groups.items():
            if gname in same_value or not (toks & set(members)):
                continue
            lack = [m for m in members if m not in toks]
            if lack and not (exceptions.get(gname) or any(exceptions.get(m) for m in lack)):
                partial.append("%s 缺 %s" % ("/".join(sorted(toks & set(members))), ",".join(lack)))
    return partial


def update_devkit_summary(path, counters):
    """与 finalize.py 同一约定：categories 是 dict 则更新，否则写 enhancement_counters。"""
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
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def main():
    ap = argparse.ArgumentParser(description="decisions.json 机械核对")
    ap.add_argument("--project-root", required=True)
    ap.add_argument("--decisions", required=True)
    ap.add_argument("--out-dir", required=True)
    ap.add_argument("--devkit-summary", help="可选：把 counters 回写进该 devkit_summary.json 的 categories")
    args = ap.parse_args()

    root = Path(args.project_root).resolve()
    if not root.is_dir():
        print(json.dumps({"execution_status": "failed", "error": "project-root 不存在"}))
        return 1
    policy = load_json(DATA_DIR / "rule_policy.json")
    group_data = load_json(DATA_DIR / "errno_groups.json")
    groups = group_data["groups"]
    same_value = set(group_data.get("same_value_groups", {}))
    doc = load_json(args.decisions)
    items = doc.get("items") if isinstance(doc, dict) else doc
    if not isinstance(items, list):
        print(json.dumps({"execution_status": "failed",
                          "error": "decisions.json 应为 {\"items\": [...]}"}))
        return 1

    arch = collect_arch.collect(root)
    err = collect_errno.collect(root)
    cands = {c["id"]: c for c in arch["candidates"] + err["candidates"]}

    failures, warnings, rows = [], [], []
    seen = {}
    for dec in items:
        cid = dec.get("id")
        where = cid or "<无 id>"
        if not cid:
            failures.append("decision 项缺少 id")
            continue
        if cid in seen:
            failures.append("%s: 重复的 decision" % cid)
        seen[cid] = dec
        cand = cands.get(cid)
        kind, rel, key = parse_id(cid)
        origin = dec.get("origin", "collector")
        rule = dec.get("rule")
        if origin == "ai-semantic":
            rel = dec.get("file")
            key = dec.get("func_key")
            if rule not in policy:
                failures.append("%s: rule 非法（%s）" % (where, rule))
                continue
            if not rel:
                failures.append("%s: ai-semantic 项缺少 file" % where)
                continue
        else:
            if cand is None:
                if kind not in KIND_RULE:
                    failures.append("%s: 未知的候选 id 形式" % where)
                    continue
                if rule not in policy:
                    failures.append("%s: rule 非法（%s）" % (where, rule))
                    continue
            else:
                if rule != KIND_RULE[cand["kind"]]:
                    failures.append("%s: rule 应为 %s（实际 %s）"
                                    % (where, KIND_RULE[cand["kind"]], rule))
                    continue
        pol = policy.get(rule, {})
        decision = dec.get("decision")
        status = "—"
        if decision not in pol.get("decisions", []):
            failures.append("%s: decision=%s 不在 %s 允许值内" % (where, decision, rule))
        sev = dec.get("severity")
        if sev not in SEV_RANK:
            failures.append("%s: severity 非法（%s）" % (where, sev))
        else:
            if decision in pol.get("severity_min", {}):
                if SEV_RANK[sev] > SEV_RANK[pol["severity_min"][decision]]:
                    failures.append("%s: severity=%s 低于 %s 对 %s 的下限 %s"
                                    % (where, sev, rule, decision, pol["severity_min"][decision]))
            if decision in pol.get("severity_max", {}):
                if SEV_RANK[sev] < SEV_RANK[pol["severity_max"][decision]]:
                    failures.append("%s: severity=%s 高于 %s 对 %s 的上限 %s"
                                    % (where, sev, rule, decision, pol["severity_max"][decision]))
        if not (dec.get("note") or "").strip():
            failures.append("%s: 缺少 note（判定依据）" % where)
        if decision != "skip" and not (dec.get("message") or "").strip():
            failures.append("%s: 缺少 message（客户文案）" % where)

        if decision == "confirm" and not dec.get("resolved"):
            failures.append("%s: confirm 项尚未经用户确认（resolved 不为 true）" % where)

        if rule == "PORT-STUB-006" and decision == "rewrite":
            if kind == "branch":
                verify = dec.get("verify") or {}
                bkind = cand["branch_kind"] if cand is not None else verify.get("branch_kind")
                bcond = cand["cond"] if cand is not None else verify.get("cond")
                status = verify_branch(root, rel, bkind, bcond)
            elif key:
                status = verify_stub_function(root, rel, key, warnings)
            else:
                status = "FAIL: 无法定位（缺少函数名或分支条件）"
        elif rule == "PORT-DUALARCH-003" and decision == "rewrite":
            status = verify_file_rewrite(root, rel, dec.get("verify"))
        elif rule == "PORT-ERRNO-008" and decision in ("auto-fix", "confirm"):
            if key:
                status = verify_errno(root, rel, key, dec.get("verify"), groups,
                                      same_value, warnings, where)
            else:
                status = "FAIL: 无法定位函数"
        if status.startswith("FAIL"):
            failures.append("%s: %s" % (where, status))

        line = cand.get("line") if cand is not None else dec.get("line_at_decision")
        loc = rel if key is None else "%s:%s" % (rel, key)
        if line:
            loc = "%s（%s:L%s）" % (loc, rel, line)
        rows.append({"rule": rule, "id": cid, "origin": origin, "loc": loc,
                     "decision": decision, "severity": sev,
                     "message": dec.get("message", ""), "status": status,
                     "candidate_present": cand is not None})

    for cid in sorted(cands):
        if cid not in seen:
            failures.append("%s: 当前源码的候选没有 decision（未判定）" % cid)

    vanished = [r for r in rows if not r["candidate_present"] and r["origin"] == "collector"]
    for r in vanished:
        if r["decision"] not in ("rewrite", "auto-fix"):
            warnings.append("%s: 候选已不在当前源码中（结构已变化）" % r["id"])

    counters = Counter()
    for r in rows:
        if r["origin"] == "ai-semantic":
            counters["AI_SEMANTIC_FINDINGS"] += 1
        d = r["decision"]
        if r["rule"] == "PORT-DUALARCH-003" and d == "misreport":
            counters["DUALARCH_MISREPORT"] += 1
        elif r["rule"] == "PORT-DUALARCH-003" and d == "drop":
            counters["DUALARCH_DROPPED"] += 1
        elif r["rule"] == "PORT-DUALARCH-003" and d == "rewrite":
            counters["DUALARCH_REWRITTEN"] += 1
        elif r["rule"] == "PORT-STUB-006" and d == "rewrite":
            counters["STUB_COMPLETED"] += 1
        elif r["rule"] == "PORT-ERRNO-008" and d == "auto-fix":
            counters["ERRNO_AUTO_FIXED"] += 1
        elif d == "confirm":
            counters["CONFIRM_RESOLVED"] += 1
        elif d == "suggest":
            counters["%s_SUGGESTED" % {"PORT-DUALARCH-003": "DUALARCH",
                                       "PORT-STUB-006": "STUB",
                                       "PORT-ERRNO-008": "ERRNO"}.get(r["rule"], "OTHER")] += 1
        elif d == "skip":
            counters["SKIPPED"] += 1

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    md = ["# 亲和性分析修复清单（架构适配）", "",
          "- 源码：`%s`" % root, "- 判定文件：`%s`" % args.decisions,
          "- 收敛状态：**%s**" % ("已收敛" if not failures else "未收敛，见 summary.json"),
          ""]
    for rule in ("PORT-DUALARCH-003", "PORT-STUB-006", "PORT-ERRNO-008"):
        sub = [r for r in rows if r["rule"] == rule]
        if not sub:
            continue
        main_rows = [r for r in sub if r["decision"] not in ("drop", "skip")]
        if main_rows:
            md += ["## %s" % RULE_TITLE.get(rule, rule), "",
                   "| 位置 | decision | severity | 文案 | 源码核对 |",
                   "|---|---|---|---|---|"]
            for r in sorted(main_rows, key=lambda x: str(x["loc"])):
                text = (r["message"] or "").replace("|", "\\|").replace("\n", " ")
                md.append("| %s | %s | %s | %s | %s |" % (r["loc"], r["decision"],
                                                         r["severity"], text, r["status"]))
            md.append("")
        dropped = [r for r in sub if r["decision"] == "drop"]
        if dropped:
            md += ["### %s —— 已确认不纳入 ARM 构建（整条不报）" % RULE_TITLE.get(rule, rule), ""]
            md += ["- %s" % r["loc"] for r in dropped] + [""]
        skipped = [r for r in sub if r["decision"] == "skip"]
        if skipped:
            md += ["### %s —— 已判定无需处理（skip，依据见 decisions.json 的 note）" % RULE_TITLE.get(rule, rule), ""]
            md += ["- %s" % r["loc"] for r in skipped] + [""]
    if warnings:
        md += ["## 告警", ""] + ["- " + w for w in warnings] + [""]
    (out_dir / "fix_list.md").write_text("\n".join(md) + "\n", encoding="utf-8")

    summary = {
        "execution_status": "ok" if not failures else "failed",
        "converged": not failures,
        "project_root": str(root),
        "candidates_current": len(cands),
        "decisions": len(rows),
        "counters": dict(counters),
        "warnings": warnings,
        "failures": failures,
    }
    (out_dir / "summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if args.devkit_summary:
        update_devkit_summary(Path(args.devkit_summary), dict(counters))
    print(json.dumps({"execution_status": summary["execution_status"],
                      "converged": summary["converged"],
                      "counters": dict(counters),
                      "failures": len(failures), "warnings": len(warnings),
                      "summary": str(out_dir / "summary.json")}, ensure_ascii=False))
    return 0 if not failures else 1


if __name__ == "__main__":
    sys.exit(main())
