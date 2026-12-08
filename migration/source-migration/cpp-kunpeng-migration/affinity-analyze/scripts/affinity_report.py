#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Affinity Analyze 报告校验、双向渲染同步、审批状态机与摘要导出工具。

一、模块定位与工程约束
  本模块作为阶段 4.1.5、阶段 4.2.8 与阶段 6 之间的数据契约守卫与状态管理器，
  无任何第三方库依赖，兼容 Python 3.7 及以上版本。全部业务与安全约束均与
  assets/affinity-report-schema.json（Schema 1.2）严格一一对应：
    - 结构性与局部状态约束（P1 词法路径、V1~V10 规则与授权组合、F1）由 Schema 与本脚本共同强制；
    - 跨字段汇总计数、覆盖度守恒（C1/C2）、R2 位置交叉引用、符号链接防逃逸以及
      Markdown 人读报告与 JSON 机读报告的双向一致性，仅在本脚本中实现闭环校验。
  二者对同一合规或一般违规输入必须给出完全一致的判定结论。

二、子命令接口与退出码体系
  - check   <report.json> [--md <report.md>] [--no-md-check]
            校验报告 JSON 的结构、不变量与路径安全；若同目录存在同名 .md 或显式指定 --md，
            同时核验 MD 与 JSON 是否一致。退出码：0 合规；1 存在违规或不一致；2 不可读/非 JSON。
  - md      <report.json> [-o <report.md>] [--check]
            先校验 JSON 合法性，再按固定模板渲染人读版 Markdown；传入 --check 时仅核对一致性。
  - set     <report.json> --id ...
            回写 4.2.8 修改结果、复扫结论及目标机实测证据；写入前强制全量校验并在同目录存在 .md 时同步刷新。
  - approve <report.json> --id ...
            执行方案 B 用户批准状态迁移（pending → approved + user_approved + not_started），自动刷新 .md。
  - reject  <report.json> --id ...
            执行方案 B 用户拒绝状态迁移（pending → rejected + none + skipped），自动刷新 .md。
  - summary <report.json>
            向阶段 6 迁移总结输出结构化键值对摘要；退出码：0 正常；1 违规；2 不可读；3 报告缺失。
