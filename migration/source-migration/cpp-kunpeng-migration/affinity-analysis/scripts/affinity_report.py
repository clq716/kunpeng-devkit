#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Affinity Analyze 报告校验、状态回写、批准/拒绝、Markdown 渲染与摘要工具。

无第三方依赖，兼容 Python 3.7+。所有约束与 assets/affinity-report-schema.json 逐条对应：
Schema 能表达的写在 Schema 里，路径逃逸、汇总计数、交叉引用、覆盖一致性在这里校验。
两者对同一输入必须给出相同结论。

报告版本：1.2 为历史报告，带旧调优开关 l3_128b_requested 和逐项评估字段，继续可读、可校验，
旧开关不再触发评估表；1.3 为当前版本，带目标机缓存行实测 target_cache，位置记录源码写死的
字节数 assumed_size。CacheLine 位置清单的展示判断见 cacheline_view()，报告第四节和 summary 共用。

子命令：
  check   <report.json> [--md <report.md>] [--no-md-check]
                             校验；0 合规，1 有违规或 MD 与 JSON 不一致，2 文件不可读/非 JSON。
                             同目录存在同名 .md 时同时核对两份报告，--no-md-check 只校验 JSON
  md      <report.json> [-o <report.md>] [--check]
                             从合法 JSON 渲染同目录同名 Markdown；--check 只读核对，不写入
  set     <report.json> --id ...        修改执行结果回写（modified / failed / skipped / 复扫 / 目标机）
  approve <report.json> --id ...        用户批准方案 B：confirmation_status=approved，modification_status=not_started
  reject  <report.json> --id ...        用户拒绝方案 B：confirmation_status=rejected，modification_status=skipped
  summary <report.json>                 摘要；报告不是合法 JSON 或无此文件时返回非 0，报告违规时返回 1

