#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Affinity Analyze 报告校验、状态回写、批准/拒绝与摘要工具。

无第三方依赖，兼容 Python 3.7+。所有约束与 assets/affinity-report-schema.json（1.2）逐条对应：
Schema 能表达的写在 Schema 里，路径逃逸、汇总计数、交叉引用、覆盖一致性在这里校验。
两者对同一输入必须给出相同结论（scripts/verify_fixtures.sh 用同一批样例同时验证两者）。

子命令：
  check   <report.json>                 校验；0 合规，1 有违规，2 文件不可读/非 JSON
  set     <report.json> --id ...        修改执行结果回写（modified / failed / skipped / 复扫 / 目标机）
  approve <report.json> --id ...        用户批准方案 B：confirmation_status=approved，modification_status=not_started
  reject  <report.json> --id ...        用户拒绝方案 B：confirmation_status=rejected，modification_status=skipped
  summary <report.json>                 摘要；报告不是合法 JSON 或无此文件时返回非 0，报告违规时返回 1
"""
import argparse
import datetime
import json
import os
import re
import sys

SCHEMA_VERSION = "1.2"
R1, R2, R3 = "PORT-PAGESIZE-001", "PORT-CACHELINE-004", "PORT-PACKED-005"
RULES = (R1, R2, R3)
ID_PREFIX = {R1: "AA-R1-", R2: "AA-R2-", R3: "AA-R3-"}
EXEC_STATUS = ("completed", "partial", "failed")
VERDICTS = ("confirmed", "suspect", "excluded")
FIX_PLAN_RULE = {"none": None, "r1_runtime_pagesize": R1, "r3_plan_a": R3, "r3_plan_b": R3}
CONFIRM = ("not_required", "pending", "approved", "rejected")
AUTHORIZATION = ("none", "auto", "user_approved")
MOD = ("not_applicable", "not_started", "deferred", "applied", "failed", "skipped")
CHECK4 = ("not_applicable", "not_run", "passed", "failed")
USAGE = ("alignas", "padding", "stride", "allocation", "other")
USAGE_FORM = ("compile_time", "runtime")

TOP_FIELDS = {
    "schema_version": str, "generated_at": str, "project_root": str,
    "execution_status": str, "error": str, "rules_executed": list, "rules_failed": list,
    "l3_128b_requested": bool, "scan_coverage": dict, "summary": dict,
    "findings": list, "cacheline_locations": list,
}
COVERAGE_FIELDS = {
    "files_found": int, "files_read": int, "files_failed": int, "unreadable_files": list,
    "grep_errors": int, "coverage_complete": bool, "excluded_dirs": list,
    "r1_p1": int, "r1_p2": int, "r1_p3_skipped": int, "r2": int,
    "r3_packed": int, "r3_atomic": int,
}
SUMMARY_FIELDS = ("confirmed", "suspect", "excluded", "auto_modifiable", "pending_user_confirmation")
FINDING_FIELDS = {
    "finding_id": str, "rule_id": str, "verdict": str, "file": str, "line": int,
    "symbol": str, "evidence": str, "reason": str, "missing_evidence": str,
    "suggested_action": str, "impact_locations": list, "fix_plan": str,
    "auto_modifiable": bool, "needs_user_confirmation": bool, "confirmation_status": str,
    "change_authorization": str, "requires_platform_check": bool, "platform_evidence": str,
    "modification_status": str, "modified_files": list, "modification_note": str,
    "rescan_status": str, "target_run_status": str,
}
LOCATION_FIELDS = {
    "finding_id": str, "file": str, "line": int, "symbol": str, "current_usage": str,
    "usage_form": str, "related_refs": list, "evaluate_reason": str,
    "impact_scope": str, "suggested_direction": str,
}

DRIVE = re.compile(r"^[A-Za-z]:")
SCHEME = re.compile(r"^[A-Za-z][A-Za-z0-9+.\-]*://")


def _is(value, typ):
    if typ is int:
        return isinstance(value, int) and not isinstance(value, bool)
    return isinstance(value, typ)


def _check_fields(obj, spec, where, errs):
    ok = True
    for name, typ in spec.items():
        if name not in obj:
            errs.append("%s: 缺少字段 %s" % (where, name))
            ok = False
        elif not _is(obj[name], typ):
            errs.append("%s: 字段 %s 类型应为 %s" % (where, name, typ.__name__))
            ok = False
    for name in obj:
        if name not in spec:
            errs.append("%s: 不允许的额外字段 %s" % (where, name))
            ok = False
    return ok


def path_problem(path):
    """返回路径不安全的原因；安全时返回 None。按 / 和 \\ 两种分隔符做词法校验，与平台无关。"""
    if not isinstance(path, str) or not path:
        return "路径为空"
    if "\x00" in path:
        return "路径含空字符"
    if DRIVE.match(path):
        return "不得使用盘符路径"
    if path.startswith("/") or path.startswith("\\"):
        return "不得使用绝对路径"
    if SCHEME.match(path):
        return "不得使用 URL"
    parts = [p for p in re.split(r"[/\\]+", path)]
    if any(p == ".." for p in parts):
        return "路径不得包含 .. 分量"
    if all(p in ("", ".") for p in parts):
        return "路径不得为空或仅表示当前目录"
    return None


def resolve_within(root, path):
    """判断 path 规范化后是否落在 root 之内，并阻止符号链接逃逸。

    候选存在时以 realpath 为准；候选尚不存在时保留词法校验，以便报告能够
    引用即将创建的文件。PROJECT_ROOT 先做 normpath，空路径和文件系统根目录
    不作为有效项目根。
    """
    if not isinstance(root, str) or not isinstance(path, str) or not root.strip() or not path:
        return False
    root_n = os.path.normpath(root.replace("\\", os.sep))
    if root_n in ("", ".", os.path.abspath(os.sep)):
        return False
    # PROJECT_ROOT 中的父目录分量会把约束边界移出调用方声明的位置。
    root_parts = root.replace("\\", "/").split("/")
    if ".." in root_parts:
        return False

    path_n = os.path.normpath(path.replace("\\", os.sep))
    if any(part == ".." for part in path.replace("\\", "/").split("/")):
        return False
    root_abs = os.path.abspath(root_n)
    candidate_abs = path_n if os.path.isabs(path_n) else os.path.join(root_abs, path_n)
    candidate_abs = os.path.normpath(candidate_abs)
    try:
        lexical_ok = os.path.commonpath((root_abs, candidate_abs)) == root_abs
    except ValueError:
        return False
    if not lexical_ok:
        return False
    real_root = os.path.realpath(root_abs)
    real_candidate = os.path.realpath(candidate_abs)
    # A symlink component can escape even when the final leaf does not yet
    # exist (for example, ``link/escape.c`` where link points outside root).
    # Resolve that case too; ordinary not-yet-created paths retain lexical
    # checking when realpath makes no change.
    if os.path.exists(candidate_abs) or real_candidate != candidate_abs:
        try:
            return os.path.commonpath((real_root, real_candidate)) == real_root
        except ValueError:
            return False
    return True


def _is_iso8601(value):
    """Accept an ISO-8601 date/time, including a trailing Z or numeric offset."""
    if not isinstance(value, str) or not value.strip():
        return False
    text = value.strip()
    # datetime.fromisoformat accepts the forms we emit, but Python 3.7 does not
    # understand the common UTC ``Z`` suffix.
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        datetime.datetime.fromisoformat(text)
    except (TypeError, ValueError):
        return False
    return "T" in text or "t" in text


def compute_summary(findings):
    out = dict((k, 0) for k in SUMMARY_FIELDS)
    for f in findings:
        if not isinstance(f, dict):
            continue
        if f.get("verdict") in VERDICTS:
            out[f["verdict"]] += 1
        if f.get("auto_modifiable") is True:
            out["auto_modifiable"] += 1
        if f.get("confirmation_status") == "pending":
            out["pending_user_confirmation"] += 1
    return out


def check_finding(f, idx, executed, root, errs):
    where = "findings[%d]" % idx
    if not isinstance(f, dict):
        errs.append("%s: 应为对象" % where)
        return
    if not _check_fields(f, FINDING_FIELDS, where, errs):
        return
    where = "%s(%s)" % (where, f["finding_id"])
    rule, verdict, plan = f["rule_id"], f["verdict"], f["fix_plan"]
    auto, need, conf = f["auto_modifiable"], f["needs_user_confirmation"], f["confirmation_status"]
    auth, mod = f["change_authorization"], f["modification_status"]

    if rule not in RULES:
        errs.append("%s: rule_id 非法" % where)
        return
    if not re.match(r"^" + re.escape(ID_PREFIX[rule]) + r"[0-9]{3,}$", f["finding_id"]):
        errs.append("%s: finding_id 应形如 %s001 且与 rule_id 对应" % (where, ID_PREFIX[rule]))
    if rule not in executed:
        errs.append("%s: 所属专项不在 rules_executed 中（失败专项不得产生结果）" % where)
    if verdict not in VERDICTS:
        errs.append("%s: verdict 非法" % where)
    if plan not in FIX_PLAN_RULE:
        errs.append("%s: fix_plan 非法" % where)
    elif FIX_PLAN_RULE[plan] is not None and FIX_PLAN_RULE[plan] != rule:
        errs.append("%s: fix_plan=%s 与 rule_id 不匹配" % (where, plan))
    if conf not in CONFIRM:
        errs.append("%s: confirmation_status 非法" % where)
    if auth not in AUTHORIZATION:
        errs.append("%s: change_authorization 非法" % where)
    if mod not in MOD:
        errs.append("%s: modification_status 非法" % where)
    for key in ("rescan_status", "target_run_status"):
        if f[key] not in CHECK4:
            errs.append("%s: %s 非法" % (where, key))
    if f["line"] < 1:
        errs.append("%s: line 必须 >= 1" % where)
    for key in ("symbol", "evidence", "reason"):
        if not str(f[key]).strip():
            errs.append("%s: %s 不得为空" % (where, key))

    # P1：路径安全（锚点与影响位置、修改文件）
    for key in ("file",):
        why = path_problem(f[key])
        if why:
            errs.append("%s: [P1] %s %s" % (where, key, why))
        elif not resolve_within(root, f[key]):
            errs.append("%s: [P1] %s 规范化后不在 PROJECT_ROOT 内" % (where, key))
    if verdict == "confirmed" and not f["impact_locations"]:
        errs.append("%s: [P1] confirmed 结果必须列出至少 1 处影响位置" % where)
    for i, loc in enumerate(f["impact_locations"]):
        w = "%s.impact_locations[%d]" % (where, i)
        if not isinstance(loc, dict):
            errs.append("%s: 应为对象" % w)
            continue
        if not _check_fields(loc, {"file": str, "line": int}, w, errs):
            continue
        why = path_problem(loc["file"])
        if why:
            errs.append("%s: [P1] file %s" % (w, why))
        elif not resolve_within(root, loc["file"]):
            errs.append("%s: [P1] file 规范化后不在 PROJECT_ROOT 内" % w)
        if loc["line"] < 1:
            errs.append("%s: line 必须 >= 1" % w)
    for i, p in enumerate(f["modified_files"]):
        why = path_problem(p)
        if why:
            errs.append("%s: [P1] modified_files[%d] %s" % (where, i, why))
        elif not resolve_within(root, p):
            errs.append("%s: [P1] modified_files[%d] 规范化后不在 PROJECT_ROOT 内" % (where, i))

    # V1：R2 默认不修改
    if rule == R2:
        if auto:
            errs.append("%s: [V1] R2 的 auto_modifiable 必须为 false" % where)
        if plan != "none":
            errs.append("%s: [V1] R2 的 fix_plan 必须为 none" % where)
        if mod != "not_applicable":
            errs.append("%s: [V1] R2 的 modification_status 必须为 not_applicable" % where)
        if need:
            errs.append("%s: [V1] R2 不产生待用户确认的修改" % where)
        if conf != "not_required":
            errs.append("%s: [V1] R2 的 confirmation_status 必须为 not_required" % where)
        if auth != "none":
            errs.append("%s: [V1] R2 的 change_authorization 必须为 none" % where)
    # V2：非 confirmed 不得修改、不需目标机确认
    if verdict in ("suspect", "excluded"):
        if auto:
            errs.append("%s: [V2] %s 的 auto_modifiable 必须为 false" % (where, verdict))
        if plan != "none":
            errs.append("%s: [V2] %s 的 fix_plan 必须为 none" % (where, verdict))
        if mod != "not_applicable":
            errs.append("%s: [V2] %s 的 modification_status 必须为 not_applicable" % (where, verdict))
        if need:
            errs.append("%s: [V2] %s 不产生待用户确认的修改" % (where, verdict))
        if conf != "not_required" or auth != "none":
            errs.append("%s: [V2] %s 不得带确认状态或修改授权" % (where, verdict))
        if f["requires_platform_check"]:
            errs.append("%s: [V2] %s 的 requires_platform_check 必须为 false" % (where, verdict))
    # V3：confirmed 必须标记需目标机确认
    if verdict == "confirmed" and not f["requires_platform_check"]:
        errs.append("%s: [V3] confirmed 的 requires_platform_check 必须为 true" % where)
    if verdict == "suspect" and not f["missing_evidence"].strip():
        errs.append("%s: [V3] suspect 必须填写 missing_evidence" % where)
    if verdict == "confirmed" and not f["suggested_action"].strip():
        errs.append("%s: [V3] confirmed 必须填写 suggested_action" % where)
    # V4：用户确认与授权
    if need:
        if auto:
            errs.append("%s: [V4] needs_user_confirmation=true 时 auto_modifiable 必须为 false" % where)
        if conf == "not_required":
            errs.append("%s: [V4] needs_user_confirmation=true 时 confirmation_status 不得为 not_required" % where)
        if auth not in ("none", "user_approved"):
            errs.append("%s: [V4] 需确认的条目 change_authorization 只能为 none 或 user_approved" % where)
    else:
        if conf != "not_required":
            errs.append("%s: [V4] needs_user_confirmation=false 时 confirmation_status 必须为 not_required" % where)
        if auth not in ("none", "auto"):
            errs.append("%s: [V4] 无需确认的条目 change_authorization 只能为 none 或 auto" % where)
    if conf == "approved" and auth != "user_approved":
        errs.append("%s: [V4] 已批准的条目 change_authorization 必须为 user_approved" % where)
    if conf != "approved" and auth == "user_approved":
        errs.append("%s: [V4] 未经批准的条目不得声称用户已授权" % where)
    # V6：方案 B
    if plan == "r3_plan_b":
        if auto:
            errs.append("%s: [V6] 方案 B 的 auto_modifiable 必须为 false" % where)
        if not need:
            errs.append("%s: [V6] 方案 B 的 needs_user_confirmation 必须为 true" % where)
    # V5：自动修改准入
    if auto:
        if verdict != "confirmed":
            errs.append("%s: [V5] auto_modifiable=true 要求 verdict=confirmed" % where)
        if plan not in ("r1_runtime_pagesize", "r3_plan_a"):
            errs.append("%s: [V5] auto_modifiable=true 要求 fix_plan 为 r1_runtime_pagesize 或 r3_plan_a" % where)
        if need or auth != "auto":
            errs.append("%s: [V5] 自动修改的条目必须 needs_user_confirmation=false 且 change_authorization=auto" % where)
    # V7：进入修改流程的状态
    if mod in ("not_started", "deferred", "applied", "failed", "skipped"):
        if verdict != "confirmed" or plan == "none":
            errs.append("%s: [V7] modification_status=%s 要求 verdict=confirmed 且有修改方案" % (where, mod))
    if plan == "none" and mod != "not_applicable":
        errs.append("%s: [V7] 无修改方案时 modification_status 必须为 not_applicable" % where)
    if plan != "none" and mod == "not_applicable":
        errs.append("%s: [V7] 有修改方案时 modification_status 不得为 not_applicable" % where)
    # V8：applied 必须有授权
    if mod == "applied":
        if not f["modified_files"]:
            errs.append("%s: [V8] applied 必须列出 modified_files" % where)
        auto_ok = auto and auth == "auto"
        approved_ok = conf == "approved" and auth == "user_approved"
        if not (auto_ok or approved_ok):
            errs.append("%s: [V8] applied 要求自动修改授权或用户已批准" % where)
    elif f["modified_files"]:
        errs.append("%s: [V8] 仅 applied 允许填写 modified_files" % where)
    # V9：状态组合
    if mod == "deferred" and conf != "pending":
        errs.append("%s: [V9] deferred 要求 confirmation_status=pending" % where)
    if conf == "pending" and mod != "deferred":
        errs.append("%s: [V9] pending 时 modification_status 必须为 deferred" % where)
    if conf == "rejected" and mod != "skipped":
        errs.append("%s: [V9] 用户拒绝后 modification_status 必须为 skipped" % where)
    if mod in ("failed", "skipped") and not f["modification_note"].strip():
        errs.append("%s: [V9] %s 必须在 modification_note 写明原因" % (where, mod))
    if mod == "not_started" and not (auto or conf == "approved"):
        errs.append("%s: [V9] not_started 要求自动修改准入或用户已批准" % where)
    # V10：验证状态
    if f["rescan_status"] in ("passed", "failed") and mod != "applied":
        errs.append("%s: [V10] 只有已修改的条目才有复扫结论" % where)
    if f["target_run_status"] in ("passed", "failed") and not f["platform_evidence"].strip():
        errs.append("%s: [V10] 目标机运行结论必须附 platform_evidence" % where)
    if f["target_run_status"] in ("passed", "failed") and verdict != "confirmed":
        errs.append("%s: [V10] 目标机运行结论要求 verdict=confirmed" % where)


def check(report):
    errs = []
    if not isinstance(report, dict):
        return ["顶层应为 JSON 对象"]
    if not _check_fields(report, TOP_FIELDS, "顶层", errs):
        return errs
    if report["schema_version"] != SCHEMA_VERSION:
        errs.append("schema_version 应为 %s" % SCHEMA_VERSION)
    if not _is_iso8601(report["generated_at"]):
        errs.append("generated_at 必须是非空 ISO 8601 日期时间")
    root = report["project_root"]
    if not root.strip():
        errs.append("project_root 不得为空")
    status = report["execution_status"]
    if status not in EXEC_STATUS:
        errs.append("execution_status 非法")
    executed, failed = report["rules_executed"], report["rules_failed"]
    for name, lst in (("rules_executed", executed), ("rules_failed", failed)):
        if any(r not in RULES for r in lst) or len(set(map(str, lst))) != len(lst):
            errs.append("%s 只能包含三个专项编号且不得重复" % name)
    if set(map(str, executed)) & set(map(str, failed)):
        errs.append("同一专项不得同时出现在 rules_executed 与 rules_failed")
    if set(map(str, executed)) | set(map(str, failed)) != set(RULES):
        errs.append("rules_executed 与 rules_failed 合起来必须恰好覆盖三个专项")
    if status == "completed" and failed:
        errs.append("completed 时 rules_failed 必须为空")
    if status == "partial" and not (executed and failed):
        errs.append("partial 要求既有成功专项也有失败专项")
    if status == "failed" and (executed or report["findings"] or report["cacheline_locations"]):
        errs.append("failed 时 rules_executed、findings、cacheline_locations 必须为空")
    if status in ("partial", "failed") and not report["error"].strip():
        errs.append("%s 时必须在 error 写明原因" % status)

    # 扫描覆盖
    cov = report["scan_coverage"]
    if _check_fields(cov, COVERAGE_FIELDS, "scan_coverage", errs):
        for key in ("files_found", "files_read", "files_failed", "grep_errors",
                    "r1_p1", "r1_p2", "r1_p3_skipped", "r2", "r3_packed", "r3_atomic"):
            if cov[key] < 0:
                errs.append("scan_coverage.%s 不得为负数" % key)
        if any(not isinstance(item, str) for item in cov["excluded_dirs"]):
            errs.append("scan_coverage.excluded_dirs 每项必须是字符串")
        if cov["files_read"] + cov["files_failed"] != cov["files_found"]:
            errs.append("scan_coverage: files_read + files_failed 必须等于 files_found")
        if cov["files_failed"] != len(cov["unreadable_files"]):
            errs.append("scan_coverage: files_failed 必须等于 unreadable_files 的条数")
        for i, item in enumerate(cov["unreadable_files"]):
            w = "scan_coverage.unreadable_files[%d]" % i
            if not isinstance(item, dict):
                errs.append("%s: 应为 {file, reason} 对象" % w)
                continue
            if not _check_fields(item, {"file": str, "reason": str}, w, errs):
                continue
            why = path_problem(item["file"])
            if why:
                errs.append("%s: [P1] file %s" % (w, why))
            if not item["reason"].strip():
                errs.append("%s: reason 不得为空" % w)
        if cov["coverage_complete"] != (cov["files_failed"] == 0 and cov["grep_errors"] == 0):
            errs.append("scan_coverage: coverage_complete 必须与 files_failed、grep_errors 一致")
        if not cov["coverage_complete"] and status == "completed":
            errs.append("scan_coverage: 覆盖不完整时 execution_status 不得为 completed")

    findings = report["findings"]
    seen = set()
    for i, f in enumerate(findings):
        check_finding(f, i, executed, root, errs)
        if isinstance(f, dict) and isinstance(f.get("finding_id"), str):
            if f["finding_id"] in seen:
                errs.append("finding_id 重复：%s" % f["finding_id"])
            seen.add(f["finding_id"])

    summ = report["summary"]
    expect = compute_summary(findings)
    for key in SUMMARY_FIELDS:
        if not _is(summ.get(key), int):
            errs.append("summary.%s 缺失或类型错误" % key)
        elif summ[key] < 0:
            errs.append("summary.%s 不得为负数" % key)
        elif summ[key] != expect[key]:
            errs.append("summary.%s=%s 与 findings 实际计数 %s 不一致" % (key, summ[key], expect[key]))
    for key in summ:
        if key not in SUMMARY_FIELDS:
            errs.append("summary: 不允许的额外字段 %s" % key)

    r2_confirmed = set(f["finding_id"] for f in findings
                       if isinstance(f, dict) and f.get("rule_id") == R2 and f.get("verdict") == "confirmed")
    covered = set()
    for i, loc in enumerate(report["cacheline_locations"]):
        where = "cacheline_locations[%d]" % i
        if not isinstance(loc, dict) or not _check_fields(loc, LOCATION_FIELDS, where, errs):
            continue
        if loc["finding_id"] not in r2_confirmed:
            errs.append("%s: finding_id 必须指向一条 R2 confirmed 结果" % where)
        covered.add(loc["finding_id"])
        if loc["current_usage"] not in USAGE:
            errs.append("%s: current_usage 非法" % where)
        if loc["usage_form"] not in USAGE_FORM:
            errs.append("%s: usage_form 非法" % where)
        if loc["line"] < 1:
            errs.append("%s: line 必须 >= 1" % where)
        why = path_problem(loc["file"])
        if why:
            errs.append("%s: [P1] file %s" % (where, why))
        elif not resolve_within(root, loc["file"]):
            errs.append("%s: [P1] file 规范化后不在 PROJECT_ROOT 内" % where)
        if report["l3_128b_requested"]:
            for key in ("evaluate_reason", "impact_scope", "suggested_direction"):
                if not loc[key].strip():
                    errs.append("%s: 用户提出 L3/128B 需求时 %s 不得为空" % (where, key))
    for fid in sorted(r2_confirmed - covered):
        errs.append("R2 confirmed 结果 %s 在 cacheline_locations 中没有任何位置" % fid)
    return errs


def load(path):
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)


def save(path, report):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(report, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    os.replace(tmp, path)


def commit(args, report, changes, expect_rule=None, expect_plan=None):
    target = None
    for f in report.get("findings", []):
        if isinstance(f, dict) and f.get("finding_id") == args.id:
            target = f
    if target is None:
        print("NOT_FOUND: %s" % args.id)
        return 1
    if expect_rule and target.get("rule_id") != expect_rule:
        print("REJECTED: %s 的 rule_id 为 %s，不适用本命令" % (args.id, target.get("rule_id")))
        return 1
    if expect_plan and target.get("fix_plan") != expect_plan:
        print("REJECTED: %s 的 fix_plan 为 %s，不适用本命令" % (args.id, target.get("fix_plan")))
        return 1
    target.update(changes)
    report["summary"] = compute_summary(report["findings"])
    errs = check(report)
    if errs:
        print("REJECTED: 更新后不满足约束，未写入")
        for e in errs:
            print("  - " + e)
        return 1
    save(args.report, report)
    print("UPDATED: %s" % args.id)
    return 0


def cmd_check(args):
    try:
        report = load(args.report)
    except (OSError, ValueError) as exc:
        print("UNREADABLE: %s" % exc)
        return 2
    errs = check(report)
    if errs:
        print("INVALID: %d 处违规" % len(errs))
        for e in errs:
            print("  - " + e)
        return 1
    print("OK: findings=%d" % len(report["findings"]))
    return 0


def cmd_set(args):
    try:
        report = load(args.report)
    except (OSError, ValueError) as exc:
        print("UNREADABLE: %s" % exc)
        return 2
    changes = {}
    if args.modification_status:
        changes["modification_status"] = args.modification_status
        if args.modification_status != "applied":
            changes["modified_files"] = []
    if args.modified_file:
        changes["modified_files"] = list(args.modified_file)
    if args.note is not None:
        changes["modification_note"] = args.note
    if args.rescan_status:
        changes["rescan_status"] = args.rescan_status
    if args.target_run_status:
        changes["target_run_status"] = args.target_run_status
    if args.platform_evidence is not None:
        changes["platform_evidence"] = args.platform_evidence
    if not changes:
        print("REJECTED: 没有要修改的内容")
        return 1
    for f in report.get("findings", []):
        if isinstance(f, dict) and f.get("finding_id") == args.id:
            if f.get("needs_user_confirmation") and changes.get("modification_status") == "applied" \
                    and f.get("confirmation_status") != "approved":
                print("REJECTED: %s 需要用户确认，未批准前不得标记为已修改" % args.id)
                return 1
            if f.get("rule_id") == R2 and changes.get("modification_status") not in (None, "not_applicable"):
                print("REJECTED: %s 属于 CacheLine 规则，不修改源码" % args.id)
                return 1
    return commit(args, report, changes)


def cmd_approve(args):
    try:
        report = load(args.report)
    except (OSError, ValueError) as exc:
        print("UNREADABLE: %s" % exc)
        return 2
    for f in report.get("findings", []):
        if isinstance(f, dict) and f.get("finding_id") == args.id:
            if f.get("confirmation_status") != "pending":
                print("REJECTED: %s 当前确认状态为 %s，只有 pending 可以批准"
                      % (args.id, f.get("confirmation_status")))
                return 1
    changes = {
        "confirmation_status": "approved",
        "change_authorization": "user_approved",
        "modification_status": "not_started",
        "modification_note": args.note or "用户已批准，执行前需重新核对源码",
    }
    return commit(args, report, changes, expect_plan="r3_plan_b")


def cmd_reject(args):
    try:
        report = load(args.report)
    except (OSError, ValueError) as exc:
        print("UNREADABLE: %s" % exc)
        return 2
    for f in report.get("findings", []):
        if isinstance(f, dict) and f.get("finding_id") == args.id:
            if f.get("confirmation_status") != "pending":
                print("REJECTED: %s 当前确认状态为 %s，只有 pending 可以拒绝"
                      % (args.id, f.get("confirmation_status")))
                return 1
    changes = {
        "confirmation_status": "rejected",
        "change_authorization": "none",
        "modification_status": "skipped",
        "modification_note": args.note or "用户拒绝，源码保持不变",
    }
    return commit(args, report, changes, expect_plan="r3_plan_b")


def cmd_summary(args):
    if not os.path.isfile(args.report):
        print("execution_status=not_executed")
        print("note=未找到 Affinity Analyze 报告：专项未执行或未产生报告，不得解释为零问题")
        return 3
    try:
        report = load(args.report)
    except (OSError, ValueError) as exc:
        print("execution_status=unknown")
        print("note=报告不可读（%s），不得解释为零问题" % exc)
        return 2
    errs = check(report)
    if errs:
        print("execution_status=invalid")
        print("report_valid=no(%d 处违规)" % len(errs))
        print("note=报告未通过校验，内容不可作为专项结果使用；先修正报告再取摘要")
        return 1
    findings = [f for f in report.get("findings", []) if isinstance(f, dict)]
    print("execution_status=%s" % report.get("execution_status"))
    print("report_valid=yes")
    print("rules_failed=%s" % ",".join(map(str, report.get("rules_failed", []))))
    if report.get("error"):
        print("error=%s" % report["error"])
    cov = report.get("scan_coverage", {})
    print("coverage files_found=%s files_read=%s files_failed=%s grep_errors=%s complete=%s" % (
        cov.get("files_found"), cov.get("files_read"), cov.get("files_failed"),
        cov.get("grep_errors"), cov.get("coverage_complete")))
    for rule in RULES:
        mine = [f for f in findings if f.get("rule_id") == rule]
        line = ["%s=%d" % (v, sum(1 for f in mine if f.get("verdict") == v)) for v in VERDICTS]
        line += ["%s=%d" % (m, sum(1 for f in mine if f.get("modification_status") == m))
                 for m in ("applied", "failed", "deferred", "skipped", "not_started")]
        print("%s: %s" % (rule, " ".join(line)))
    print("cacheline_locations=%d" % len(report.get("cacheline_locations", [])))
    print("l3_128b_requested=%s" % report.get("l3_128b_requested"))
    for f in findings:
        if f.get("confirmation_status") == "pending":
            print("PENDING_USER_CONFIRMATION %s %s:%s %s" % (
                f.get("finding_id"), f.get("file"), f.get("line"), f.get("fix_plan")))
        if f.get("modification_status") == "applied":
            print("APPLIED %s %s rescan=%s target_run=%s" % (
                f.get("finding_id"), ",".join(f.get("modified_files", [])),
                f.get("rescan_status"), f.get("target_run_status")))
        if f.get("modification_status") in ("failed", "skipped"):
            print("%s %s %s" % (f.get("modification_status").upper(), f.get("finding_id"),
                                f.get("modification_note")))
        if f.get("verdict") == "suspect":
            print("SUSPECT %s %s:%s 缺失证据: %s" % (
                f.get("finding_id"), f.get("file"), f.get("line"), f.get("missing_evidence")))
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description="Affinity Analyze 报告工具")
    sub = parser.add_subparsers(dest="cmd")
    p = sub.add_parser("check")
    p.add_argument("report")
    p = sub.add_parser("set")
    p.add_argument("report")
    p.add_argument("--id", required=True)
    p.add_argument("--modification-status", choices=MOD)
    p.add_argument("--modified-file", action="append")
    p.add_argument("--note")
    p.add_argument("--rescan-status", choices=CHECK4)
    p.add_argument("--target-run-status", choices=CHECK4)
    p.add_argument("--platform-evidence")
    for name, helptext in (("approve", "用户批准方案 B"), ("reject", "用户拒绝方案 B")):
        p = sub.add_parser(name, help=helptext)
        p.add_argument("report")
        p.add_argument("--id", required=True)
        p.add_argument("--note")
    p = sub.add_parser("summary")
    p.add_argument("report")
    args = parser.parse_args(argv)
    if args.cmd == "check":
        return cmd_check(args)
    if args.cmd == "set":
        return cmd_set(args)
    if args.cmd == "approve":
        return cmd_approve(args)
    if args.cmd == "reject":
        return cmd_reject(args)
    if args.cmd == "summary":
        return cmd_summary(args)
    parser.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