"""
import argparse
import datetime
import json
import os
import re
import sys

# ==============================================================================
# 第一部分：契约常量、封闭字段白名单与状态枚举定义
# ==============================================================================
SCHEMA_VERSION = "1.2"
R1, R2, R3 = "PORT-PAGESIZE-001", "PORT-CACHELINE-004", "PORT-PACKED-005"
RULES = (R1, R2, R3)
ID_PREFIX = {R1: "AA-R1-", R2: "AA-R2-", R3: "AA-R3-"}

EXEC_STATUS = ("completed", "partial", "failed")
VERDICTS = ("confirmed", "suspect", "excluded")
# fix_plan 到所属专项规则的映射表；用于校验修改方案是否跨专项误用。
FIX_PLAN_RULE = {"none": None, "r1_runtime_pagesize": R1, "r3_plan_a": R3, "r3_plan_b": R3}
CONFIRM = ("not_required", "pending", "approved", "rejected")
AUTHORIZATION = ("none", "auto", "user_approved")
MOD = ("not_applicable", "not_started", "deferred", "applied", "failed", "skipped")
CHECK4 = ("not_applicable", "not_run", "passed", "failed")
USAGE = ("alignas", "padding", "stride", "allocation", "other")
USAGE_FORM = ("compile_time", "runtime")

# 严格封闭的字段字典（对应 Schema 中的 additionalProperties: false），防止未定义字段静默混入报告。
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

# 用于阻断 Windows 盘符路径及 URL 协议路径的预编译正则表达式。
DRIVE = re.compile(r"^[A-Za-z]:")
SCHEME = re.compile(r"^[A-Za-z][A-Za-z0-9+.\-]*://")

RULE_TITLES = {
    R1: "PORT-PAGESIZE-001 页大小硬编码",
    R2: "PORT-CACHELINE-004 CacheLine 大小硬编码",
    R3: "PORT-PACKED-005 packed 结构体与原子操作混用",
}
MOD_ZH = {
    "not_applicable": "不适用",
    "not_started": "未开始",
    "deferred": "待用户确认",
    "applied": "已修改",
    "failed": "修改失败",
    "skipped": "已跳过",
}
CHECK4_ZH = {
    "not_applicable": "不适用",
    "not_run": "未执行",
    "passed": "通过",
    "failed": "未通过",
}
USAGE_FORM_ZH = {
    "compile_time": "编译期",
    "runtime": "运行期",
}
# 构建中英文双语状态反查表，供 check_md_consistency 兼容解析人读报告中的状态单元格。
MOD_ALIAS = dict((v, k) for k, v in MOD_ZH.items())
for _k in MOD:
    MOD_ALIAS[_k] = _k
CHECK4_ALIAS = dict((v, k) for k, v in CHECK4_ZH.items())
for _k in CHECK4:
    CHECK4_ALIAS[_k] = _k
FINDING_ID_RE = re.compile(r"^AA-R[123]-[0-9]{3,}$")


# ==============================================================================
# 第二部分：基础类型校验、路径边界防护与时间格式核验
# ==============================================================================
def _is(value, typ):
    """核验字段运行时类型；显式排除 bool 冒充 int（Python 中 bool 继承自 int）。"""
    if typ is int:
        return isinstance(value, int) and not isinstance(value, bool)
    return isinstance(value, typ)


def _check_fields(obj, spec, where, errs):
    """按封闭白名单 spec 逐项校验字典字段的完备性、类型准确性及冗余字段排斥。"""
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
    """返回路径词法不安全的原因；安全时返回 None。按 / 和 \\ 两种分隔符校验，与运行平台无关。"""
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

    校验策略分两层：
      1. 词法层：先拒绝空路径、文件系统根目录以及任何含 '..' 的边界逃逸路径；
      2. 物理层：候选路径或其前缀组件（如符号链接目录）真实存在时，强制以 realpath
         核对公共前缀，防范诸如 'link/escape.c' 借由符号链接跳出 PROJECT_ROOT；
         对于尚待新建的目标文件名，在未触发符号链接解析变化时保留词法判定。
    """
    if not isinstance(root, str) or not isinstance(path, str) or not root.strip() or not path:
        return False
    root_n = os.path.normpath(root.replace("\\", os.sep))
    if root_n in ("", ".", os.path.abspath(os.sep)):
        return False
    # PROJECT_ROOT 若携带父目录跳转分量，将导致约束根边界漂移出调用方声明范围。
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
    # 即使末尾叶文件尚未创建，路径中间段（例如指向项目外的符号链接目录）也可能改变真实落点；
    # 只要对象存在或 realpath 与规范化路径发生偏离，即须按物理真实路径复核边界。
    if os.path.exists(candidate_abs) or real_candidate != candidate_abs:
        try:
            return os.path.commonpath((real_root, real_candidate)) == real_root
        except ValueError:
            return False
    return True


def _is_iso8601(value):
    """核验带时间分隔符 T/t 的 ISO 8601 日期时间字符串，兼容 UTC 结尾标记 Z/z 与数字时区偏移。"""
    if not isinstance(value, str) or not value.strip():
        return False
    text = value.strip()
    # Python 3.7 的 datetime.fromisoformat 尚未支持标准 UTC 'Z' 后缀，故先归一化为 +00:00。
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        datetime.datetime.fromisoformat(text)
    except (TypeError, ValueError):
        return False
    return "T" in text or "t" in text


def compute_summary(findings):
    """依据 findings 明细列表重新聚合全局摘要计数器，消除手填统计失真。"""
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