set / approve / reject 写入成功后，同目录已有同名 .md 时自动重新渲染，--no-md-sync 关闭。
"""
import argparse
import datetime
import json
import os
import re
import sys

SCHEMA_VERSIONS = ("1.2", "1.3")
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
    "scan_coverage": dict, "summary": dict,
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
    "usage_form": str, "related_refs": list,
}
# 两个版本各自的字段：1.2 带旧调优开关和逐项评估字段；1.3 带目标机实测和源码写死的字节数。
TOP_FIELDS_BY_VERSION = {
    "1.2": dict(TOP_FIELDS, l3_128b_requested=bool),
    "1.3": dict(TOP_FIELDS, target_cache=dict),
}
LOCATION_FIELDS_BY_VERSION = {
    "1.2": dict(LOCATION_FIELDS, evaluate_reason=str, impact_scope=str, suggested_direction=str),
    "1.3": dict(LOCATION_FIELDS, assumed_size=int),
}
TARGET_CACHE_FIELDS = {
    "status": str, "source": str, "collected_at": str,
    "levels": list, "missing_levels": list, "raw": str,
}
CACHE_LEVEL_FIELDS = {"level": int, "type": str, "line_size": int}
CACHE_STATUS = ("collected", "partial", "unavailable")
CACHE_SOURCE = ("sysfs", "none")
CACHE_TYPES = ("Data", "Unified")
CACHE_LEVELS = (1, 2, 3)
# 源码写死、需要与目标机实测比较的缓存行大小
SOURCE_CACHELINE = 64
# 清单展示关注的目标机缓存行大小：任一级实测恰好为 128B 才满足机器侧条件
CACHELINE_WIDE = 128

DRIVE = re.compile(r"^[A-Za-z]:")
SCHEME = re.compile(r"^[A-Za-z][A-Za-z0-9+.\-]*://")

RULE_TITLES = {
    R1: "PORT-PAGESIZE-001 页大小硬编码",
    R2: "PORT-CACHELINE-004 CacheLine 大小硬编码",
    R3: "PORT-PACKED-005 packed 结构体与原子操作混用",
}
MOD_ZH = {
    "not_applicable": "不适用", "not_started": "未开始", "deferred": "待用户确认",
    "applied": "已修改", "failed": "修改失败", "skipped": "已跳过",
}
CHECK4_ZH = {"not_applicable": "不适用", "not_run": "未执行", "passed": "通过", "failed": "未通过"}
USAGE_FORM_ZH = {"compile_time": "编译期", "runtime": "运行期"}
# 中英文状态互查：渲染用中文，核对时把人读报告里的单元格还原成状态值。
MOD_ALIAS = dict((v, k) for k, v in MOD_ZH.items())
MOD_ALIAS.update((k, k) for k in MOD)
CHECK4_ALIAS = dict((v, k) for k, v in CHECK4_ZH.items())
CHECK4_ALIAS.update((k, k) for k in CHECK4)
FINDING_ID_RE = re.compile(r"^AA-R[123]-[0-9]{3,}$")
R2_ID_RE = re.compile(r"^AA-R2-[0-9]{3,}$")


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


def check_target_cache(tc, where, errs):
    """校验目标机缓存行实测：字段、取值，以及状态、已读层级和缺层集合是否一致。"""
    if not _check_fields(tc, TARGET_CACHE_FIELDS, where, errs):
        return
    if tc["status"] not in CACHE_STATUS:
        errs.append("%s: status 非法" % where)
    if tc["source"] not in CACHE_SOURCE:
        errs.append("%s: source 非法" % where)
    if not _is_iso8601(tc["collected_at"]):
        errs.append("%s: collected_at 必须是非空 ISO 8601 日期时间" % where)
    read = set()
    for i, level in enumerate(tc["levels"]):
        w = "%s.levels[%d]" % (where, i)
        if not isinstance(level, dict) or not _check_fields(level, CACHE_LEVEL_FIELDS, w, errs):
            continue
        if level["level"] not in CACHE_LEVELS:
            errs.append("%s: level 应为 1、2、3 之一" % w)
        if level["type"] not in CACHE_TYPES:
            errs.append("%s: type 应为 Data 或 Unified" % w)
        if level["line_size"] < 1:
            errs.append("%s: line_size 必须 >= 1" % w)
        if level["level"] in read:
            errs.append("%s: 层级 %s 重复" % (w, level["level"]))
        read.add(level["level"])
    expect_missing = [n for n in CACHE_LEVELS if n not in read]
    if all(_is(n, int) and n in CACHE_LEVELS for n in tc["missing_levels"]):
        if sorted(tc["missing_levels"]) != expect_missing:
            errs.append("%s: 已读层级为 %s 时 missing_levels 应为 %s"
                        % (where, sorted(read), expect_missing))
    else:
        errs.append("%s: missing_levels 只能包含 1、2、3" % where)
    expect_status = "unavailable" if not read else "partial" if expect_missing else "collected"
    if tc["status"] != expect_status:
        errs.append("%s: 已读层级为 %s 时 status 应为 %s" % (where, sorted(read), expect_status))
    if read and not tc["raw"].strip():
        errs.append("%s: levels 非空时 raw 不得为空" % where)


def check(report):
    errs = []
    if not isinstance(report, dict):
        return ["顶层应为 JSON 对象"]
    version = report.get("schema_version")
    if not _check_fields(report, TOP_FIELDS_BY_VERSION.get(version, TOP_FIELDS), "顶层", errs):
        return errs
    if version not in SCHEMA_VERSIONS:
        errs.append("schema_version 应为 1.2 或 1.3")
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

    # 目标机缓存行实测（1.3）
    if "target_cache" in report:
        check_target_cache(report["target_cache"], "target_cache", errs)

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
    location_fields = LOCATION_FIELDS_BY_VERSION.get(version, LOCATION_FIELDS)
    for i, loc in enumerate(report["cacheline_locations"]):
        where = "cacheline_locations[%d]" % i
        if not isinstance(loc, dict) or not _check_fields(loc, location_fields, where, errs):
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
        # 1.2 历史报告的原有约束：旧调优开关打开时逐项评估字段不得为空
        if version == "1.2" and report["l3_128b_requested"]:
            for key in ("evaluate_reason", "impact_scope", "suggested_direction"):
                if not loc[key].strip():
                    errs.append("%s: 用户提出 L3/128B 需求时 %s 不得为空" % (where, key))
        if "assumed_size" in loc and loc["assumed_size"] < 1:
            errs.append("%s: assumed_size 必须 >= 1" % where)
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


def save_text(path, text):
    """以 LF 行尾原子写入文本文件（人读 Markdown）。"""
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)
    os.replace(tmp, path)


def default_md_path(report_path):
    """JSON 报告同目录同名的 .md 路径。"""
    if report_path.lower().endswith(".json"):
        return report_path[:-5] + ".md"
    return report_path + ".md"


def _md_cell(value):
    """转义表格单元格里的换行和竖线，保证渲染后列数不错位。"""
    text = str(value if value is not None else "").strip()
    if not text:
        return "无"
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\n", "<br>")
    return text.replace("|", "\\|")


def _fmt_locations(locs):
    if not locs:
        return "无"
    return ", ".join("%s:%s" % (x["file"], x["line"]) for x in locs)


def _r1_handling(f):
    if f["fix_plan"] == "r1_runtime_pagesize" and f["auto_modifiable"]:
        return "自动修改"
    return "仅建议：%s" % (f["modification_note"] or f["reason"])


def _r3_handling(f):
    if f["fix_plan"] == "r3_plan_a" and f["auto_modifiable"]:
        return "方案 A 自动修改"
    if f["fix_plan"] == "r3_plan_b":
        conf_map = {
            "pending": "方案 B 待用户确认",
            "approved": "方案 B 用户已批准",
            "rejected": "方案 B 用户已拒绝",
        }
        return conf_map.get(f["confirmation_status"], "方案 B 待用户确认")
    return "仅建议：%s" % (f["modification_note"] or f["reason"])


def _append_table(lines, headers, rows, empty_text="无"):
    """追加 Markdown 表格；没有数据行时保留表头，在表下写 empty_text。"""
    lines.append("| " + " | ".join(headers) + " |")
    lines.append("|" + "|".join(["------" for _ in headers]) + "|")
    if rows:
        for row in rows:
            lines.append("| " + " | ".join(_md_cell(c) for c in row) + " |")
    else:
        lines.append("")
        lines.append(empty_text)


def _levels_text(levels):
    """把实测层级写成“L1=64B，L2=64B”。"""
    return "，".join("L%d=%dB" % (x["level"], x["line_size"]) for x in levels)


def cacheline_view(report):
    """CacheLine 位置清单的展示判断，报告第四节和 summary 输出共用。

    返回的 dict 有五个键：
      state       difference     目标机任一级实测恰好为 128B（其余层缺数据也算），展示固定 64B 位置清单
                  no_difference  目标机三级查全且均为 64B，不展示清单
                  incomplete     其余情形：层级不全，或查全但既无 128B 也非全 64B
      hits        源码按固定 64B 当作缓存行使用的位置
      fixed64     其中确认固定 64B 的位置数；1.2 历史报告的位置没有记录字节数，
                  有位置时为 None（数量未知，不确认任何命中，也不出清单）
      notes       第四节顶部的说明行
      finding_ids difference 状态下在第二节、第七节列出的 R2 结果编号，其余状态为空集
    """
    findings = report["findings"]
    locations = report["cacheline_locations"]
    if report.get("schema_version") == "1.3":
        hits = [loc for loc in locations if loc.get("assumed_size") == SOURCE_CACHELINE]
        fixed64 = len(hits)
    else:
        hits = []
        fixed64 = None if locations else 0
    tc = report.get("target_cache")
    sizes = [level["line_size"] for level in tc["levels"]] if tc else []
    if any(size == CACHELINE_WIDE for size in sizes):
        state = "difference"
    elif len(sizes) == len(CACHE_LEVELS) and all(size == SOURCE_CACHELINE for size in sizes):
        state = "no_difference"
    else:
        state = "incomplete"

    notes = []
    if state == "difference":
        notes.append("目标机缓存行：%s（%s 实测）" % (_levels_text(tc["levels"]), tc["collected_at"]))
        if hits:
            wide = {}
            for level in tc["levels"]:
                if level["line_size"] == CACHELINE_WIDE:
                    wide.setdefault(level["line_size"], []).append("L%d" % level["level"])
            where = "，".join("%s 缓存行大小为 %dB" % ("、".join(names), size)
                             for size, names in sorted(wide.items()))
            notes.append("目标机 %s，以下位置按固定 64B 作为缓存行大小使用。迁移保留原值，后续可结合实际负载判断是否需要调优。"
                         % where)
    elif state == "no_difference":
        notes.append("目标机 L1、L2、L3 缓存行均为 64B，本次不展示固定 64B 差异清单")
    else:
        missing = tc["missing_levels"] if tc else list(CACHE_LEVELS)
        if sizes and missing:
            notes.append("目标机缓存行：%s；%s 未取得" % (
                _levels_text(tc["levels"]), "、".join("L%d" % n for n in missing)))
        elif sizes:
            # 查全但既无 128B 也非全 64B：不出清单，只写实测值
            notes.append("目标机缓存行：%s，本次不展示固定 64B 差异清单" % _levels_text(tc["levels"]))
        else:
            notes.append("目标机缓存行：未取得实测数据")
        if missing and (hits or fixed64 is None):
            notes.append("目标机缓存行信息不完整，暂不能判断是否存在差异。")

    hit_ids = set(loc["finding_id"] for loc in hits)
    finding_ids = set()
    if state == "difference":
        for f in findings:
            if f["rule_id"] == R2 and f["verdict"] == "confirmed" and f["finding_id"] in hit_ids:
                finding_ids.add(f["finding_id"])
    return {"state": state, "hits": hits, "fixed64": fixed64, "notes": notes, "finding_ids": finding_ids}


def _location_rows(hits):
    return [[loc["finding_id"], "%s:%d" % (loc["file"], loc["line"]), loc["symbol"],
             loc["current_usage"], USAGE_FORM_ZH.get(loc["usage_form"], loc["usage_form"]),
             ", ".join(loc["related_refs"]) if loc["related_refs"] else "无"] for loc in hits]


def _r2_confirmed_cell(report, count):
    """摘要表 R2 行的“确认问题”单元格：前导数字必须是计数，注记按 cacheline_view 的展示状态填写。

    MD 一致性校验以本函数的返回值比对该单元格，注记被手改时会被检出。
    """
    view = cacheline_view(report)
    if not count:
        return "0"
    if view["state"] == "no_difference":
        return "%d（目标机三级缓存行均为 64B，本次不展示差异清单）" % count
    if view["state"] == "incomplete":
        tc = report.get("target_cache") or {}
        if tc.get("levels") and not tc.get("missing_levels"):
            return "%d（目标机缓存行无 128B 层级，本次不展示差异清单）" % count
        return "%d（目标机缓存行信息不完整，暂不展开）" % count
    return str(count)


def render_md(report):
    """按 assets/affinity-report-template.md 把合法 JSON 确定性渲染成 Markdown 全文。"""
    cov = report["scan_coverage"]
    findings = report["findings"]
    failed_rules = report["rules_failed"]
    view = cacheline_view(report)
    if failed_rules:
        failed_text = ", ".join(failed_rules)
        if report["error"].strip():
            failed_text += "（%s）" % report["error"].strip()
    elif report["error"].strip():
        failed_text = report["error"].strip()
    else:
        failed_text = "无"

    excl_text = ", ".join(cov["excluded_dirs"]) if cov["excluded_dirs"] else "无"
    if cov["unreadable_files"]:
        unread_text = "; ".join("%s（%s）" % (x["file"], x["reason"]) for x in cov["unreadable_files"])
    else:
        unread_text = "无"
    cov_word = "完整" if cov["coverage_complete"] else "不完整"

    lines = [
        "# Affinity Analyze 分析报告",
        "",
        "> 项目：%s" % report["project_root"],
        "> 生成时间：%s" % report["generated_at"],
        "> 执行状态：%s" % report["execution_status"],
        "> 未完成的专项：%s" % failed_text,
        "> 扫描范围：发现 %d 个源文件，成功读取 %d 个，无法读取 %d 个；搜索错误 %d 条；覆盖%s；排除目录：%s；无法读取的文件：%s"
        % (cov["files_found"], cov["files_read"], cov["files_failed"], cov["grep_errors"],
           cov_word, excl_text, unread_text),
    ]
    if not cov["coverage_complete"]:
        lines.append("> 覆盖不完整说明：存在不可读文件或搜索错误，受影响的专项只能给出部分结论，已在\"未完成的专项\"中列出。")
    lines.extend([
        ">",
        "> 本报告由 `affinity_report.py md` 从报告 JSON 自动渲染，与 JSON 保持一致。标注\"需目标机确认\"的后果在取得实测前尚未在目标机上验证。",
        "",
        "---",
        "",
        "## 一、摘要",
        "",
    ])

    summary_rows = []
    for rule in RULES:
        mine = [f for f in findings if f["rule_id"] == rule]
        c_cnt = sum(1 for f in mine if f["verdict"] == "confirmed")
        s_cnt = sum(1 for f in mine if f["verdict"] == "suspect")
        e_cnt = sum(1 for f in mine if f["verdict"] == "excluded")
        a_cnt = sum(1 for f in mine if f["auto_modifiable"])
        p_cnt = sum(1 for f in mine if f["confirmation_status"] == "pending")
        confirmed_cell = _r2_confirmed_cell(report, c_cnt) if rule == R2 else str(c_cnt)
        auto_cell = "0（不修改源码）" if rule == R2 else str(a_cnt)
        summary_rows.append([RULE_TITLES[rule], confirmed_cell, str(s_cnt), str(e_cnt), auto_cell, str(p_cnt)])
    _append_table(lines, ["规则", "确认问题", "疑似待确认", "已排除", "可自动修改", "待用户确认"], summary_rows)

    lines.extend([
        "",
        "---",
        "",
        "## 二、确认问题",
        "",
        "> 每条的\"影响位置\"列出跟着这条结论需要关注的源码位置（定义点、使用点、封装实现），与报告 JSON 的 `impact_locations` 一致。4.2.7 判断重叠、4.2.8 确定改动范围都以它为依据。",
        "",
        "### %s" % RULE_TITLES[R1],
        "",
    ])
    r1_conf = [f for f in findings if f["rule_id"] == R1 and f["verdict"] == "confirmed"]
    _append_table(
        lines,
        ["编号", "位置", "常量", "影响位置", "证据", "建议", "处理方式"],
        [[f["finding_id"], "%s:%d" % (f["file"], f["line"]), f["symbol"],
          _fmt_locations(f["impact_locations"]), f["evidence"], f["suggested_action"],
          _r1_handling(f)] for f in r1_conf],
    )

    lines.extend(["", "### %s" % RULE_TITLES[R2], ""])
    # R2 只在展示固定 64B 位置清单时列出所属结果，其余状态不逐条列出
    r2_conf = [f for f in findings if f["finding_id"] in view["finding_ids"]]
    _append_table(
        lines,
        ["编号", "位置", "常量", "影响位置", "证据", "提示", "处理方式"],
        [[f["finding_id"], "%s:%d" % (f["file"], f["line"]), f["symbol"],
          _fmt_locations(f["impact_locations"]), f["evidence"], f["suggested_action"],
          "保持原值，不修改；使用位置见第四节"] for f in r2_conf],
    )

    lines.extend(["", "### %s" % RULE_TITLES[R3], ""])
    r3_conf = [f for f in findings if f["rule_id"] == R3 and f["verdict"] == "confirmed"]
    _append_table(
        lines,
        ["编号", "位置", "结构体.成员", "影响位置", "证据", "后果（需目标机确认）", "建议", "处理方式"],
        [[f["finding_id"], "%s:%d" % (f["file"], f["line"]), f["symbol"],
          _fmt_locations(f["impact_locations"]), f["evidence"],
          "可能产生对齐异常，进程可能收到 SIGBUS", f["suggested_action"],
          _r3_handling(f)] for f in r3_conf],
    )

    lines.extend([
        "",
        "---",
        "",
        "## 三、需用户确认的结构性修改",
        "",
        "> 以下条目采用方案 B（线格式结构与运行时结构分离），迁移过程中未经批准不会修改相关源码。需要执行时请明确回复要批准的编号。",
        "",
    ])
    plan_b = [f for f in findings if f["fix_plan"] == "r3_plan_b" or f["needs_user_confirmation"]]
    _append_table(
        lines,
        ["编号", "位置", "结构体.成员", "拆分建议", "影响范围"],
        [[f["finding_id"], "%s:%d" % (f["file"], f["line"]), f["symbol"],
          f["suggested_action"], _fmt_locations(f["impact_locations"])] for f in plan_b],
    )

    # 第四节：difference 展开固定 64B 位置清单，没有固定 64B 位置时（fixed64 为 0）写“未发现”；
    # no_difference 以及 fixed64 为 None（1.2 历史报告未逐条记录字节数）时不渲染表格，只留说明行
    lines.extend(["", "---", "", "## 四、CacheLine 位置清单（PORT-CACHELINE-004）", ""])
    lines.extend("> %s" % note for note in view["notes"])
    if view["state"] == "difference" or view["fixed64"] == 0:
        if view["state"] != "no_difference":
            lines.append("")
            _append_table(lines, ["所属编号", "位置", "涉及对象", "用途", "形态", "关联位置"],
                          _location_rows(view["hits"]), empty_text="未发现")

    lines.extend(["", "---", "", "## 五、疑似待确认", ""])
    suspects = [f for f in findings if f["verdict"] == "suspect"]
    _append_table(
        lines,
        ["编号", "规则", "位置", "现象", "缺少的证据"],
        [[f["finding_id"], f["rule_id"], "%s:%d" % (f["file"], f["line"]),
          f["reason"], f["missing_evidence"]] for f in suspects],
    )

    lines.extend(["", "---", "", "## 六、已排除", ""])
    excluded = [f for f in findings if f["verdict"] == "excluded"]
    _append_table(
        lines,
        ["编号", "规则", "位置", "排除理由"],
        [[f["finding_id"], f["rule_id"], "%s:%d" % (f["file"], f["line"]), f["reason"]] for f in excluded],
    )

    lines.extend([
        "",
        "---",
        "",
        "## 七、修改与验证状态",
        "",
        "> 只列结论为\"确认\"的条目。本节与报告 JSON 的最新状态保持同步；分析阶段有修改方案的条目为\"未开始\"或\"待用户确认\"，其余为\"不适用\"。",
        "",
    ])
    confirmed = [f for f in findings if f["verdict"] == "confirmed"
                 and (f["rule_id"] != R2 or f["finding_id"] in view["finding_ids"])]
    _append_table(
        lines,
        ["编号", "修改状态", "修改的文件", "说明", "复扫", "目标机运行"],
        [[f["finding_id"], MOD_ZH[f["modification_status"]],
          ", ".join(f["modified_files"]) if f["modified_files"] else "无",
          f["modification_note"] or "无",
          CHECK4_ZH[f["rescan_status"]], CHECK4_ZH[f["target_run_status"]]] for f in confirmed],
    )
    lines.append("")
    return "\n".join(lines)


def _split_md_row(line):
    """按未转义的竖线拆分表格行，并还原单元格里的字面竖线。"""
    s = line.strip()
    if not s.startswith("|"):
        return None
    if s.endswith("|") and not s.endswith("\\|"):
        s = s[1:-1]
    else:
        s = s[1:]
    parts = re.split(r"(?<!\\)\|", s)
    return [p.strip().replace("\\|", "|") for p in parts]


def _is_sep_row(cells):
    return bool(cells) and all(re.match(r"^:?-{2,}:?$", c.replace(" ", "")) for c in cells)


def _extract_sections(md_text):
    """按二级标题切分 Markdown，标题之前的内容归入 __header__。"""
    sections = {"__header__": []}
    cur = "__header__"
    for raw in md_text.splitlines():
        m = re.match(r"^##\s+(.+?)\s*$", raw)
        if m:
            cur = m.group(1).strip()
            sections.setdefault(cur, [])
        else:
            sections[cur].append(raw)
    return sections


def _parse_tables(lines):
    """取出章节内的全部表格数据行，跳过表头分隔行。"""
    rows = []
    for raw in lines:
        cells = _split_md_row(raw)
        if cells is None or _is_sep_row(cells):
            continue
        rows.append(cells)
    return rows


def _leading_int(cell):
    """读取单元格前导整数，兼容“0（不修改源码）”这类带注记的写法。"""
    m = re.match(r"^(\d+)", cell.strip())
    return int(m.group(1)) if m else None


def _norm_files_cell(cell):
    cleaned = cell.replace("`", "").strip()
    if cleaned in ("", "无", "-", "none", "None", "N/A"):
        return set()
    parts = re.split(r"(?:<br>|[,，;；])+", cleaned)
    return set(p.strip() for p in parts if p.strip() and p.strip() not in ("无", "-"))


def _find_section(sections, *needles):
    for title, content in sections.items():
        if any(n in title for n in needles):
            return content
    return None


def _row_id(cells):
    return cells[0].replace("`", "").strip() if cells else ""


def check_md_consistency(report, md_text):
    """核对人读 Markdown 与 JSON 是否一致：执行状态、摘要计数、第二节和第七节的条目、
    第三节待用户确认编号、第四节的说明行和 CacheLine 位置清单。"""
    errs = []
    sections = _extract_sections(md_text)
    view = cacheline_view(report)

    # 1. 执行状态
    header_text = "\n".join(sections.get("__header__", []))
    m_status = re.search(r"执行状态[：:]\s*([A-Za-z_]+)", header_text)
    if not m_status:
        errs.append("MD 头部缺少“执行状态”行")
    elif m_status.group(1) != report["execution_status"]:
        errs.append("执行状态不一致：MD=%s JSON=%s" % (m_status.group(1), report["execution_status"]))

    # 2. 第一节摘要计数
    sec1_lines = _find_section(sections, "一、摘要", "摘要")
    if sec1_lines is None:
        errs.append("MD 缺少“## 一、摘要”节")
    else:
        rows = _parse_tables(sec1_lines)
        rule_rows = {}
        for r in rows:
            if len(r) < 6:
                continue
            for rule in RULES:
                if rule in r[0]:
                    rule_rows[rule] = r
        for rule in RULES:
            if rule not in rule_rows:
                errs.append("MD 摘要表缺少规则 %s" % rule)
                continue
            r = rule_rows[rule]
            mine = [f for f in report["findings"] if f["rule_id"] == rule]
            expect = [
                ("确认问题", sum(1 for f in mine if f["verdict"] == "confirmed")),
                ("疑似待确认", sum(1 for f in mine if f["verdict"] == "suspect")),
                ("已排除", sum(1 for f in mine if f["verdict"] == "excluded")),
                ("可自动修改", sum(1 for f in mine if f["auto_modifiable"])),
                ("待用户确认", sum(1 for f in mine if f["confirmation_status"] == "pending")),
            ]
            for idx, (label, want) in enumerate(expect, start=1):
                got = _leading_int(r[idx])
                if got != want:
                    errs.append("MD 摘要 %s.%s 不一致：MD=%s JSON=%d" % (rule, label, r[idx], want))
            # R2 的“确认问题”单元格带展示注记，注记文字也要与 JSON 一致
            if rule == R2 and r[1].replace("`", "").strip() != _r2_confirmed_cell(report, expect[0][1]):
                errs.append("MD 摘要 %s.确认问题 的注记与 JSON 不一致：MD=%s" % (rule, r[1]))

    # 3. 第二节列出的 R2 结果与展示判断一致
    sec2_lines = _find_section(sections, "二、确认问题", "确认问题")
    if sec2_lines is None:
        errs.append("MD 缺少“## 二、确认问题”节")
    else:
        md_ids = set(_row_id(r) for r in _parse_tables(sec2_lines) if R2_ID_RE.match(_row_id(r)))
        if md_ids != view["finding_ids"]:
            errs.append("MD 第二节列出的 R2 结果与展示判断不一致：MD=%s 应为=%s"
                        % (sorted(md_ids), sorted(view["finding_ids"])))

    # 4. 第七节修改与验证状态：R2 只核对已列出的结果
    sec7_lines = _find_section(sections, "七、修改与验证状态", "修改与验证状态")
    if sec7_lines is None:
        errs.append("MD 缺少“## 七、修改与验证状态”节")
    else:
        rows = _parse_tables(sec7_lines)
        md_rows = {}
        for r in rows:
            if not r:
                continue
            fid = _row_id(r)
            if FINDING_ID_RE.match(fid):
                if fid in md_rows:
                    errs.append("MD 第七节重复出现编号 %s" % fid)
                md_rows[fid] = r
        confirmed = dict((f["finding_id"], f) for f in report["findings"]
                         if f["verdict"] == "confirmed"
                         and (f["rule_id"] != R2 or f["finding_id"] in view["finding_ids"]))
        for fid in sorted(set(confirmed) - set(md_rows)):
            errs.append("MD 第七节缺少确认条目 %s" % fid)
        for fid in sorted(set(md_rows) - set(confirmed)):
            errs.append("MD 第七节包含非确认或不存在的条目 %s" % fid)
        for fid in sorted(set(confirmed) & set(md_rows)):
            f = confirmed[fid]
            r = md_rows[fid]
            if len(r) < 6:
                errs.append("MD 第七节 %s 列数不足（需要 6 列，实际 %d 列）" % (fid, len(r)))
                continue
            got_mod = MOD_ALIAS.get(r[1].replace("`", "").strip())
            if got_mod != f["modification_status"]:
                errs.append("%s 修改状态不一致：MD=%s JSON=%s(%s)"
                            % (fid, r[1], MOD_ZH[f["modification_status"]], f["modification_status"]))
            got_files = _norm_files_cell(r[2])
            want_files = set(f["modified_files"])
            if got_files != want_files:
                errs.append("%s 修改的文件不一致：MD=%s JSON=%s"
                            % (fid, sorted(got_files), sorted(want_files)))
            got_rescan = CHECK4_ALIAS.get(r[4].replace("`", "").strip())
            if got_rescan != f["rescan_status"]:
                errs.append("%s 复扫状态不一致：MD=%s JSON=%s(%s)"
                            % (fid, r[4], CHECK4_ZH[f["rescan_status"]], f["rescan_status"]))
            got_target = CHECK4_ALIAS.get(r[5].replace("`", "").strip())
            if got_target != f["target_run_status"]:
                errs.append("%s 目标机运行状态不一致：MD=%s JSON=%s(%s)"
                            % (fid, r[5], CHECK4_ZH[f["target_run_status"]], f["target_run_status"]))

    # 5. 第三节待用户确认条目
    pending_ids = sorted(f["finding_id"] for f in report["findings"] if f["confirmation_status"] == "pending")
    if pending_ids:
        sec3_text = "\n".join(_find_section(sections, "三、需用户确认", "需用户确认") or [])
        for fid in pending_ids:
            if fid not in sec3_text:
                errs.append("MD 第三节缺少待用户确认条目 %s" % fid)

    # 6. 第四节：说明行逐行一致；位置清单只在 difference 状态展开，且只含固定 64B 的位置
    sec4_lines = _find_section(sections, "四、CacheLine", "CacheLine 位置清单")
    if sec4_lines is None:
        errs.append("MD 缺少“## 四、CacheLine 位置清单”节")
    else:
        md_notes = [line.strip() for line in sec4_lines if line.strip().startswith(">")]
        if md_notes != ["> %s" % note for note in view["notes"]]:
            errs.append("MD 第四节说明与 JSON 不一致：MD=%s 应为=%s" % (md_notes, view["notes"]))
        md_positions = set(r[1].replace("`", "").strip() for r in _parse_tables(sec4_lines)
                           if R2_ID_RE.match(_row_id(r)))
        want_positions = set("%s:%d" % (loc["file"], loc["line"]) for loc in view["hits"]) \
            if view["state"] == "difference" else set()
        if md_positions != want_positions:
            errs.append("MD 第四节 CacheLine 位置与 JSON 不一致：MD=%s 应为=%s"
                        % (sorted(md_positions), sorted(want_positions)))
    return errs


def _read_md(path):
    with open(path, "r", encoding="utf-8") as fh:
        return fh.read()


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
    # 同目录已有同名 .md 时同步刷新，保证人读报告跟着 JSON 走
    if not getattr(args, "no_md_sync", False):
        md_path = default_md_path(args.report)
        if os.path.isfile(md_path):
            save_text(md_path, render_md(report))
            print("SYNCED_MD: %s" % md_path)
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
    # 同目录存在同名 .md（或用 --md 指定）时，同时核对两份报告；--no-md-check 只校验 JSON
    md_path = getattr(args, "md", None)
    if md_path is None and not getattr(args, "no_md_check", False):
        cand = default_md_path(args.report)
        if os.path.isfile(cand):
            md_path = cand
    if md_path is not None:
        try:
            md_text = _read_md(md_path)
        except OSError as exc:
            print("UNREADABLE_MD: %s" % exc)
            return 2
        md_errs = check_md_consistency(report, md_text)
        if md_errs:
            print("INVALID_MD: %d 处与 JSON 不一致（%s）" % (len(md_errs), md_path))
            for e in md_errs:
                print("  - " + e)
            return 1
    print("OK: findings=%d" % len(report["findings"]))
    return 0


def cmd_md(args):
    try:
        report = load(args.report)
    except (OSError, ValueError) as exc:
        print("UNREADABLE: %s" % exc)
        return 2
    errs = check(report)
    if errs:
        print("INVALID: 报告 JSON 存在 %d 处违规，拒绝渲染/比对" % len(errs))
        for e in errs:
            print("  - " + e)
        return 1
    md_path = args.output or default_md_path(args.report)
    if args.check:
        try:
            md_text = _read_md(md_path)
        except OSError as exc:
            print("UNREADABLE_MD: %s" % exc)
            return 2
        md_errs = check_md_consistency(report, md_text)
        if md_errs:
            print("MISMATCH: %d 处 MD 与 JSON 不一致（%s）" % (len(md_errs), md_path))
            for e in md_errs:
                print("  - " + e)
            return 1
        print("OK: md 与 json 一致（%s）" % md_path)
        return 0
    save_text(md_path, render_md(report))
    print("RENDERED: %s" % md_path)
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
    view = cacheline_view(report)
    print("cacheline_locations=%d" % len(report.get("cacheline_locations", [])))
    print("cacheline_fixed64=%s" % (view["fixed64"] if view["fixed64"] is not None else "unknown"))
    print("cacheline_state=%s" % view["state"])
    print("cacheline_listed=%d" % (len(view["hits"]) if view["state"] == "difference" else 0))
    print("cacheline_target=%s" % (view["notes"][0] if view["notes"] else ""))
    print("cacheline_hint=%s" % (view["notes"][1] if len(view["notes"]) > 1 else ""))
    # 阶段 6 链接的人读报告：是否存在、是否仍与 JSON 一致
    md_path = default_md_path(args.report)
    if not os.path.isfile(md_path):
        print("report_md=none")
        print("report_md_consistent=n/a")
    else:
        try:
            md_errs = check_md_consistency(report, _read_md(md_path))
        except OSError:
            md_errs = None
        print("report_md=%s" % os.path.abspath(md_path))
        print("report_md_consistent=%s" % ("unreadable" if md_errs is None else "no" if md_errs else "yes"))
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
    p.add_argument("--md", help="指定要核对一致性的人读 Markdown 报告路径")
    p.add_argument("--no-md-check", action="store_true", help="只校验 JSON，跳过同目录同名 .md 的一致性检查")
    p = sub.add_parser("md", help="从报告 JSON 生成人读 Markdown，或只校验一致性")
    p.add_argument("report")
    p.add_argument("-o", "--output", help="输出或待校验的 .md 路径（默认与 JSON 同名）")
    p.add_argument("--check", action="store_true", help="只校验现有 .md 与 JSON 是否一致，不写入")
    p = sub.add_parser("set")
    p.add_argument("report")
    p.add_argument("--id", required=True)
    p.add_argument("--modification-status", choices=MOD)
    p.add_argument("--modified-file", action="append")
    p.add_argument("--note")
    p.add_argument("--rescan-status", choices=CHECK4)
    p.add_argument("--target-run-status", choices=CHECK4)
    p.add_argument("--platform-evidence")
    p.add_argument("--no-md-sync", action="store_true", help="写入 JSON 后不自动刷新同目录 .md")
    for name, helptext in (("approve", "用户批准方案 B"), ("reject", "用户拒绝方案 B")):
        p = sub.add_parser(name, help=helptext)
        p.add_argument("report")
        p.add_argument("--id", required=True)
        p.add_argument("--note")
        p.add_argument("--no-md-sync", action="store_true", help="写入 JSON 后不自动刷新同目录 .md")
    p = sub.add_parser("summary")
    p.add_argument("report")
    args = parser.parse_args(argv)
    if args.cmd == "check":
        return cmd_check(args)
    if args.cmd == "md":
        return cmd_md(args)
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