# ==============================================================================
# 第三部分：核心契约校验引擎（P1 / V1~V10 / F1 / 覆盖守恒 / 交叉引用）
# ==============================================================================
def check_finding(f, idx, executed, root, errs):
    """校验单条 finding 的字段完备性、路径边界安全（P1）及全生命周期状态机不变量（V1~V10、F1）。"""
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

    # P1：路径安全（锚点、影响位置与已修改文件均须严格落于 PROJECT_ROOT 内部）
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

    # V1：R2（CacheLine）默认保持 64B、只列位置清单、严禁自动或经批准修改源码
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
    # V2：非 confirmed（suspect/excluded）不具备修改资格，且不得携带目标机验证要求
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
    # V3：confirmed 必须标记需目标机确认并给出建议，suspect 必须阐明证据缺失环节
    if verdict == "confirmed" and not f["requires_platform_check"]:
        errs.append("%s: [V3] confirmed 的 requires_platform_check 必须为 true" % where)
    if verdict == "suspect" and not f["missing_evidence"].strip():
        errs.append("%s: [V3] suspect 必须填写 missing_evidence" % where)
    if verdict == "confirmed" and not f["suggested_action"].strip():
        errs.append("%s: [V3] confirmed 必须填写 suggested_action" % where)
    # V4：用户确认与授权一致性，防止未经显式 approve 的条目标记 user_approved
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
    # V6：R3 方案 B 涉及协议/线格式拆分，永不自动修改，强制走人工确认闸门
    if plan == "r3_plan_b":
        if auto:
            errs.append("%s: [V6] 方案 B 的 auto_modifiable 必须为 false" % where)
        if not need:
            errs.append("%s: [V6] 方案 B 的 needs_user_confirmation 必须为 true" % where)
    # V5：自动修改准入边界——仅限已确认的 R1 或 R3 方案 A
    if auto:
        if verdict != "confirmed":
            errs.append("%s: [V5] auto_modifiable=true 要求 verdict=confirmed" % where)
        if plan not in ("r1_runtime_pagesize", "r3_plan_a"):
            errs.append("%s: [V5] auto_modifiable=true 要求 fix_plan 为 r1_runtime_pagesize 或 r3_plan_a" % where)
        if need or auth != "auto":
            errs.append("%s: [V5] 自动修改的条目必须 needs_user_confirmation=false 且 change_authorization=auto" % where)
    # V7：修改状态与修复方案存在性的双向约束
    if mod in ("not_started", "deferred", "applied", "failed", "skipped"):
        if verdict != "confirmed" or plan == "none":
            errs.append("%s: [V7] modification_status=%s 要求 verdict=confirmed 且有修改方案" % (where, mod))
    if plan == "none" and mod != "not_applicable":
        errs.append("%s: [V7] 无修改方案时 modification_status 必须为 not_applicable" % where)
    if plan != "none" and mod == "not_applicable":
        errs.append("%s: [V7] 有修改方案时 modification_status 不得为 not_applicable" % where)
    # V8：applied 必须具备合法授权且列出至少 1 个实际修改文件
    if mod == "applied":
        if not f["modified_files"]:
            errs.append("%s: [V8] applied 必须列出 modified_files" % where)
        auto_ok = auto and auth == "auto"
        approved_ok = conf == "approved" and auth == "user_approved"
        if not (auto_ok or approved_ok):
            errs.append("%s: [V8] applied 要求自动修改授权或用户已批准" % where)
    elif f["modified_files"]:
        errs.append("%s: [V8] 仅 applied 允许填写 modified_files" % where)
    # V9：修改状态与审批状态的闭环组合约束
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
    # V10 / F1：复扫与目标机实测结论的前置条件，禁止对未修改或非确认条目标注实测通过
    if f["rescan_status"] in ("passed", "failed") and mod != "applied":
        errs.append("%s: [V10] 只有已修改的条目才有复扫结论" % where)
    if f["target_run_status"] in ("passed", "failed") and not f["platform_evidence"].strip():
        errs.append("%s: [V10] 目标机运行结论必须附 platform_evidence" % where)
    if f["target_run_status"] in ("passed", "failed") and verdict != "confirmed":
        errs.append("%s: [V10] 目标机运行结论要求 verdict=confirmed" % where)


def check(report):
    """执行整份报告的五重全量校验并返回违规原因列表（空列表表示合规）：
    1. 顶层契约字段、版本号与 ISO 8601 时间戳；
    2. 三专项完备划分（rules_executed + rules_failed）及与 execution_status 的耦合关系；
    3. scan_coverage 计数守恒（files_read + files_failed == files_found）与 C1 不完全覆盖保护；
    4. findings 逐条校验、finding_id 唯一性及 summary 计数一致性；
    5. R2 confirmed 条目与 cacheline_locations 位置清单的交叉引用完备性。
    """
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

    # 扫描覆盖度守恒与 C1 限制检验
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

    # 交叉引用检验：每条 R2 confirmed 结论在 cacheline_locations 中至少对应 1 条位置记录。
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


# ==============================================================================
# 第四部分：原子化持久化与 Markdown 报告渲染引擎
# ==============================================================================
def load(path):
    """以 UTF-8 编码读取并解析 JSON 报告文件。"""
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)


def save(path, report):
    """通过临时文件加 os.replace 原子写入格式化 JSON，避免写入中断导致半成品损坏。"""
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(report, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    os.replace(tmp, path)


def save_text(path, text):
    """以纯 LF 行尾及原子替换方式持久化文本文件（用于生成人读 Markdown 报告）。"""
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)
    os.replace(tmp, path)


def default_md_path(report_path):
    """由 JSON 报告路径推导同目录同名 .md 文件路径。"""
    if report_path.lower().endswith(".json"):
        return report_path[:-5] + ".md"
    return report_path + ".md"


def _md_cell(value):
    """转义 Markdown 表格单元格中的换行符与竖线字符，确保渲染后表格列数不发生错位。"""
    text = str(value if value is not None else "").strip()
    if not text:
        return "无"
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\n", "<br>")
    return text.replace("|", "\\|")


def _fmt_locations(locs):
    """将 impact_locations 列表格式化为 '文件:行号' 逗号分隔字符串。"""
    if not locs:
        return "无"
    return ", ".join("%s:%s" % (x["file"], x["line"]) for x in locs)


def _r1_handling(f):
    """生成 R1 条目在第二节表格中的处理方式描述。"""
    if f["fix_plan"] == "r1_runtime_pagesize" and f["auto_modifiable"]:
        return "自动修改"
    return "仅建议：%s" % (f["modification_note"] or f["reason"])


def _r3_handling(f):
    """生成 R3 条目在第二节表格中的处理方式描述（区分方案 A、方案 B 审批态与只建议）。"""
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
    """向行缓冲区追加标准 Markdown 表格；行集为空时输出空表头并附带占位说明。"""
    lines.append("| " + " | ".join(headers) + " |")
    lines.append("|" + "|".join(["------" for _ in headers]) + "|")
    if rows:
        for row in rows:
            lines.append("| " + " | ".join(_md_cell(c) for c in row) + " |")
    else:
        lines.append("")
        lines.append(empty_text)


def render_md(report):
    """依照 assets/affinity-report-template.md 契约将合法 JSON 报告确定性渲染为 Markdown 全文。"""
    cov = report["scan_coverage"]
    findings = report["findings"]
    locs = report["cacheline_locations"]
    failed_rules = report["rules_failed"]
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
        auto_cell = "0（不修改源码）" if rule == R2 else str(a_cnt)
        summary_rows.append([RULE_TITLES[rule], str(c_cnt), str(s_cnt), str(e_cnt), auto_cell, str(p_cnt)])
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
    r2_conf = [f for f in findings if f["rule_id"] == R2 and f["verdict"] == "confirmed"]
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

    lines.extend([
        "",
        "---",
        "",
        "## 四、CacheLine 位置清单（PORT-CACHELINE-004）",
        "",
        "> 以下位置按 64 字节的缓存行大小布局，迁移过程保持原值，没有修改。",
        "> 鲲鹏不同型号、不同缓存层级的缓存行大小不一致（参考值：920 的 L1/L2 为 64B、L3 为 128B；950 的 L1/L2/L3 均为 64B），请以目标 CPU 实测为准。",
        "> 编译期布局（alignas、填充、静态数组步长）不能直接改用运行时查询值；运行期计算可以评估改用 sysconf(_SC_LEVEL1_DCACHE_LINESIZE)，该接口返回的通常是 L1 的行大小。",
        "",
    ])
    _append_table(
        lines,
        ["所属编号", "位置", "涉及对象", "用途", "形态", "关联位置"],
        [[loc["finding_id"], "%s:%d" % (loc["file"], loc["line"]), loc["symbol"],
          loc["current_usage"], USAGE_FORM_ZH.get(loc["usage_form"], loc["usage_form"]),
          ", ".join(loc["related_refs"]) if loc["related_refs"] else "无"] for loc in locs],
        empty_text="未发现",
    )
    if report["l3_128b_requested"] and locs:
        lines.extend(["", "### L3/128B 优化评估", ""])
        _append_table(
            lines,
            ["所属编号", "位置", "需要评估的原因", "影响范围", "建议的评估方向"],
            [[loc["finding_id"], "%s:%d" % (loc["file"], loc["line"]),
              loc["evaluate_reason"], loc["impact_scope"], loc["suggested_direction"]] for loc in locs],
        )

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
    confirmed = [f for f in findings if f["verdict"] == "confirmed"]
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


# ==============================================================================
# 第五部分：MD–JSON 双向漂移核验器（防范人读报告与机读数据脱节）
# ==============================================================================
def _split_md_row(line):
    """按未转义竖线拆分 Markdown 表格行并还原单元格内的字面竖线。"""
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
    """判断表格行是否为 Markdown 表头分隔线（如 |---|---|）。"""
    return bool(cells) and all(re.match(r"^:?-{2,}:?$", c.replace(" ", "")) for c in cells)


def _extract_sections(md_text):
    """按二级标题（## ）切分 Markdown 文档结构，头部摘要归入 __header__ 键。"""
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
    """从章节行列表中提取所有有效表格数据行，自动过滤表头分隔行。"""
    rows = []
    for raw in lines:
        cells = _split_md_row(raw)
        if cells is None or _is_sep_row(cells):
            continue
        rows.append(cells)
    return rows


def _leading_int(cell):
    """提取单元格前导整数（兼容形如 '0（不修改源码）' 的附加注解文本）。"""
    m = re.match(r"^(\d+)", cell.strip())
    return int(m.group(1)) if m else None


def _norm_files_cell(cell):
    """将 Markdown 修改文件列解析并归一化为相对路径集合。"""
    cleaned = cell.replace("`", "").strip()
    if cleaned in ("", "无", "-", "none", "None", "N/A"):
        return set()
    parts = re.split(r"(?:<br>|[,，;；])+", cleaned)
    return set(p.strip() for p in parts if p.strip() and p.strip() not in ("无", "-"))


def check_md_consistency(report, md_text):
    """核验人读 Markdown 与机读 JSON 在五个核心维度上的严格一致性：
    1. 文档头部的 execution_status；
    2. 第一节摘要表中三项规则各自的问题/待确认计数；
    3. 第七节修改与验证状态表中每条 confirmed 项的修改状态、修改文件、复扫及目标机状态；
    4. 第三节待用户确认条目编号的完整呈现；
    5. 第四节 CacheLine 位置清单所属编号的完整呈现。
    """
    errs = []
    sections = _extract_sections(md_text)

    # 1. 顶层执行状态比对
    header_text = "\n".join(sections.get("__header__", []))
    m_status = re.search(r"执行状态[：:]\s*([A-Za-z_]+)", header_text)
    if not m_status:
        errs.append("MD 头部缺少“执行状态”行")
    elif m_status.group(1) != report["execution_status"]:
        errs.append("执行状态不一致：MD=%s JSON=%s" % (m_status.group(1), report["execution_status"]))

    # 2. 第一节摘要计数比对
    sec1_lines = None
    for title, content in sections.items():
        if "一、摘要" in title or title.endswith("摘要"):
            sec1_lines = content
            break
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

    # 3. 第七节修改与验证状态比对
    sec7_lines = None
    for title, content in sections.items():
        if "七、修改与验证状态" in title or "修改与验证状态" in title:
            sec7_lines = content
            break
    if sec7_lines is None:
        errs.append("MD 缺少“## 七、修改与验证状态”节")
    else:
        rows = _parse_tables(sec7_lines)
        md_rows = {}
        for r in rows:
            if not r:
                continue
            fid = r[0].replace("`", "").strip()
            if FINDING_ID_RE.match(fid):
                if fid in md_rows:
                    errs.append("MD 第七节重复出现编号 %s" % fid)
                md_rows[fid] = r
        confirmed = dict((f["finding_id"], f) for f in report["findings"] if f["verdict"] == "confirmed")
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

    # 4. 第三节待用户确认条目存在性核验
    pending_ids = sorted(f["finding_id"] for f in report["findings"] if f["confirmation_status"] == "pending")
    if pending_ids:
        sec3_text = ""
        for title, content in sections.items():
            if "三、需用户确认" in title or "需用户确认" in title:
                sec3_text = "\n".join(content)
                break
        for fid in pending_ids:
            if fid not in sec3_text:
                errs.append("MD 第三节缺少待用户确认条目 %s" % fid)

    # 5. 第四节 CacheLine 位置清单所属编号存在性核验
    r2_loc_ids = sorted(set(loc["finding_id"] for loc in report["cacheline_locations"]))
    if r2_loc_ids:
        sec4_text = ""
        for title, content in sections.items():
            if "四、CacheLine" in title or "CacheLine 位置清单" in title:
                sec4_text = "\n".join(content)
                break
        for fid in r2_loc_ids:
            if fid not in sec4_text:
                errs.append("MD 第四节缺少 CacheLine 位置所属编号 %s" % fid)
    return errs


# ==============================================================================
# 第六部分：受控状态事务提交与 CLI 子命令处理器
# ==============================================================================
def commit(args, report, changes, expect_rule=None, expect_plan=None):
    """以事务方式执行条目状态更新：先置变更与重算汇总，经 check() 全量校验无误后方才落盘并同步刷新 .md。"""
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
    if not getattr(args, "no_md_sync", False):
        md_path = default_md_path(args.report)
        if os.path.isfile(md_path):
            save_text(md_path, render_md(report))
            print("SYNCED_MD: %s" % md_path)
    return 0


def cmd_check(args):
    """check 子命令入口：校验 JSON 契约，并在同目录存在 .md 或指定 --md 时联合校验一致性。"""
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
    md_path = None
    explicit_md = getattr(args, "md", None)
    if explicit_md:
        md_path = explicit_md
    elif not getattr(args, "no_md_check", False):
        cand = default_md_path(args.report)
        if os.path.isfile(cand):
            md_path = cand
    if md_path is not None:
        try:
            with open(md_path, "r", encoding="utf-8") as fh:
                md_text = fh.read()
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
    """md 子命令入口：依据合规 JSON 渲染 Markdown 报告，或配合 --check 仅做一致性比对。"""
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
            with open(md_path, "r", encoding="utf-8") as fh:
                md_text = fh.read()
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
    """set 子命令入口：回写修改执行状态、复扫结论与目标机运行证据，显式拦截越权回写。"""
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
    """approve 子命令入口：仅接受 pending 态的方案 B 条目，迁移至用户已批准待修改状态。"""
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
    """reject 子命令入口：仅接受 pending 态的方案 B 条目，永久标记为用户已拒绝并跳过源码修改。"""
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
    """summary 子命令入口：为阶段 6 迁移总结输出机器可解析的各专项统计及重点条目列表。"""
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
    """命令行解析与子命令分发入口。"""
    parser = argparse.ArgumentParser(description="Affinity Analyze 报告工具")
    sub = parser.add_subparsers(dest="cmd")
    p = sub.add_parser("check")
    p.add_argument("report")
    p.add_argument("--md", help="指定要核对一致性的人读 Markdown 报告路径")
    p.add_argument("--no-md-check", action="store_true", help="跳过同目录同名 .md 的一致性检查")
    p = sub.add_parser("md", help="按模板从报告 JSON 生成人读 Markdown，或校验一致性")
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
