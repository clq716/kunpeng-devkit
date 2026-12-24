#!/usr/bin/env python3
"""迁移状态单一事实源管理器、阶段 5 发布门禁与阶段 6 总结报告渲染器。

统一维护 `$WORK_DIR/reports/migration_state.json` 中的六阶段耗时、用户决策、
强制迁移目标台账（`required_targets` 与 `accel_tag_targets`）、依赖切换台账
（`switch_items`）、优先级排序、发布门禁评估、修复记录与总结报告渲染。

常用子命令：
  init / phase / set-track / decision / switch / confirm / prioritize /
  next-batch / accel-tag / entry / signoff / fix / gate / render

兼容 Python 3.9+，仅使用标准库与同目录共享模块。
"""

from __future__ import annotations

import argparse
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from typing import Any, Dict, List, Optional, Sequence, Tuple

sys.dont_write_bytecode = True

_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

from upstream_c_sniff import c_arch_signals  # noqa: E402
from migration_workspace import EXCLUDED_DIRS  # noqa: E402
from script_common import (
    CONFIRM_AUTO_NOTE,
    ORACLE_MODES,  # noqa: E402
    SONIC_MODE_CHOICES,
    SIGNOFF_ENV,  # noqa: E402
    VERIFICATION_STATUSES,  # noqa: E402
    amd64_target_state,  # noqa: E402
    atomic_write_json,
    ensure_plan9_analyzer,
    extract_build_tags,
    hash_file_sha256,
    inspect_asm_header,
    confirmed_asm_context,
    load_json_dict,
    now_iso,
    oracle_receipt_problem,
    oracle_record_problem,
    parse_go_proxy_offline_decision,
    parse_go_semver,
    signoff_complete,
    sonic_mode_choice,
    sonic_mode_decision_problem,
    sonic_mode_mismatch,
    sonic_mode_note,
    parse_sve_vl_choice,
    required_go_version,
    scalar_oracle_record,
    validate_goproxy_value,
)



def _in_excluded_dir(rel: str) -> bool:
    """判断相对路径是否位于应跳过的非源码目录（如 .git、node_modules）下。"""
    return any(part in EXCLUDED_DIRS for part in Path(rel).parts)


PARTIAL_BYPASS_ENV = "KUNPENG_MIGRATION_ALLOW_PARTIAL"


def partial_bypass_allowed() -> bool:
    """`--allow-partial` 只在显式设置环境变量时生效，避免顺手绕过门禁。"""
    return os.environ.get(PARTIAL_BYPASS_ENV, "").strip() == "1"


def require_partial_bypass_opt_in(action: str) -> None:
    """要求使用 `--allow-partial` 前已显式设置允许环境变量，否则拒绝执行。"""
    if not partial_bypass_allowed():
        raise ValueError(
            "--allow-partial 会绕过阶段 5 验收门禁，最终交付严禁使用。"
            f"仅调试草稿可显式设置 {PARTIAL_BYPASS_ENV}=1 后使用（本次动作：{action}）。"
        )


def set_partial_bypass(doc: Dict[str, Any], action: str, used: bool) -> bool:
    """按动作记录是否用过 `--allow-partial`；返回状态是否变化。

    `render` 与 `patch` 分别记录：只有两者都在门禁下重新产出，阶段 6 才能结束。
    """
    before = dict(doc.get("partial_bypass") or {})
    bucket = dict(before)
    if used:
        bucket[action] = now_iso()
    else:
        bucket.pop(action, None)
    if bucket:
        doc["partial_bypass"] = bucket
    else:
        doc.pop("partial_bypass", None)
    return bucket != before


def state_path(work_dir: Path) -> Path:
    """返回工作目录下迁移状态文件 `reports/migration_state.json` 的路径。"""
    return work_dir / "reports" / "migration_state.json"


PHASE_SCHEME = 6
PHASE_IDS = tuple(str(i) for i in range(1, PHASE_SCHEME + 1))
REGRESSION_PHASE = "5"   # 全仓回归与验收（repo 门禁 + state_manager.py gate）
DELIVERY_PHASE = "6"     # 报告、补丁与交付


def _ensure_v5(doc: Dict[str, Any]) -> Dict[str, Any]:
    """补齐迁移状态文档的必需顶层字段，兼容旧版本状态文件。"""
    doc.setdefault("schema_version", 5)
    doc.setdefault("phase_scheme", PHASE_SCHEME)
    doc.setdefault("phases", {})
    doc.setdefault("decisions", {})
    doc.setdefault("entries", [])
    doc.setdefault("required_targets", [])
    doc.setdefault("accel_tag_targets", [])
    doc.setdefault("switch_items", [])
    doc.setdefault("delegations", [])
    doc.setdefault("sonic_native_targets", [])
    doc.setdefault("fixes", [])
    doc.setdefault("build", {})
    doc.setdefault("delivery", {})
    doc.setdefault("signoffs", {})
    return doc


def load_state(work_dir: Path) -> Dict[str, Any]:
    """加载并规范化迁移状态文件；文件未初始化时抛出 FileNotFoundError。"""
    p = state_path(work_dir)
    if not p.is_file():
        raise FileNotFoundError(f"State file not initialized: {p}")
    raw = json.loads(p.read_text(encoding="utf-8"))
    return _ensure_v5(raw)


def save_state(work_dir: Path, doc: Dict[str, Any]) -> None:
    """将迁移状态原子写入磁盘，临时文件保留原名标记且失败时自动清理。"""
    p = state_path(work_dir)
    atomic_write_json(p, doc, tmp_name=f".{p.name}.tmp")


def _parse_kv_list(items: Optional[List[str]]) -> Dict[str, str]:
    """解析可重复的 `KEY=VALUE` 参数列表为去空白字典，格式不合法时报错。"""
    out: Dict[str, str] = {}
    for item in items or []:
        if "=" not in item:
            raise ValueError(f"Expected KEY=VALUE format, got: {item!r}")
        k, v = item.split("=", 1)
        out[k.strip()] = v.strip()
    return out


VALID_GENERATOR_ROUTES = ("avo", "skill-builtin", "sonic-native", "skip_sonic_native")
C2PLAN9_ROUTE_KEYS = ("c2plan9", "standard-kernel", "skeleton", "playbook", "synthesized")
ASM2ARM_ROUTE_KEYS = ("asm2arm", "sonic")
DECISION_ALIASES = {
    "dep_generator_route": "generator_route",
    "generator_route": "dep_generator_route",
    "dep_cgo_strategy": "cgo_strategy",
    "cgo_strategy": "dep_cgo_strategy",
}

# blocker -> 阶段 3 决策 id
BLOCKER_DECISIONS = {
    "non_arm64_host": "env_host_arch",
    "missing_go": "env_go_toolchain",
    "missing_go_version": "env_go_version",
    "missing_go_cpg": "env_go_cpg",
    "missing_clang_toolchain": "env_clang_toolchain",
    "missing_asm2arm_toolchain": "env_asm2arm_toolchain",
    "missing_sve_vl": "env_sve_vl",
    "missing_c_compiler": "env_c_compiler",
    "missing_ai_migration": "env_ai_migration",
    "missing_build_tool": "env_build_tool",
    "missing_git": "env_git",
    "missing_file": "env_file",
    "missing_cpp_skill": "env_cpp_skill",
    "missing_offline_gomodcache": "env_go_proxy_offline",
    "multi_module_ambiguous": "dep_multi_module",
    "native_c_delegation": "dep_native_c_delegation",
    # 无后缀候选架构归属未判定：决策 id 与预检待确认项 id 一致
    "asm_arch_unconfirmed": "asm_arch_unconfirmed",
}

# 有决策即可放行的 blocker：结果由决策本身决定（写回 preflight.json 或改变执行方式）
DECISION_ONLY_BLOCKERS = frozenset({"non_arm64_host", "missing_sve_vl", "multi_module_ambiguous", "native_c_delegation"})

# 显式接受缺口的选项；其余选项都要求工具在重跑预检后确实就绪
SKIP_CHOICES = {
    "non_arm64_host": frozenset({"static_only"}),
    "missing_asm2arm_toolchain": frozenset({"skip_sonic_native"}),
    "missing_sve_vl": frozenset({"neon_only"}),
    "missing_go_version": frozenset({"use_installed"}),
    "missing_ai_migration": frozenset({"skip_ai_migration"}),
    "missing_build_tool": frozenset({"skip_build_tool"}),
    "missing_file": frozenset({"skip_file"}),
    "missing_cpp_skill": frozenset({"skip_cpp_skill"}),
    # asm_arch_unconfirmed 不设放行选项：未知只能靠重扫成功（blocker 消失）解除，
    # 登记任何决策都不能清空未知。
}

ABORT_CHOICES = frozenset({"abort"})


def _asm_unconfirmed_paths(proj: Dict[str, Any]) -> List[str]:
    """从文件判定补齐历史或残缺预检报告遗漏的待确认项。"""
    plan9 = proj.get("plan9_asm") or {}
    pending = set(plan9.get("arch_unconfirmed_files") or [])
    for row in plan9.get("files") or []:
        path = row.get("path")
        if not path or amd64_target_state(row) != "unverified":
            continue
        pending.add(path)
    return sorted(pending)


def _tool_ready(blocker: str, preflight: Dict[str, Any]) -> bool:
    """根据 preflight.json 判断指定阻塞项对应的工具链当前是否已就绪。"""
    host = preflight.get("host") or {}
    tools = host.get("tools") or {}
    proj = preflight.get("project") or {}
    host_arch = str(host.get("arch") or "").strip()
    is_arm_host = (not host_arch) or host_arch in ("aarch64", "arm64")

    if blocker == "missing_go":
        return bool(tools.get("go_installations"))
    if blocker == "missing_go_version":
        req = required_go_version(proj)
        if not req:
            return True
        need = parse_go_semver(req)
        if not need:
            return True
        return any(
            (got := parse_go_semver(str(g.get("version", "")))) is not None and got >= need
            for g in (tools.get("go_installations") or [])
        )
    if blocker == "missing_go_cpg":
        return bool(tools.get("go_cpg"))
    if blocker == "missing_clang_toolchain":
        return bool(tools.get("clang_ready") or (isinstance(tools.get("clang"), dict) and tools["clang"].get("path")))
    if blocker == "missing_asm2arm_toolchain":
        return bool(tools.get("asm2arm_ready"))
    if blocker == "missing_c_compiler":
        return bool(tools.get("gcc")) if is_arm_host else bool(tools.get("aarch64_gcc"))
    if blocker == "missing_ai_migration":
        return bool(tools.get("ai_migration"))
    if blocker == "missing_build_tool":
        primary = str((proj.get("build_system") or {}).get("primary") or "")
        return bool(tools.get(primary))
    if blocker == "missing_git":
        return bool(tools.get("git"))
    if blocker == "missing_file":
        return bool(tools.get("file"))
    if blocker == "missing_cpp_skill":
        return bool(tools.get("cpp_migration_skill"))
    if blocker == "missing_offline_gomodcache":
        gme = host.get("go_module_env") or {}
        return gme.get("mode") != "offline" or any((gme.get("local_cache_signals") or {}).values())
    if blocker == "asm_arch_unconfirmed":
        # 必须基于重扫成功的当前预检：go_cpg 就绪且待确认清单为空。仅登记工具或决策
        # 不能放行；blocker 在清单中说明仍有缺 Go 或约束损坏的文件，一律不放行。
        return bool(tools.get("go_cpg")) and not _asm_unconfirmed_paths(proj)
    return True


# 源符号名里的安全边界后缀：边界不同的变体是不同的算法变体，不得合并成一个入口。
SEMANTIC_MODE_RE = re.compile(r"(?:_?(?:safe|unsafe|exact|overrun|slack|lte56|56bits|56))$", re.I)


def _safety_boundary(symbol: str) -> str:
    """提取符号名里的安全边界后缀（safe/unsafe/exact/overrun 等）。"""
    match = SEMANTIC_MODE_RE.search(str(symbol).lstrip("·"))
    return match.group(0).lstrip("_").lower() if match else ""


def _file_sha256(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


_SHA_CACHE: Dict[Tuple[str, int, int], str] = {}


def _sha256_cached(path: Path) -> str:
    """同一进程内按（路径、修改时间、大小）记住文件摘要；逐入口核验时不必反复读摘要和 CPG 这类大文件。"""
    path = Path(path)
    stat = path.stat()
    key = (str(path), stat.st_mtime_ns, stat.st_size)
    if key not in _SHA_CACHE:
        _SHA_CACHE[key] = hashlib.sha256(path.read_bytes()).hexdigest()
    return _SHA_CACHE[key]


def _unique(items: List[str]) -> List[str]:
    """去掉重复的问题，保持首次出现的顺序。"""
    return list(dict.fromkeys(items))


def _materialized_output(
    record_path: Path, inputs: Dict[str, Any], problems: List[str]
) -> Optional[Dict[str, Any]]:
    """按构建记录引用的批次清单，在物化记录里找到唯一输出；引用的文件缺失或被改写时记下问题。"""
    link = inputs.get("materialize_record") or {}
    materialize_path = Path(str(link.get("path") or ""))
    if not materialize_path.is_file():
        problems.append(
            f"materialize record missing: {materialize_path or '<not referenced>'} from {record_path}; "
            "rebuild through plan9_plan.py materialize and c2plan9.py --batch"
        )
        return None
    if _sha256_cached(materialize_path) != link.get("sha256"):
        problems.append(
            f"materialize record {materialize_path} changed after the build; "
            "re-run plan9_plan.py materialize and c2plan9.py --batch"
        )
        return None
    try:
        doc = json.loads(materialize_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        problems.append(f"materialize record unreadable: {materialize_path}: {exc}")
        return None
    batch = inputs.get("batch_manifest") or {}
    batch_path = Path(str(batch.get("path") or ""))
    outputs = [
        item for item in doc.get("outputs") or []
        if Path(str(item.get("manifest") or "")).resolve() == batch_path.resolve()
    ]
    if len(outputs) != 1:
        problems.append(
            f"materialize record {materialize_path} lists {len(outputs)} outputs for batch manifest {batch_path} "
            "(expected exactly 1)"
        )
        return None
    if not batch_path.is_file():
        problems.append(f"batch manifest missing: {batch_path}")
    elif _sha256_cached(batch_path) != batch.get("sha256") or outputs[0].get("manifest_sha256") != batch.get("sha256"):
        problems.append(f"batch manifest {batch_path} changed after the build")
    return {
        **outputs[0],
        "materialize_record": {"path": str(materialize_path), "sha256": link.get("sha256")},
        "batch_manifest": {"path": str(batch_path), "sha256": batch.get("sha256")},
        "files": doc.get("files") or [],
        "sources": doc.get("sources") or {},
        "plan_digest": str(doc.get("plan_digest") or ""),
        "registry_sha256": str((doc.get("inputs") or {}).get("registry_sha256") or ""),
    }


def _generation_record_link(
    record_path: Path, asm_path: Optional[Path], symbol: str
) -> Tuple[Dict[str, Any], List[str]]:
    """共用核验：构建记录、物化记录、批次清单与实际文件逐层比对。

    返回该入口的关联信息和问题列表，问题列表为空表示一致。登记、门禁与阶段 6 闭合都从这里取结论，
    不各自解析记录。比对内容：记录覆盖的入口、输出汇编摘要、物化记录与批次摘要、计划的输入
    （摘要、CPG、资产库）、实际编译的 C 与非系统头文件。
    """
    info: Dict[str, Any] = {"path": str(record_path)}
    if not record_path.is_file():
        return info, [f"generation record missing: {record_path}"]
    try:
        record = json.loads(record_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return info, [f"generation record unreadable: {record_path}: {exc}"]
    info["sha256"] = _sha256_cached(record_path)
    info["plan_digest"] = str((record.get("inputs") or {}).get("plan_digest") or "")
    names = [str(item.get("go_name")) for item in record.get("entries") or []]
    if symbol not in names:
        return info, [
            f"generation record {record_path} no longer covers entry {symbol} (has: {', '.join(names) or 'none'}); "
            f"if the entry was renamed, register the new name with --replaces {symbol}"
        ]
    problems: List[str] = []
    recorded = str((record.get("output") or {}).get("sha256") or "")
    actual = _sha256_cached(asm_path) if asm_path is not None and asm_path.is_file() else ""
    if not actual:
        problems.append(f"generated assembly not found: {asm_path}")
    elif recorded != actual:
        problems.append(
            f"assembly {asm_path.name} changed after generation record {record_path} "
            f"(recorded {recorded[:12]}, actual {actual[:12]})"
        )
    if not info["plan_digest"]:
        problems.append(
            f"generation record {record_path} lacks plan_digest; compile through the batch manifest "
            "written by plan9_plan.py materialize"
        )
        return info, _unique(problems)
    output = _materialized_output(record_path, record.get("inputs") or {}, problems)
    if output is not None:
        problems.extend(_plan_input_problems(output, info["plan_digest"]))
        # 冗余 x86 档位由同一入口替代，与来源一起计入覆盖。
        info["source_keys"] = [dict(item) for item in (output.get("entry_sources") or {}).get(symbol) or []]
        info["source_keys"] += [dict(item, merged=True) for item in (output.get("merged_sources") or {}).get(symbol) or []]
        info["assets_used"] = [dict(item) for item in output.get("assets_used") or [] if item.get("entry") == symbol]
        info["materialize_record"] = output["materialize_record"]
        info["batch_manifest"] = output["batch_manifest"]
        # 物化时固定下来的通道 C 标量验证结论与来源清单：登记时据此补录或拒绝，门禁据此核对。
        info["scalar_oracles"] = dict(output.get("scalar_oracles") or {})
        info["channel_c_entries"] = dict(output.get("channel_c_entries") or {})
        try:
            import plan9_plan

            manifest = json.loads(Path(output["batch_manifest"]["path"]).read_text(encoding="utf-8"))
            direct = any("direct_entry" in v for v in manifest.get("variants") or [])
            if direct:
                plan9_plan.verify_direct_entries(manifest, record)
                generated = record.get("output") or {}
                plan9_plan.verify_layout_inputs(output["sources"], generated if generated.get("go_decl") else None)
            forwarding = plan9_plan.forward_snapshot(manifest, record)
            if (forwarding or direct) and record.get("entry_sources") != output.get("entry_sources"):
                kind = "forwarder" if forwarding else "direct entry"
                problems.append(f"{kind} source mapping differs from the materialized batch")
        except (AttributeError, KeyError, OSError, TypeError, ValueError) as exc:
            problems.append(f"invalid forwarder or direct entry generation record: {exc}")
    for compiled in record.get("compiles") or []:
        source = Path(str(compiled.get("c_source") or ""))
        if not source.is_file():
            problems.append(f"C source missing: {source}; restore it or re-run plan9_plan.py materialize and c2plan9.py --batch")
        elif compiled.get("c_sha256") != _sha256_cached(source):
            problems.append(f"C source changed after generation: {source}")
        for dependency in compiled.get("dependencies") or []:
            kind = str(dependency.get("kind") or "")
            if kind == "system-header" or kind == "source" or not dependency.get("path"):
                continue
            header = Path(str(dependency["path"]))
            label = "header" if "header" in kind else kind
            if not header.is_file():
                problems.append(f"{label} missing: {header}")
            elif dependency.get("sha256") and _sha256_cached(header) != dependency["sha256"]:
                problems.append(f"{label} changed after generation: {header}")
    return info, _unique(problems)


def _plan_input_problems(output: Dict[str, Any], plan_digest: str) -> List[str]:
    """物化记录列出的生成输入与计划输入都要还在且未变：C、骨架、摘要、CPG 与资产库。"""
    problems: List[str] = []
    if output["plan_digest"] != plan_digest:
        problems.append(
            f"materialize record {output['materialize_record']['path']} has plan_digest {output['plan_digest'][:12]} "
            f"but the build recorded {plan_digest[:12]}"
        )
    for item in list(output["files"]) + list(output["sources"].values()):
        path = Path(str(item.get("path") or ""))
        if not path.is_file():
            problems.append(f"materialized input missing: {path}; restore it or re-run plan9_plan.py materialize and c2plan9.py --batch")
        elif _sha256_cached(path) != item.get("sha256"):
            problems.append(f"materialized input changed after materialize: {path}")
    if output["registry_sha256"]:
        import plan9_plan  # type: ignore

        if plan9_plan.registry_digest() != output["registry_sha256"]:
            problems.append(
                "asset library changed after materialize; re-run plan9_plan.py validate, materialize and c2plan9.py --batch"
            )
    return problems


def verify_generation_record(record_path: Path, asm_path: Optional[Path], symbol: str) -> Dict[str, Any]:
    """登记与阶段 6 共用的入口核验：记录链不一致时抛 ValueError 并指出变化的对象。"""
    info, problems = _generation_record_link(Path(record_path), asm_path, symbol)
    if problems:
        raise ValueError(f"entry {symbol}: " + "; ".join(problems))
    return info


def _receipt_asm_result(
    receipt: Dict[str, Any], asm_file: str, project_root: Optional[Path]
) -> Optional[Dict[str, Any]]:
    """在单包回执的 asm_results 里找到这个汇编文件的结果；路径写法不同但只差目录前缀或只有同名的一项也算。"""
    results = receipt.get("asm_results")
    if not isinstance(results, dict) or not results:
        return None
    normalized = {
        Path(str(key)).as_posix().lstrip("./"): value
        for key, value in results.items()
        if isinstance(value, dict)
    }
    keys = [asm_file, Path(asm_file).as_posix().lstrip("./")]
    if project_root and Path(asm_file).is_absolute():
        try:
            keys.append(Path(asm_file).resolve().relative_to(Path(project_root).resolve()).as_posix())
        except ValueError:
            pass
    for key in keys:
        if key in normalized:
            return normalized[key]
    same_name = [value for key, value in normalized.items() if Path(key).name == Path(asm_file).name]
    return same_name[0] if len(same_name) == 1 else None


def _load_passed_receipt(receipt_path: Path) -> Dict[str, Any]:
    """读取单包回执；不存在、无法解析、dry-run 计划或报告失败的回执都不是实测证据。"""
    receipt_path = Path(receipt_path)
    if not receipt_path.is_file():
        raise ValueError(f"--gate-receipt 不存在：{receipt_path}")
    try:
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"--gate-receipt 无法解析：{receipt_path}: {exc}") from exc
    if not isinstance(receipt, dict):
        raise ValueError(f"pkg gate receipt must be a JSON object: {receipt_path}")
    if receipt.get("dry_run"):
        raise ValueError(f"pkg gate receipt 是 dry-run 计划，不是实测证据：{receipt_path}")
    if not receipt.get("passed"):
        raise ValueError(f"pkg gate receipt reported failure: {receipt_path}")
    return receipt


def _receipt_problem(
    receipt_path: Path, symbol: str, package: str, asm_file: str, record: Dict[str, Any],
    project_root: Optional[Path] = None, *, source_digest: Optional[str] = None,
) -> Optional[str]:
    """单包回执要能证明这个入口：可用、同包、有该汇编文件的结果、覆盖入口符号、引用这份构建记录。返回不满足的原因。"""
    try:
        receipt = _load_passed_receipt(receipt_path)
    except ValueError as exc:
        return str(exc)
    owner = str(receipt.get("pkg") or "")
    if _norm_pkg(owner) != _norm_pkg(package):
        return f"gate receipt {receipt_path} belongs to package {owner!r}, not {package!r}"
    if source_digest is not None:
        steps = {s.get("name") for s in receipt.get("steps") or [] if isinstance(s, dict) and s.get("passed") is True}
        if (not owner or receipt.get("mode") != "pkg" or receipt.get("passed") is not True
                or not {"arm64_build", "nm_abi0"} <= steps):
            return f"gate receipt {receipt_path} lacks passed pkg build/nm checks"
        if not source_digest or receipt.get("source_digest") != source_digest:
            return f"package sources changed since registration or gate receipt has no digest: {receipt_path}"
        # 单包验证器保存项目相对路径。混合文件不能借用别的目录里的同名文件结果。
        results = receipt.get("asm_results")
        result = results.get(asm_file) if isinstance(results, dict) else None
        if (not isinstance(result, dict) or result.get("abi0_verified") is not True or result.get("dual_tags_ok") is not True
                or result.get("missing_symbols")):
            return f"gate receipt {receipt_path} lacks ABI0 or dual tags for {asm_file}"
        if result.get("c2plan9_generated") and not record:
            return f"entry {symbol} requires --build-record for c2plan9 assembly"
    else:
        result = _receipt_asm_result(receipt, asm_file, project_root)
    checked = (result or {}).get("checked_symbols")
    if not isinstance(checked, list) or symbol not in checked:
        return f"gate receipt {receipt_path} has no result for entry {symbol} in {asm_file or '<no asm file>'}"
    if not record:
        return None
    wanted = str(record.get("sha256") or "")
    if not any(isinstance(item, dict) and str(item.get("sha256")) == wanted for item in receipt.get("build_records") or []):
        return (
            f"gate receipt {receipt_path} was produced for another build: it does not reference build record "
            f"{record.get('path')} (recorded {wanted[:12]}); rerun go_verify_gate.py pkg with the current build records"
        )
    return None


def _mapping_asm_path(item: Dict[str, Any], t: Dict[str, Any], project_root: Optional[Path]) -> Optional[Path]:
    """入口映射对应的汇编文件：优先映射里记下的输出路径。"""
    key = item.get("target_key") or {}
    asm = str(key.get("asm_file") or item.get("asm_file") or t.get("arm64_file") or "")
    if not asm:
        return None
    path = Path(asm)
    return path if path.is_absolute() else (project_root / path if project_root else None)


def _mapping_sources(item: Dict[str, Any]) -> set:
    """一个映射覆盖的源符号：记录里的来源键加上登记时列出的来源。"""
    return {str(key.get("symbol")) for key in item.get("source_keys") or []} | {
        str(symbol).lstrip("·") for symbol in item.get("sources") or []
    }


def _is_c2plan9_route(route: str) -> bool:
    return any(key in (route or "").lower() for key in C2PLAN9_ROUTE_KEYS)


def _require_registration_evidence(args: argparse.Namespace) -> None:
    """c2plan9 路线的完成项登记必须带齐来源、构建记录与同包回执；缺一项就拒绝，不改动状态。"""
    generated = bool(getattr(args, "c2plan9_generated", False)) or _is_c2plan9_route(args.route)
    if not (generated and args.status == "done"):
        return
    missing = [
        message for present, message in (
            (getattr(args, "source_symbol", None), "--source-symbol (the source symbols this entry implements; repeatable)"),
            (getattr(args, "build_record", None), "--build-record (written by c2plan9.py --batch ... --build-record)"),
            (getattr(args, "gate_receipt", None), "--gate-receipt (the go_verify_gate.py pkg receipt that verified this entry)"),
        ) if not present
    ]
    if missing:
        raise ValueError(f"entry {args.symbol}: a c2plan9-generated entry is registered with " + "; ".join(missing))


def _record_symbol_mapping(
    t: Dict[str, Any],
    args: argparse.Namespace,
    record_info: Optional[Dict[str, Any]],
    sources: List[str],
) -> None:
    """把一个入口写进本文件的映射：来源只记本文件列出的子集，合并历史后安全边界必须一致。

    c2plan9 路线带构建记录时保存记录、回执的摘要与记录里的来源键；其他路线可以只按来源登记。
    """
    if not sources:
        return
    mapping = t.setdefault("symbol_map", {})
    previous = mapping.get(args.symbol) or {}
    merged = sorted(set(previous.get("sources") or []) | set(sources))
    boundaries = {_safety_boundary(symbol) for symbol in merged}
    if len(boundaries) > 1:
        raise ValueError(f"source symbols with different safety boundaries must not share one entry: {merged}")
    item: Dict[str, Any] = {
        **previous,
        "target": args.symbol,
        "route": args.route,
        "sources": merged,
        "status": args.status,
        "target_key": {"package": args.pkg, "asm_file": str(args.asm_file), "symbol": args.symbol},
        "updated_at": now_iso(),
    }
    if args.gate_receipt:
        item["gate_receipt"] = str(Path(args.gate_receipt).resolve())
        item["gate_receipt_sha256"] = _sha256_cached(args.gate_receipt)
    if record_info is not None:
        variant = str(next((key.get("variant") for key in record_info.get("source_keys") or [] if key.get("variant")), ""))
        item.update({
            "build_record": record_info["path"],
            "build_record_sha256": record_info["sha256"],
            "plan_digest": record_info["plan_digest"],
            "materialize_record": record_info.get("materialize_record"),
            "batch_manifest": record_info.get("batch_manifest"),
            "source_keys": record_info.get("source_keys") or [],
            "assets_used": record_info.get("assets_used") or [],
        })
        item["target_key"]["variant"] = variant
    item["selected_isa"] = str(args.selected_isa or previous.get("selected_isa") or "").strip()
    mapping[args.symbol] = item


def _refresh_selected_isa_summary(t: Dict[str, Any]) -> None:
    """文件级档位只供展示，不得从拼接值推断某入口的实现。"""
    items = [item for item in (t.get("symbol_map") or {}).values()
             if not _is_na_route(item.get("route"))]
    if any("selected_isa" in item for item in items):
        t["selected_isa"] = ",".join(sorted({i["selected_isa"] for i in items if i.get("selected_isa")}))


def _entry_declared_isa(t: Dict[str, Any], entry: Optional[str]) -> str:
    """仅整份旧映射均无入口档位字段时读取历史文件级声明。"""
    mapping = t.get("symbol_map") or {}
    if any("selected_isa" in item for item in mapping.values() if not _is_na_route(item.get("route"))):
        return str((mapping.get(entry) or {}).get("selected_isa") or "").strip()
    return str(t.get("selected_isa") or "").strip()


def _preserve_legacy_evidence(t: Dict[str, Any]) -> None:
    """在新增或更新入口前归属旧证据。多个入口不得共享无明确归属的豁免。"""
    mapping = t.get("symbol_map") or {}
    migrated = [k for k, item in mapping.items() if not _is_na_route(item.get("route"))]
    legacy_isa = _entry_declared_isa(t, None)
    for name in migrated:
        item = mapping[name]
        item.setdefault("selected_isa", legacy_isa)
        for key in ("cutoff_applied", "exempt_reason", "regressed_unfixed"):
            if key not in item and (len(migrated) == 1 or key == "regressed_unfixed"):
                item[key] = t.get(key)
        for mode, bound in (t.get("abba") or {}).items():
            if bound.get("entry") == name:
                item.setdefault("abba", {}).setdefault(mode, bound)


def _update_entry_perf(item, args, metrics, evidence):
    if args.cutoff_applied:
        item["cutoff_applied"] = True
    if args.exempt_reason:
        item["exempt_reason"] = args.exempt_reason
    unresolved = metrics.get("regressed", item.get("regressed_unfixed"))
    item["regressed_unfixed"] = bool(unresolved and not item.get("cutoff_applied") and not item.get("exempt_reason"))
    if evidence:
        item.setdefault("abba", {}).update(evidence)


def _refresh_performance_summary(t: Dict[str, Any]) -> None:
    mapping = t.get("symbol_map") or {}
    items = [(k, v) for k, v in mapping.items() if not _is_na_route(v.get("route"))]
    if not items:
        return
    for key in ("cutoff_applied", "regressed_unfixed"):
        t[key] = any(v.get(key) for _, v in items)
    if len(items) == 1:
        item = items[0][1]
        t["exempt_reason"] = item.get("exempt_reason") or ""
        if item.get("abba"):
            t["abba"] = dict(item["abba"])
        else:
            t.pop("abba", None)
    else:
        t.pop("abba", None)
        t["exempt_reason"] = ", ".join(f"{k}: {v['exempt_reason']}" for k, v in sorted(items)
                                        if v.get("exempt_reason"))


def _performance_labels(t, key):
    """报告与门禁均只对有登记的入口说明处置，兼容文件级旧记录。"""
    tid = str(t.get("id") or "<unknown>")
    items = [(name, item) for name, item in (t.get("symbol_map") or {}).items()
             if not _is_na_route(item.get("route"))]
    labels = [f"{tid} entry {name}" for name, item in items if item.get(key)]
    if labels:
        return sorted(labels)
    if not t.get(key) or (key == "cutoff_applied" and len(items) > 1):
        return []
    return [tid]


def _refresh_target_status(
    t: Dict[str, Any], project_root: Optional[Path] = None, *, covered: Optional[set] = None,
) -> None:
    """混合包传入同轮核验的交付与处置并集，普通目标沿用记录链校验。"""
    if t.get("status") in ("na", "pending", PERF_JUSTIFIED_PURE_GO) or not (t.get("symbol_map") or t.get("source_dispositions")):
        return
    if covered is None:
        covered = _verified_delivery_sources(t, project_root, [])
    remaining = [symbol for symbol in t.get("symbols") or [] if str(symbol).lstrip("·") not in covered]
    if remaining:
        t["status"] = "in_progress"
        t["remaining_symbols"] = remaining
    else:
        t["status"] = "migrated"
        t.pop("remaining_symbols", None)


def _is_avo_route(route: str) -> bool:
    """判断迁移路线名称是否属于 avo 生成器路径。"""
    r = (route or "").strip().lower()
    return r == "avo" or "avo" in r


def _is_skill_builtin_locked(doc: Dict[str, Any]) -> bool:
    """判断当前状态是否已锁定为 perf-kernel 或 skill-builtin 路线。"""
    decs = doc.get("decisions") or {}
    gr = str((decs.get("generator_route") or decs.get("dep_generator_route") or {}).get("choice", "")).strip()
    return doc.get("track") == "perf-kernel" or gr == "skill-builtin"


def _inspect_asm_artifact(asm_path: Path) -> Dict[str, bool]:
    """检查 arm64 汇编产物的存在性、生成器头部标记、双构建标签与 TEXT 符号。"""
    if not asm_path.is_file():
        return {
            "exists": False,
            "c2plan9_generated": False,
            "asm2arm_generated": False,
            "avo_generated": False,
            "dual_tags_ok": False,
            "has_text_symbol": False,
        }
    txt = asm_path.read_text(encoding="utf-8", errors="ignore")
    info = inspect_asm_header(txt)
    return {
        "exists": True,
        "c2plan9_generated": bool(info["c2plan9_generated"]),
        "asm2arm_generated": bool(info["asm2arm_generated"]),
        "avo_generated": bool(info["avo_generated"]),
        "dual_tags_ok": bool(info["dual_tags_ok"]),
        "has_text_symbol": bool(info["has_text_symbol"]),
    }


def _match_target_idx(targets: List[Dict[str, Any]], query: str, pkg_hint: str = "", sym_hint: str = "") -> Optional[int]:
    """按目标 ID/文件路径精确匹配、子串匹配或包与符号提示查找 required_targets 索引。"""
    if query:
        q = query.strip()
        for idx, t in enumerate(targets):
            if t.get("id") == q or t.get("asm_file") == q:
                return idx
        for idx, t in enumerate(targets):
            if q in str(t.get("id", "")) or q in str(t.get("asm_file", "")):
                return idx
    if pkg_hint:
        pkg_matches = [idx for idx, t in enumerate(targets) if t.get("package") == pkg_hint]
        if len(pkg_matches) == 1:
            return pkg_matches[0]
        if sym_hint:
            syms = {s.strip().lstrip("·") for s in sym_hint.split(",") if s.strip()}
            for idx in pkg_matches:
                t_syms = {str(s).lstrip("·") for s in targets[idx].get("symbols", [])}
                if syms & t_syms:
                    return idx
    return None


def cmd_init(args: argparse.Namespace) -> int:
    """初始化 migration_state.json 并记录阶段 1 开始时间。"""
    doc: Dict[str, Any] = {
        "schema_version": 5,
        "phase_scheme": PHASE_SCHEME,
        "source_root": str(args.source_root),
        "task_id": str(args.task_id or Path(args.work_dir).name),
        "work_dir": str(args.work_dir),
        "created_at": now_iso(),
        "track": None,
        "phases": {"1": {"start": now_iso()}},
        "decisions": {},
        "required_targets": [],
        "accel_tag_targets": [],
        "switch_items": [],
        "entries": [],
        "fixes": [],
        "build": {},
        "delivery": {},
    }
    save_state(args.work_dir, doc)
    print(str(state_path(args.work_dir)))
    return 0


def _require_delivery_artifacts(work_dir: Path) -> None:
    """校验阶段 6 交付所需的总结报告与补丁文件均已存在，缺失时抛出 ValueError。"""
    missing = [
        name for name in ("migration_summary_report.md", "migration.patch")
        if not (work_dir / "reports" / name).is_file()
    ]
    if missing:
        raise ValueError(
            "阶段 6 cannot be closed before delivery artifacts exist: "
            + ", ".join(f"reports/{m}" for m in missing)
            + " (run state_manager.py render, then migration_workspace.py patch)"
        )


def _state_project_root(doc: Dict[str, Any]) -> Optional[Path]:
    """状态文件对应的工作副本；映射核验用它解析相对的汇编路径。

    工作副本按基线记录或 `$WORK_DIR/source` 定位。两处都没有时退回状态里记录的源码根：汇编不在那里，
    核验会按“找不到生成汇编”报告，而不是悄悄通过。
    """
    work_dir = str(doc.get("work_dir") or "")
    if work_dir and Path(work_dir).is_dir():
        root = default_project_root(Path(work_dir))
        if root.is_dir():
            return root
    source_root = str(doc.get("source_root") or "")
    return Path(source_root) if source_root and Path(source_root).is_dir() else None


def _record_phase_event(phases: Dict[str, Any], ph_id: str, event: str, at: str) -> bool:
    """写入阶段时间戳，返回是否写入。重跑确认、重复登记或回头返工都不得改动已经生效的阶段边界。

    开始时间以首次登记为准，中止之后重新开始的除外。结束时间在后面的阶段开始之前可以顺延，之后保持不变，
    返工耗时计入当时所在的阶段，各阶段区间才不会重叠。
    """
    ph = phases.setdefault(ph_id, {})
    if event == "start":
        started = str(ph.get("start") or "")
        kept = bool(started) and str(ph.get("abort") or "") < started
    elif event == "end":
        later = PHASE_IDS[PHASE_IDS.index(ph_id) + 1:]
        kept = bool(ph.get("end")) and any((phases.get(item) or {}).get("start") for item in later)
    else:
        kept = False
    if not kept:
        ph[event] = at
    return not kept


def cmd_phase(args: argparse.Namespace) -> int:
    """记录指定阶段的 start/end/abort 时间戳；阶段 6 结束前强制校验交付物与门禁状态。"""
    doc = load_state(args.work_dir)
    ph_id = str(args.phase)
    if ph_id not in PHASE_IDS:
        raise ValueError(f"Unknown phase id {ph_id!r}; expected one of {', '.join(PHASE_IDS)}")
    if ph_id == DELIVERY_PHASE and args.event == "end":
        _require_delivery_artifacts(args.work_dir)
        _require_csrc_manifest(args.work_dir, doc.get("required_targets") or [], _state_project_root(doc))
        bypass = doc.get("partial_bypass") or {}
        if bypass:
            used = ", ".join(f"{action}@{at}" for action, at in sorted(bypass.items()))
            raise ValueError(
                f"最终交付被拒绝：本次迁移用过 --allow-partial 绕过门禁（{used}）。"
                "请在门禁通过后重新执行 render 与 patch（不带 --allow-partial），再闭合阶段 6。"
            )
    recorded = _record_phase_event(doc["phases"], ph_id, args.event, now_iso())
    save_state(args.work_dir, doc)
    if not recorded:
        print(json.dumps({"phase": ph_id, "event": args.event, "recorded": False,
                          "kept": doc["phases"][ph_id][args.event]}, ensure_ascii=False))
    return 0


def cmd_set_track(args: argparse.Namespace) -> int:
    """更新迁移主路线并执行不可违规退回 lightweight 或未经确认切入 generator 的限制。"""
    doc = load_state(args.work_dir)
    has_actionable = any(t.get("kernel_kind") != "hw-probe" for t in doc.get("required_targets", []))
    if has_actionable and args.track == "lightweight":
        raise ValueError("Forbidden: actionable amd64 Plan 9 asm targets exist; cannot switch track to lightweight")
    if args.track == "generator":
        gr = str(((doc.get("decisions") or {}).get("generator_route") or {}).get("choice", "")).strip()
        if gr not in ("avo", "sonic-native"):
            raise ValueError(
                "Forbidden: cannot switch to generator track without user-confirmed "
                "`generator_route=avo|sonic-native` decision"
            )
    doc["track"] = args.track
    if args.reason:
        doc["track_reason"] = args.reason
    save_state(args.work_dir, doc)
    return 0


def cmd_decision(args: argparse.Namespace) -> int:
    """登记单条阶段 3 用户决策，并同步写入其别名键以兼容多处查询。"""
    doc = load_state(args.work_dir)
    if args.id == "dep_sonic_native_mode":
        args.choice = str(args.choice or "").strip().lower()
        if args.choice not in SONIC_MODE_CHOICES:
            raise ValueError("dep_sonic_native_mode 只接受 --choice jit|sl|per_entry")
    entry = {
        "choice": args.choice,
        "note": args.note or "",
        "question": getattr(args, "question", "") or "",
        "recorded_at": now_iso(),
    }
    doc["decisions"][args.id] = entry
    alias = DECISION_ALIASES.get(args.id)
    if alias:
        doc["decisions"][alias] = dict(entry)
    save_state(args.work_dir, doc)
    return 0


def _collect_combined_decisions(doc: Dict[str, Any], dec_map: Dict[str, str]) -> Dict[str, str]:
    """合并状态中已有用户决策与本次命令行传入决策，并展开双向别名映射。"""
    existing: Dict[str, str] = {}
    for dk, dv in (doc.get("decisions") or {}).items():
        if dk in ("arm64_asm_policy", "confirm_proceed") or not isinstance(dv, dict):
            continue
        ch = str(dv.get("choice", "")).strip()
        if ch:
            existing[dk] = ch
            alias = DECISION_ALIASES.get(dk)
            if alias and alias not in existing:
                existing[alias] = ch
    combined = dict(existing)
    for dk, dv in dec_map.items():
        combined[dk] = dv
        alias = DECISION_ALIASES.get(dk)
        if alias:
            combined[alias] = dv
    return combined


def _resolve_confirm_track(
    req_track: str,
    routing: Dict[str, Any],
    blockers: List[str],
    gens: Dict[str, Any],
    actionable_files: List[Dict[str, Any]],
    combined: Dict[str, str],
) -> Tuple[str, bool, str]:
    """解析阶段 3 最终迁移路线，校验生成器路线冲突并返回 (track, needs_gen_choice, gen_choice)。"""
    has_avo = bool(gens.get("avo"))
    has_sonic = bool(gens.get("sonic_native"))
    needs_gen_choice = ("generator_route_choice" in blockers) or has_sonic or (bool(actionable_files) and has_avo)
    gen_choice = ""
    if needs_gen_choice:
        gen_choice = combined.get("generator_route") or combined.get("dep_generator_route") or ""
        if gen_choice not in VALID_GENERATOR_ROUTES:
            raise ValueError(
                "Confirmation required: project contains avo/Sonic generator(s); ask user in 阶段 3 "
                "and pass --decision generator_route=avo|skill-builtin|sonic-native|skip_sonic_native"
            )
        if gen_choice == "skip_sonic_native":
            # 不走 Sonic Native：路线只由剩下的 Plan 9 迁移对象决定，一个都没有才退回轻量路线。
            track = "perf-kernel" if _non_sonic_native_actionable(actionable_files) else "lightweight"
            if req_track in ("generator", "lightweight", "perf-kernel") and req_track != track:
                raise ValueError(
                    f"Conflict: --decision generator_route=skip_sonic_native resolves to --track {track} "
                    f"(use --track auto or --track {track})"
                )
        elif gen_choice == "skill-builtin":
            if req_track == "generator":
                raise ValueError(
                    "Conflict: --decision generator_route=skill-builtin conflicts with --track generator "
                    "(use --track auto or --track perf-kernel)"
                )
            track = "perf-kernel"
        else:
            if req_track == "perf-kernel":
                raise ValueError(
                    f"Conflict: --decision generator_route={gen_choice} conflicts with --track perf-kernel "
                    "(use --track auto or --track generator)"
                )
            track = "generator"
    elif req_track == "auto":
        track = str(routing.get("recommended_track") or ("perf-kernel" if actionable_files else "lightweight"))
    else:
        track = req_track
    return track, needs_gen_choice, gen_choice


def _go_proxy_offline_decision(
    combined: Dict[str, str],
    decision_entries: Optional[Dict[str, Any]],
) -> Tuple[str, str]:
    """合并命令行 choice 与已登记决策 note，解析 env_go_proxy_offline 决策。"""
    raw_choice = str(combined.get("env_go_proxy_offline") or "").strip()
    entry = (decision_entries or {}).get("env_go_proxy_offline") if isinstance(decision_entries, dict) else None
    if "=" in raw_choice:
        return parse_go_proxy_offline_decision(raw_choice)
    if not raw_choice and isinstance(entry, dict):
        return parse_go_proxy_offline_decision(entry)
    note = entry.get("note") if isinstance(entry, dict) else ""
    return parse_go_proxy_offline_decision({"choice": raw_choice, "note": note})


def _nonempty_dir(path_text: str) -> bool:
    """判断路径是否为存在的非空目录；不可读时按无效处理。"""
    if not path_text:
        return False
    target = Path(path_text)
    try:
        return target.is_dir() and any(target.iterdir())
    except OSError:
        return False


def _validate_confirmation_blockers(
    blockers: List[str],
    combined: Dict[str, str],
    preflight: Dict[str, Any],
    actionable_files: List[Dict[str, Any]],
    track: str,
    decision_entries: Optional[Dict[str, Any]] = None,
) -> None:
    """校验 CGO 决策、禁止回退纯 Go 以及所有 preflight 阻塞项的决策与工具就绪状态。"""
    if "cgo_strategy_needed" in blockers and not (combined.get("cgo_strategy") or combined.get("dep_cgo_strategy")):
        raise ValueError(
            "Confirmation required: project contains CGO or standalone C/C++; ask user in 阶段 3 "
            "and pass --decision cgo_strategy=neon|ksl|disable|delegate|keep"
        )
    if _non_sonic_native_actionable(actionable_files) and track == "lightweight":
        raise ValueError(
            "Forbidden: project contains actionable amd64 Plan 9 asm file(s); "
            "--track lightweight / Go-source fallback is prohibited (use perf-kernel or generator)"
        )
    gate_failures: List[str] = []
    # 走 Sonic Native 又有需源码级适配的 C 源时，登记跳过必须写明跳过的 kernel 范围。
    if str(combined.get("generator_route") or combined.get("dep_generator_route") or "") == "sonic-native":
        gate_failures.extend(_sonic_mode_decision_problems(combined, preflight, decision_entries))
        adapt_files = _sonic_native_scope(preflight)["c_adapt_files"]
        for dec_id, choice in (("dep_native_c_delegation", "skip"), ("env_cpp_skill", "skip_cpp_skill")):
            if not adapt_files or str(combined.get(dec_id) or "") != choice:
                continue
            note = str(((decision_entries or {}).get(dec_id) or {}).get("note") or "").strip()
            if not note:
                gate_failures.append(
                    f"{dec_id}={choice} 与 generator_route=sonic-native 矛盾：{len(adapt_files)} 个 Sonic Native C 源"
                    f"需源码级适配（{', '.join(adapt_files[:5])}）；请登记 delegate 委托适配，"
                    f"或用 --note 显式写明本次跳过的 kernel 范围"
                )
    for blocker, dec_id in BLOCKER_DECISIONS.items():
        if blocker not in blockers:
            continue
        if blocker == "asm_arch_unconfirmed" and not _tool_ready(blocker, preflight):
            paths = _asm_unconfirmed_paths(preflight.get("project") or {})
            detail = f"（{', '.join(paths[:5])}）" if paths else ""
            gate_failures.append(
                f"{blocker}: 汇编构建判定仍未就绪{detail}。"
                "请用实际构建参数重跑 preflight_scan.py，确认所有文件的生效情况"
            )
            continue
        choice = str(combined.get(dec_id) or "").strip()
        if not choice:
            gate_failures.append(
                f"{blocker}: 未登记决策，运行 `state_manager.py decision --id {dec_id} --choice <option>`"
            )
            continue
        if choice in ABORT_CHOICES:
            gate_failures.append(f"{blocker}: 决策 {dec_id}={choice}，不得进入阶段 4")
            continue
        if blocker == "native_c_delegation" and choice not in ("delegate", "skip"):
            gate_failures.append(f"{dec_id}: 仅可委托适配或明确跳过该范围，收到 {choice}")
            continue
        if blocker == "missing_offline_gomodcache":
            kind, value = _go_proxy_offline_decision(combined, decision_entries)
            if kind == "goproxy":
                if not validate_goproxy_value(value):
                    gate_failures.append(
                        f"{blocker}: 已登记 {dec_id}=provide_goproxy，但未提供合法的代理 URL；"
                        "请用 --note <URL> 或 --decision env_go_proxy_offline=provide_goproxy=<URL> 提供"
                    )
            elif kind == "gomodcache":
                if not value or not _nonempty_dir(value):
                    gate_failures.append(
                        f"{blocker}: 已登记 {dec_id}=provide_gomodcache，但目录不存在或为空；"
                        "请用 --note <路径> 或 --decision env_go_proxy_offline=provide_gomodcache=<目录> 提供已预下载的离线 gomodcache 目录"
                    )
            elif kind == "retry_after_network":
                if not _tool_ready(blocker, preflight):
                    gate_failures.append(
                        f"{blocker}: 已登记 {dec_id}=retry_after_network，但 preflight.json 仍显示 Go 模块代理离线且无本地缓存；"
                        "请先重跑阶段 1 预检刷新 preflight.json"
                    )
            else:
                gate_failures.append(
                    f"{blocker}: 无效决策 {dec_id}={kind or choice}；"
                    "可选 provide_goproxy / provide_gomodcache / retry_after_network / abort"
                )
            continue
        if blocker in DECISION_ONLY_BLOCKERS or choice in SKIP_CHOICES.get(blocker, frozenset()):
            continue
        if not _tool_ready(blocker, preflight):
            gate_failures.append(
                f"{blocker}: 已登记 {dec_id}={choice}，但 preflight.json 显示工具仍未就绪；"
                "先跑 tool_installer.py 补装并登记后重跑预检（--stage-reports 1），或改登记显式跳过选项"
            )
    if gate_failures:
        raise ValueError("Confirmation blocked: " + " | ".join(gate_failures))


def _apply_sve_decision(combined: Dict[str, str], preflight: Dict[str, Any], preflight_path: Path) -> None:
    """将用户在阶段 3 确认的 SVE VL 决策写回 preflight.json，供后续构建与验证读取。"""
    sve_choice = combined.get("env_sve_vl") or ""
    if not sve_choice:
        return
    vl_bytes, neon_only = parse_sve_vl_choice(sve_choice)
    caps = preflight.setdefault("host", {}).setdefault("capabilities", {})
    if neon_only:
        caps["sve"] = False
        caps["sve_vl_bytes"] = None
        caps["sve_vl_bits"] = None
        caps["sve_vl_source"] = "user_decision(neon_only)"
    elif vl_bytes:
        caps["sve"] = True
        caps["sve_vl_bytes"] = vl_bytes
        caps["sve_vl_bits"] = vl_bytes * 8
        caps["sve_vl_source"] = "user_decision"
    if neon_only or vl_bytes:
        atomic_write_json(preflight_path, preflight, tmp_name=f".{preflight_path.name}.tmp")


def _apply_go_module_env_decision(
    doc: Dict[str, Any],
    combined: Dict[str, str],
    preflight: Dict[str, Any],
    preflight_path: Path,
) -> None:
    """将阶段 3 确认的 Go 模块代理或离线缓存决策写回 preflight.json，供构建脚本读取。"""
    kind, value = _go_proxy_offline_decision(combined, doc.get("decisions") or {})
    if not value:
        return
    gme = preflight.setdefault("host", {}).setdefault("go_module_env", {})
    effective = gme.setdefault("effective", {})
    if kind == "goproxy" and validate_goproxy_value(value):
        gme["mode"] = "user_decision"
        effective["goproxy"] = value
        if value == "off":
            effective["gosumdb"] = "off"
    elif kind == "gomodcache":
        if not _nonempty_dir(value):
            return
        gme["mode"] = "offline_cached"
        effective["gomodcache"] = str(Path(value).resolve())
        effective["cache_source"] = "user_decision"
    else:
        return
    atomic_write_json(preflight_path, preflight, tmp_name=f".{preflight_path.name}.tmp")


def _probe_failures(probes, project_root, work_dir, context):
    """按确认时的构建配置重读源码，拒绝空证明、部分匹配及旧的整文件标记。"""
    if not probes:
        return []
    ensure_plan9_analyzer()
    from plan9_api import verify_file_probes

    symbols = {path: row.get("text_symbols", row.get("symbols")) or [] for path, row in probes.items()}
    fresh = verify_file_probes(project_root, work_dir, symbols, context)
    failures = []
    for path, row in probes.items():
        result = fresh[path]
        old = row.get("non_amd64_go_impl") or []
        error = result.get("error")
        if not error and (old != result["implementations"] or result["inactive"] != (not old)):
            error = "build activity or ARM64 implementations changed"
        if error:
            failures.append(f"hw-probe {path}: {error}; rerun preflight and confirm")
    return failures


def _rebuild_required_targets(
    doc: Dict[str, Any],
    asm_files: List[Dict[str, Any]],
    na_map: Dict[str, str],
) -> List[Dict[str, Any]]:
    """结合 preflight 扫描结果与已有状态重建 required_targets 台账，仅允许 hw-probe 豁免。"""
    existing_by_id = {t.get("id"): t for t in doc.get("required_targets", []) if t.get("id")}
    targets: List[Dict[str, Any]] = []
    for f in asm_files:
        rel = str(f.get("path", ""))
        pkg = Path(rel).parent.as_posix() if "/" in rel else "."
        isa_tags = list(f.get("isa_tags") or ["SCALAR"])
        prev = existing_by_id.get(rel, {})

        kernel_kind = str(f.get("kernel_kind") or "compute-kernel")
        # 旧豁免不能把备注、性能与交付映射带入新目标。计算记录只有仍为计算时沿用。
        if (kernel_kind == "hw-probe" or prev.get("kernel_kind") == "hw-probe"
                or prev.get("status") == "na"):
            prev = {}
        has_fallback = bool(f.get("has_go_fallback", prev.get("has_go_fallback", False)))
        has_benchmarks = bool(f.get("pkg_benchmarks") or prev.get("has_benchmarks", False))
        fb_files = list(f.get("go_fallback_files") or prev.get("go_fallback_files") or [])

        status = prev.get("status") or "pending"
        route = prev.get("route", "")
        selected_isa = prev.get("selected_isa", "")
        exempt_reason = prev.get("exempt_reason") or ""

        matched_na_reason: Optional[str] = na_map.get(rel)
        if matched_na_reason is None:
            for pat, reason in na_map.items():
                if pat in rel:
                    matched_na_reason = reason
                    break

        non_amd64_impl = [str(x) for x in (f.get("non_amd64_go_impl") or [])]
        evidence_suffix = f"; non-amd64 Go implementation: {', '.join(non_amd64_impl)}" if non_amd64_impl else ""

        if matched_na_reason is not None:
            if kernel_kind != "hw-probe" or not matched_na_reason.strip():
                raise ValueError(
                    f"Forbidden: cannot exempt actionable amd64 Plan 9 target {rel} via --na "
                    "(only hw-probe is exempt; Go fallback is prohibited)"
                )
            status = route = selected_isa = "na"
            exempt_reason = matched_na_reason + evidence_suffix

        if status == "pending" and kernel_kind == "hw-probe" and non_amd64_impl:
            status = "na"
            route = "na"
            selected_isa = "na"
            exempt_reason = "empty hardware query with verified empty ARM64 implementation" + evidence_suffix
        # 续跑保留仍有效的关联和证据：来源已不在文件里的映射丢掉，其余按记录链重新判定完成状态。
        required = {str(x).lstrip("·") for x in f.get("text_symbols") or []}
        kept = {
            symbol: item for symbol, item in (prev.get("symbol_map") or {}).items()
            if _mapping_sources(item) & required
        }
        if prev.get("symbol_map") and not kept and status != "na":
            # 文件里的符号全换了：旧映射一条都不剩，整个文件回到待处理。
            status = "pending"

        targets.append({
            "id": rel,
            "package": pkg,
            "asm_file": rel,
            "symbols": list(f.get("text_symbols") or []),
            "lines": int(f.get("lines", 0)),
            "isa_tags": isa_tags,
            "kernel_kind": kernel_kind,
            "non_amd64_go_impl": non_amd64_impl,
            "has_go_fallback": has_fallback,
            "has_benchmarks": has_benchmarks,
            "go_fallback_files": fb_files,
            "covered": bool(prev.get("covered", False)),
            "profile_status": prev.get("profile_status", "pending"),
            "covering_benchmarks": list(prev.get("covering_benchmarks") or []),
            "cpu_pct": float(prev.get("cpu_pct", 0.0)),
            "status": status,
            "route": route,
            "selected_isa": selected_isa,
            "arm64_file": prev.get("arm64_file", ""),
            "generated_by": str(f.get("generated_by") or prev.get("generated_by") or ""),
            "avo_generated": bool(prev.get("avo_generated", False)),
            "c2plan9_generated": bool(prev.get("c2plan9_generated", False)),
            "asm2arm_generated": bool(prev.get("asm2arm_generated", False)),
            "operator_id": str(prev.get("operator_id") or ""),
            "abi0_verified": bool(prev.get("abi0_verified", False)),
            "dual_tags_ok": bool(prev.get("dual_tags_ok", False)),
            "regressed_unfixed": bool(prev.get("regressed_unfixed", False)),
            "cutoff_applied": bool(prev.get("cutoff_applied", False)),
            "exempt_reason": exempt_reason,
            "note": prev.get("note", ""),
        })
        for key in ("symbol_map", "pkg_receipt", "pkg_source_digest", "pkg_gate_elapsed_s", "abba", "fix_note"):
            if prev.get(key):
                targets[-1][key] = prev[key] if key != "symbol_map" else kept
        _refresh_selected_isa_summary(targets[-1])
        if any("regressed_unfixed" in item for item in kept.values()):
            _refresh_performance_summary(targets[-1])
        dispositions = {
            symbol: dict(rec) for symbol, rec in (prev.get("source_dispositions") or {}).items()
            if symbol in required
        }
        if dispositions:
            targets[-1]["source_dispositions"] = dispositions
        elif kept:
            _refresh_target_status(targets[-1], _state_project_root(doc))
    if any(t.get("source_dispositions") for t in targets):
        work = Path(doc["work_dir"])
        _review_dispositions({**doc, "required_targets": targets}, work, default_project_root(work))
    return targets


def _record_confirm_decisions(
    doc: Dict[str, Any],
    dec_map: Dict[str, str],
    combined: Dict[str, str],
    actionable_files: List[Dict[str, Any]],
) -> None:
    """将阶段 3 confirm 收集的决策与默认策略记录写入状态文档。"""
    for k, v in dec_map.items():
        prev = doc["decisions"].get(k)
        if isinstance(prev, dict) and str(prev.get("choice") or "").strip() == v:
            continue  # 选项没变：保留 decision 命令登记的备注与问题原文
        rec = {"choice": v, "note": CONFIRM_AUTO_NOTE, "recorded_at": now_iso()}
        doc["decisions"][k] = rec
        alias = DECISION_ALIASES.get(k)
        if alias:
            doc["decisions"][alias] = dict(rec)
    for k, alias in DECISION_ALIASES.items():
        if k in doc["decisions"] and alias not in doc["decisions"]:
            doc["decisions"][alias] = dict(doc["decisions"][k])
    doc["decisions"].setdefault(
        "arm64_asm_policy",
        {
            "choice": "mandatory-no-go-fallback" if actionable_files else "none",
            "note": "auto-locked from preflight",
            "recorded_at": now_iso(),
        },
    )
    # 到达这里说明所有 blocker 都已登记决策且必需工具已就绪（或已显式跳过）
    confirm_choice = "yes" if combined else "auto"
    doc["decisions"].setdefault(
        "confirm_proceed",
        {
            "choice": confirm_choice,
            "note": CONFIRM_AUTO_NOTE,
            "recorded_at": now_iso(),
        },
    )


def _plan9_target_files(proj: Dict[str, Any]) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """confirm 的汇编台账输入，全部消费入口共用 `amd64_target_state` 集中三态。

    只收两端完整 (T,F) 的迁移对象；hw-probe 条目保留（既有 na 证据与豁免路径不受
    影响）。历史 arm64/unknown/名义 amd64 与部分字段条目一律不进台账（不得变成
    AMD64 pending），保留在 preflight 可见清单与待确认链路。
    """
    files = proj.get("plan9_asm", {}).get("files", []) or []
    asm_files = [
        f for f in files
        if (amd64_target_state(f) == "target"
            or str(f.get("kernel_kind") or "compute-kernel") == "hw-probe")
        and not f.get("has_sibling_arm64") and f.get("path")
    ]
    actionable_files = [f for f in asm_files
                        if str(f.get("kernel_kind") or "compute-kernel") != "hw-probe"]
    return asm_files, actionable_files


def _is_sonic_native_file(f: Dict[str, Any]) -> bool:
    """判断预检文件条目是否属于 Sonic Native 生成范围（不进入 Plan 9 台账）。"""
    blob = str(f.get("generated_by") or "").lower()
    return "sonic" in blob or "asm2arm" in blob


def _non_sonic_native_actionable(actionable_files: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """滤掉 Sonic Native 生成的文件，剩下的才是必须走 Plan 9 路线的迁移对象。"""
    return [f for f in actionable_files or [] if not _is_sonic_native_file(f)]


def _scope_paths(values: Any) -> List[str]:
    """把预检里的路径条目（字符串或带 path 的对象）规范成去重排序的相对路径列表。"""
    out: List[str] = []
    for item in values or []:
        text = str(item.get("path") if isinstance(item, dict) else item or "").strip()
        if text:
            out.append(text)
    return sorted(set(out))


def _sonic_mode_decision_problems(
    combined: Dict[str, str],
    preflight: Dict[str, Any],
    decision_entries: Optional[Dict[str, Any]],
) -> List[str]:
    """走 Sonic Native 路线时校验产物模式决策：决策本身须成立，且不与 loader 决策矛盾。

    预检没有给出 `sonic_native_mode`（旧版预检结果）时不校验，重跑预检后生效。
    """
    gens = (preflight.get("project") or {}).get("generators") or {}
    info = gens.get("sonic_native_mode")
    if not isinstance(info, dict):
        return []
    original = str(info.get("original_mode") or "unknown")
    choice = sonic_mode_choice(combined)
    problem = sonic_mode_decision_problem(original, choice, sonic_mode_note(decision_entries, choice))
    problems = [problem] if problem else []
    loader_choice = str(combined.get("dep_sonic_loader_switch") or "").strip()
    if choice in ("jit", "per_entry") and loader_choice == "fallback_sl_exception":
        problems.append(
            f"dep_sonic_native_mode={choice} 与 dep_sonic_loader_switch=fallback_sl_exception 矛盾："
            "JIT 产物需要目标架构可用的 loader"
        )
    return problems


def _sonic_original_mode(doc: Dict[str, Any], work_dir: Optional[Path]) -> str:
    """取预检判定的源架构原模式：优先用确认时写入状态的值，尚未确认时读任务目录里的预检结果。"""
    original = str((doc.get("sonic_native_scope") or {}).get("original_mode") or "")
    if original or work_dir is None:
        return original
    preflight = load_json_dict(work_dir / "reports" / "preflight.json") or {}
    gens = (preflight.get("project") or {}).get("generators") or {}
    return str((gens.get("sonic_native_mode") or {}).get("original_mode") or "")


def _sonic_entry_mode_problem(doc: Dict[str, Any], mode: str, work_dir: Optional[Path] = None) -> Optional[str]:
    """入口模式须与阶段 3 确认的产物模式一致；预检没有给出原模式（旧版预检结果）时不校验。"""
    original = _sonic_original_mode(doc, work_dir)
    if not original:
        return None
    decisions = doc.get("decisions") or {}
    choice = sonic_mode_choice(decisions)
    return (
        sonic_mode_decision_problem(original, choice, sonic_mode_note(decisions, choice))
        or sonic_mode_mismatch(choice, mode)
    )


def _sonic_native_scope(preflight: Dict[str, Any]) -> Dict[str, Any]:
    """汇总预检划定的 Sonic Native 范围，供阶段 4 顺序校验与阶段 5 门禁独立消费。"""
    proj = preflight.get("project") or {}
    cgo = proj.get("cgo") or {}
    own = proj.get("file_ownership") or {}
    gens = proj.get("generators") or {}
    loader = gens.get("sonic_loader") or {}
    return {
        "original_mode": str((gens.get("sonic_native_mode") or {}).get("original_mode") or ""),
        "c_files": _scope_paths(cgo.get("sonic_native_c_files") or own.get("sonic_native_c")),
        "c_adapt_files": _scope_paths(cgo.get("sonic_native_c_adapt_files") or own.get("sonic_native_c_adapt")),
        "asm_files": _scope_paths((proj.get("plan9_asm") or {}).get("sonic_native_asm_files")
                                 or own.get("sonic_native_asm")),
        "loader_needs_switch": bool(gens.get("sonic_native") and loader.get("needs_switch_review")),
    }


def cmd_confirm(args: argparse.Namespace) -> int:
    """执行阶段 3 条件确认：校验阻塞项、锁定路线、生成目标与加速标签台账并推进至阶段 4。"""
    doc = load_state(args.work_dir)
    preflight = json.loads(args.preflight.read_text(encoding="utf-8"))
    proj = preflight.get("project", {})
    routing = preflight.get("routing") or proj.get("routing") or {}
    blockers = list(routing.get("confirmation_blockers") or [])
    if "asm_arch_unconfirmed" not in blockers and _asm_unconfirmed_paths(proj):
        blockers.append("asm_arch_unconfirmed")
    gens = proj.get("generators") or {}

    if "no_go_sources" in blockers:
        raise ValueError("Forbidden: preflight reported no_go_sources; abort Go migration")

    # 台账输入走共享路径 _plan9_target_files（amd64_target_state 集中三态）。
    asm_files, actionable_files = _plan9_target_files(proj)
    dec_map = _parse_kv_list(args.decision)
    if "dep_sonic_native_mode" in dec_map:
        dec_map["dep_sonic_native_mode"] = dec_map["dep_sonic_native_mode"].lower()
    combined = _collect_combined_decisions(doc, dec_map)
    req_track = getattr(args, "track", "auto") or "auto"

    track, needs_gen_choice, gen_choice = _resolve_confirm_track(
        req_track, routing, blockers, gens, actionable_files, combined
    )
    _validate_confirmation_blockers(
        blockers, combined, preflight, actionable_files, track, doc.get("decisions") or {}
    )

    doc["track"] = track
    if args.reason:
        doc["track_reason"] = args.reason
    elif needs_gen_choice:
        rec_track = str(routing.get("recommended_track") or "")
        base_reason = str(routing.get("reason") or "")
        if rec_track and track != rec_track:
            doc["track_reason"] = (
                f"User confirmed generator_route={gen_choice} -> track={track} "
                f"(overriding preflight recommendation {rec_track})"
            )
        else:
            doc["track_reason"] = (
                f"User confirmed generator_route={gen_choice} -> track={track}"
                + (f" ({base_reason})" if base_reason else "")
            )
    else:
        doc["track_reason"] = str(routing.get("reason") or "")

    _record_confirm_decisions(doc, dec_map, combined, actionable_files)
    _apply_sve_decision(combined, preflight, args.preflight)
    _apply_go_module_env_decision(doc, combined, preflight, args.preflight)
    # 确认时的汇编判定上下文入档：验收端据此核对与实际构建输入是否矛盾。
    judgment_context = (proj.get("plan9_asm") or {}).get("constraint_context") or {}
    same_context = bool(judgment_context.get("classified")) and doc.get("asm_judgment_context") == judgment_context
    if judgment_context:
        doc["asm_judgment_context"] = judgment_context
    else:
        doc.pop("asm_judgment_context", None)
    probes = {f["path"]: f for f in asm_files if f.get("kernel_kind") == "hw-probe"}
    failures = _probe_failures(probes, _state_project_root(doc), args.work_dir, judgment_context)
    if failures:
        raise ValueError("; ".join(failures))
    targets = _rebuild_required_targets(doc, asm_files, _parse_kv_list(args.na))
    doc["required_targets"] = targets

    # 改完标签后文件可能退出候选，仍要重验。构建条件改变时，原处置和备注都须重新确认。
    prior = _accel_index(doc.get("accel_tag_targets", []))
    current = _accel_index((proj.get("build_tags") or {}).get("missing_arm64_accel_files", []))
    accels = [
        _accel_ledger_entry(path, list(item.get("tags") or []), prior.get(path, {}) if same_context else {})
        for path, item in {**prior, **current}.items()
    ]
    doc["accel_tag_targets"] = accels
    doc["sonic_native_scope"] = _sonic_native_scope(preflight)

    now = now_iso()
    phases = doc["phases"]
    prev_ts = doc.get("created_at") or now
    for idx, ph_id in enumerate(("1", "2", "3")):
        ph = phases.setdefault(ph_id, {})
        if not ph.get("start"):
            ph["start"] = prev_ts
        if not ph.get("end"):
            nxt = phases.get(("2", "3", "4")[idx]) or {}
            ph["end"] = _clamp_phase_ts(nxt.get("start"), ph.get("start"), now) or now
        prev_ts = ph.get("end") or now
    _record_phase_event(phases, "3", "end", now)
    phases.setdefault("4", {}).setdefault("start", now)

    save_state(args.work_dir, doc)
    print(json.dumps({
        "track": doc["track"],
        "arm64_asm_policy": doc["decisions"]["arm64_asm_policy"]["choice"],
        "required_targets": len(targets),
        "pending_targets": sum(1 for t in targets if t["status"] == "pending"),
        "accel_tag_targets": len(accels),
    }, ensure_ascii=False, indent=2))
    return 0


def _target_sort_key(t: Dict[str, Any]) -> Tuple[float, int, int, str]:
    """按 CPU 占比、是否含 SIMD 指令、代码行数降序及目标 ID 升序生成排序键。"""
    has_simd = 1 if any(x in ("SSE", "AVX2", "AVX512", "CRC32", "AES_CRYPTO") for x in (t.get("isa_tags") or [])) else 0
    return (-float(t.get("cpu_pct", 0.0)), -has_simd, -int(t.get("lines", 0)), str(t.get("id", "")))


def cmd_prioritize(args: argparse.Namespace) -> int:
    """结合性能采样报告与手工权重对 required_targets 排序并落盘。"""
    doc = load_state(args.work_dir)
    targets: List[Dict[str, Any]] = doc["required_targets"]
    weights: Dict[str, float] = {}

    if args.profile_report and args.profile_report.is_file():
        rep = json.loads(args.profile_report.read_text(encoding="utf-8"))
        rep_targets = rep.get("targets") if isinstance(rep, dict) else {}
        if isinstance(rep_targets, dict):
            for tid, info in rep_targets.items():
                idx = _match_target_idx(targets, str(tid))
                if idx is None or not isinstance(info, dict):
                    continue
                t = targets[idx]
                t["cpu_pct"] = float(info.get("cpu_pct", 0.0))
                t["has_benchmarks"] = bool(info.get("has_benchmarks", False))
                covered = bool(info.get("covered", False))
                pstatus = str(info.get("profile_status") or ("covered" if covered else "unprofiled"))
                benches = [str(b) for b in (info.get("covering_benchmarks") or []) if b]
                t["covered"] = covered
                t["profile_status"] = pstatus
                t["covering_benchmarks"] = benches

    for k, v in _parse_kv_list(args.target).items():
        weights[k] = float(v)

    for key, pct in weights.items():
        idx = _match_target_idx(targets, key)
        if idx is not None:
            targets[idx]["cpu_pct"] = pct

    targets.sort(key=_target_sort_key)
    now = now_iso()
    phases = doc["phases"]
    ph4 = phases.setdefault("4", {})
    ph4.setdefault("start", (phases.get("3") or {}).get("end") or now)
    save_state(args.work_dir, doc)
    print(json.dumps(
        [
            {
                "id": t["id"],
                "cpu_pct": t["cpu_pct"],
                "lines": t["lines"],
                "status": t["status"],
                "covered": bool(t.get("covered", False)),
                "profile_status": t.get("profile_status", "pending"),
                "has_go_fallback": bool(t.get("has_go_fallback", False)),
                "exempt_reason": t.get("exempt_reason", ""),
            }
            for t in targets
        ],
        ensure_ascii=False, indent=2,
    ))
    return 0


def cmd_next_batch(args: argparse.Namespace) -> int:
    """按包粒度领取下一批待迁移目标并置为 in_progress，跳过已有进行中任务的包。"""
    doc = load_state(args.work_dir)
    targets = doc.get("required_targets", [])
    active_pkgs = {t.get("package") for t in targets if t.get("status") == "in_progress"}
    pending = [t for t in targets if t.get("status") == "pending"]
    pending.sort(key=_target_sort_key)

    pkg_groups: Dict[str, List[Dict[str, Any]]] = {}
    for t in pending:
        pkg = t.get("package") or "."
        if pkg in active_pkgs:
            continue
        pkg_groups.setdefault(pkg, []).append(t)

    batch: List[Dict[str, Any]] = []
    package_batches: List[Dict[str, Any]] = []
    limit = max(1, int(args.max_parallel))
    for pkg, group in list(pkg_groups.items())[:limit]:
        for t in group:
            t["status"] = "in_progress"
            batch.append(t)
        active_pkgs.add(pkg)
        package_batches.append({
            "package": pkg,
            "target_ids": [t["id"] for t in group],
            "target_count": len(group),
            "targets": group,
        })

    if batch:
        doc["phases"].setdefault("4", {}).setdefault("start", now_iso())
        save_state(args.work_dir, doc)

    remaining_pending = sum(1 for t in targets if t.get("status") == "pending")
    in_progress_count = sum(1 for t in targets if t.get("status") == "in_progress")
    pending_accel = [a for a in doc.get("accel_tag_targets", []) if a.get("status") == "pending"]
    print(json.dumps({
        "batch": batch,
        "package_batches": package_batches,
        "remaining_pending": remaining_pending,
        "in_progress_count": in_progress_count,
        "pending_accel_tags": pending_accel,
    }, ensure_ascii=False, indent=2))
    return 0


def _accel_index(items: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """路径是预检、登记和复验的共同键，构造索引时不得吞掉重复项。"""
    if not isinstance(items, list):
        raise ValueError("expected a list of acceleration tag records")
    index = {}
    for item in items:
        rel = item.get("path") if isinstance(item, dict) else None
        if (not isinstance(rel, str) or not rel or rel == "." or Path(rel).is_absolute()
                or ".." in Path(rel).parts or "\\" in rel or Path(rel).as_posix() != rel):
            raise ValueError(f"accel_tag_target {rel!r}: requires a canonical package-relative POSIX path")
        if rel in index:
            raise ValueError(f"duplicate accel_tag_target path: {rel}")
        index[rel] = item
    return index


def _accel_preflight_candidates(work_dir: Path) -> Dict[str, Dict[str, Any]]:
    project = load_json_dict(work_dir / "reports" / "preflight.json").get("project") or {}
    return _accel_index((project.get("build_tags") or {}).get("missing_arm64_accel_files", []))


def _accel_ledger_entry(path: str, tags: List[str], prev: Dict[str, Any]) -> Dict[str, Any]:
    """合成一条加速标签台账项；skipped 保留登记时已确认的两端活动性供验收比对。

    活动性布尔只从既有台账继承（不透传本次预检的新分类，避免用当前分类洗掉
    登记时的证据）；缺失时保持缺省，验收按未记录证据处理。
    """
    entry: Dict[str, Any] = {
        "path": path,
        "tags": tags,
        "status": prev.get("status", "pending"),
        "note": prev.get("note", ""),
    }
    for key in ("amd64_active", "arm64_active"):
        if type(prev.get(key)) is bool:
            entry[key] = prev[key]
    return entry


def cmd_accel_tag(args: argparse.Namespace) -> int:
    """更新纯 Go 加速标签修复状态：优先精确匹配路径，无精确匹配时仅允许唯一子串命中。

    不创建新项：候选清单只由预检与确认生成，未登记路径、空路径与歧义子串一律拒绝。
    skipped 必须给出具体非空理由（活动文件、另一实现、验证命令与依据），且当前预检
    已完成该文件的构建活动性分类；分类未完成的未决项保留 pending 待复核，不得跳过。
    done 的两端生效性由 gate 按当前源文件重判定，登记时不复用旧结论。
    登记整体覆盖旧状态与旧备注（不合并），避免跳过理由残留在 done 项上。
    """
    path = str(args.path or "").strip()
    if not path:
        raise ValueError("accel-tag requires a non-empty --path (exact package-relative path preferred)")
    doc = load_state(args.work_dir)
    accels = _accel_index(doc.get("accel_tag_targets", []))
    candidates = _accel_preflight_candidates(args.work_dir)
    matches = [path] if path in accels else [p for p in accels if path in p]
    if len(matches) > 1:
        raise ValueError(
            f"Ambiguous --path {path!r} matched multiple accel_tag_targets ({', '.join(matches)}); pass an exact path"
        )
    if not matches:
        raise ValueError(
            f"Unknown --path {path!r}: no exact or unique-substring match in accel_tag_targets; "
            "accel-tag never creates items (rerun preflight and confirm to populate candidates)"
        )
    target = accels[matches[0]]
    confirmed_activity: Dict[str, bool] = {}
    if args.status == "skipped":
        if not str(args.note or "").strip():
            raise ValueError(
                "accel-tag --status skipped requires a specific non-empty --note documenting the "
                "active file, the other implementation, the verification command and the basis"
            )
        record = candidates.get(matches[0])
        if record is None:
            raise ValueError(
                f"--path {target.get('path')!r} is not listed in the current preflight "
                "missing_arm64_accel_files; rerun preflight and confirm before skipping"
            )
        if type(record.get("amd64_active")) is not bool or type(record.get("arm64_active")) is not bool:
            raise ValueError(
                f"--path {target.get('path')!r} has no classified build activity in the current preflight "
                "(tools missing or classify failed); the undecided item stays pending for re-review"
            )
        # 登记即固化当前预检的两端活动性作为已确认证据：验收按当前源码重分类并与此比对，
        # 正文或标签被改导致活动性变化时不得沿用旧结论。
        confirmed_activity = {"amd64_active": record["amd64_active"], "arm64_active": record["arm64_active"]}
    target["status"] = args.status
    target["note"] = str(args.note or "")
    target.pop("amd64_active", None)
    target.pop("arm64_active", None)
    target.update(confirmed_activity)
    save_state(args.work_dir, doc)
    return 0


def _merge_note(old_note: str, new_note: str, replace: bool) -> str:
    """合并备注文本；默认保护较长的已有说明不被短状态更新覆盖。"""
    if replace:
        return new_note
    if not new_note:
        return old_note
    if not old_note or new_note == old_note:
        return new_note
    # 保护较长的既有说明，避免被简短的状态备注直接覆盖
    if len(new_note) < len(old_note):
        return f"{old_note} | {new_note}"
    return new_note


ACCEPTED_SELECTION_REASONS = ("strict_win", "geomean_win_with_micro_outlier")
VECTOR_ISA_TAGS = ("SSE", "AVX2", "AVX512")
DEFAULT_ABBA_NOISE_BAND = 0.03
# 交付策略：`strict` 强制汇编交付，`perf-first` 允许在证据齐全时登记 `perf-justified-pure-go`。
DELIVERY_POLICIES = ("strict", "perf-first")
POLICY_DECISION = "delivery_policy"
PERF_JUSTIFIED_PURE_GO = "perf-justified-pure-go"
WHOLE_RANGE = "whole-range"


def delivery_policy(doc: Dict[str, Any]) -> str:
    """交付策略取自状态里的 `delivery_policy` 决策；没有登记或取值未知时按严格汇编模式。"""
    choice = str(((doc.get("decisions") or {}).get(POLICY_DECISION) or {}).get("choice") or "")
    return choice if choice in DELIVERY_POLICIES else "strict"


def _is_perf_justified(route: Any) -> bool:
    return str(route or "").strip().lower() == PERF_JUSTIFIED_PURE_GO


def _regression_scope(measurements: Any) -> str:
    """候选相对基线的退化范围由测速模块按长度画像判定；不可导入时记为未知。"""
    try:
        from plan9_verify_entries import regression_scope  # type: ignore

        return str(regression_scope(measurements) or "unknown")
    except (ImportError, ValueError, TypeError, AttributeError):
        return "unknown"


def _regressed_candidates(evidence: Dict[str, Any]) -> List[Dict[str, Any]]:
    """功能通过、实测过、在每个实测长度上都慢于基线的 ARM64 汇编候选。"""
    return [
        item for item in evidence.get("candidates") or []
        if item.get("functional") and item.get("regression_scope") == WHOLE_RANGE
    ]


def _candidate_digest(item: Dict[str, Any]) -> List[str]:
    return sorted(f"{entry.get('file')}:{entry.get('sha256')}" for entry in item.get("candidate") or [])


def perf_justified_problem(
    policy: str, evidence: Optional[Dict[str, Any]], signoff: Optional[Dict[str, Any]], label: str,
) -> Optional[str]:
    """`perf-justified-pure-go` 的三把锁，缺一把即阻断；放行时返回 None。

    - 交付策略是 `perf-first`；
    - 有一份 final ABBA 回执：功能通过的 ARM64 汇编候选在每个实测长度上都退化；
    - 有人工确认记录（`state_manager.py signoff --kind perf-justified-pure-go`）。
    """
    if policy != "perf-first":
        return (f"{label}: {PERF_JUSTIFIED_PURE_GO} needs delivery_policy perf-first "
                "(state_manager.py decision --id delivery_policy --choice perf-first)")
    if not evidence:
        return f"{label}: {PERF_JUSTIFIED_PURE_GO} needs a final ABBA receipt of a functionally passing ARM64 assembly candidate"
    if not _regressed_candidates(evidence):
        return f"{label}: no functionally passing ARM64 assembly candidate regressed over the whole measured range"
    if not signoff:
        return f"{label}: {PERF_JUSTIFIED_PURE_GO} needs a human confirmation (state_manager.py signoff --kind {PERF_JUSTIFIED_PURE_GO})"
    return signoff_complete(signoff)


def _retune_problem(evidence: Dict[str, Any], retune: Dict[str, Any]) -> Tuple[Optional[str], Dict[str, Any]]:
    """核对「调优后补交的一轮重测」，返回阻断原因与披露所需的证据。

    上一轮回执须仍在且未改，同一入口在上一轮已有功能通过、全区间退化的候选，候选文件摘要在两轮之间变过，
    本轮测量的就是当前交付的汇编文件。生成后手改 `.s` 另由生成记录的 `output.sha256` 校验拒绝。
    """
    label = f"Target {retune.get('label', '<unknown>')}"
    lineage = evidence.get("retune_of") or {}
    path = Path(str(lineage.get("receipt") or ""))
    if not lineage or not path.is_file():
        return (f"{label} lost to the pure Go baseline over the whole measured range without a retune and re-test; "
                "tune through C/ACLE, compile flags or c2plan9.py, rerun plan9_verify_entries.py quick-verify "
                "--retune-of <this results.json> and re-register the entry"), {}
    try:
        previous = _load_abba_receipt(str(path), "final")
    except (OSError, ValueError, TypeError) as exc:
        return f"{label} previous ABBA round is unreadable: {exc}", {}
    if lineage.get("sha256") != _sha256_cached(path):
        return f"{label} previous ABBA round {path} changed since the retune was recorded", {}
    before = next((item for item in previous["entries"]
                   if item["package_dir"] == evidence.get("package_dir") and item["entry"] == evidence.get("entry")), None)
    if before is None:
        return f"{label} previous ABBA round {path} does not cover this entry", {}
    current = {item["id"]: item for item in _regressed_candidates(evidence)}
    earlier = {item["id"]: item for item in _regressed_candidates(before)}
    changed = [ident for ident in sorted(current) if ident in earlier and _candidate_digest(current[ident]) != _candidate_digest(earlier[ident])]
    if not changed:
        return (f"{label} whole-range regression is not a retune: the candidate did not change since {path}, or the previous "
                "round was not a whole-range regression; tune through C/ACLE, compile flags or c2plan9.py and re-test"), {}
    measured = {entry.get("sha256") for ident in changed for entry in current[ident].get("candidate") or []}
    delivered = {digest for digest in retune.get("asm_digests") or [] if digest}
    if delivered and not measured & delivered:
        return f"{label} the re-test did not measure the current assembly file; rerun quick-verify on the delivered candidate", {}
    return None, {
        "changed": changed,
        "previous_receipt": str(path),
        "candidates": [
            {
                "id": ident, "tier": current[ident].get("tier"), "geomean_ratio": current[ident].get("geomean_ratio"),
                "regressed_lengths": sorted({point.get("length") for point in current[ident].get("length_profile") or []
                                             if point.get("effect") == "slower"}),
            }
            for ident in changed
        ],
    }


def _abba_noise_band() -> float:
    """读取 plan9_verify_entries.NOISE_BAND 噪声带阈值，不可导入时回退默认值。"""
    try:
        from plan9_verify_entries import NOISE_BAND  # type: ignore

        return float(NOISE_BAND)
    except (ImportError, ValueError, TypeError):
        return DEFAULT_ABBA_NOISE_BAND


def _norm_pkg(pkg: Any) -> str:
    """规范化 Go 包相对路径，去掉前后 `./` 与 `/`，空值统一为 `.`。"""
    return str(pkg or "").strip().lstrip("./").rstrip("/") or "."


def _abba_entry_summary(entry: Dict[str, Any]) -> Dict[str, Any]:
    """将单条 ABBA results.json 记录压缩为门禁与报告所需的摘要字段。"""
    variants = entry.get("variants") or {}
    selected = entry.get("selected")
    row = variants.get(selected) if isinstance(variants.get(selected), dict) else {}
    if entry.get("selected_tier") and row.get("tier") and entry["selected_tier"] != row["tier"]:
        raise ValueError(f"ABBA entry {entry.get('entry')} selected_tier disagrees with winner tier")
    vector_vs = entry.get("vector_vs_winner") or {}
    return {
        "entry": str(entry.get("entry") or ""),
        "package_dir": _norm_pkg(entry.get("package_dir")),
        "baseline": entry.get("baseline"),
        "selected": selected,
        "selected_tier": entry.get("selected_tier") or row.get("tier"),
        "selection_reason": entry.get("selection_reason") or row.get("selection_reason"),
        "geomean_ratio": row.get("geomean_ratio"),
        "micro_regressions": list(row.get("micro_regressions") or entry.get("micro_regressions") or []),
        "input_focus": entry.get("input_focus"),
        "short_regressions": list(row.get("short_regressions") or []),
        "workloads": len(row.get("measurements") or {}),
        "perf_compared": any(
            isinstance(v, dict) and bool(v.get("measurements")) for v in variants.values()
        ),
        "functional": row.get("functional"),
        "adaptive_stop": (entry.get("adaptive_stopped") or {}).get("reason"),
        "scalar_beats_vector": any(
            bool(v.get("scalar_dominates")) for v in vector_vs.values() if isinstance(v, dict)
        ),
        "candidates": [
            {
                "id": ident, "tier": variant.get("tier"),
                "functional": variant.get("functional") == "passed",
                "measured": bool(variant.get("measurements")),
                "geomean_ratio": variant.get("geomean_ratio"),
                "regression_scope": _regression_scope(variant.get("measurements")) if variant.get("measurements") else "unknown",
                "length_profile": variant.get("length_profile") or [],
                "cutoff": variant.get("cutoff"),
                "candidate": list(variant.get("candidate") or []),
            }
            for ident, variant in variants.items()
            if isinstance(variant, dict) and ident != entry.get("baseline")
        ],
        "cutoff": entry.get("cutoff"),
        "segments": entry.get("segments"),
        "geomean_speed": entry.get("geomean_speed"),
    }


def _load_abba_receipt(path: str, mode: str) -> Dict[str, Any]:
    """登记、自动索引和交付复查共用同一份逐入口结果，拒绝模式不符或键重复。"""
    doc = load_json_dict(Path(path))
    entries = doc.get("entries")
    if not isinstance(entries, list) or not entries:
        raise ValueError(f"ABBA receipt {path!r} has no entries")
    if mode not in ("screen", "final") or doc.get("mode") != mode:
        raise ValueError(f"ABBA receipt {path!r} declares mode {doc.get('mode') or '<missing>'!r}, not {mode!r}")
    summaries = {}
    for entry in entries:
        if not isinstance(entry, dict) or not entry.get("entry"):
            raise ValueError(f"ABBA receipt {path!r} has an invalid entry")
        row = _abba_entry_summary(entry)
        key = (row["package_dir"], row["entry"])
        if key in summaries:
            raise ValueError(f"ABBA receipt {path!r} has duplicate entries for {key[0]}/{key[1]}")
        summaries[key] = {
            **row, "receipt": str(path), "mode": mode,
            "rounds": int(entry.get("rounds_run") or doc.get("rounds") or 0),
            "elapsed_s": float(entry.get("elapsed_s") or 0.0),
            "retune_of": doc.get("retune_of") or None,
        }
    total = sum(item["rounds"] for item in summaries.values())
    return {
        "receipt": str(path), "mode": mode, "rounds": total, "rounds_total": total,
        "rounds_per_entry": doc.get("rounds"), "spec_sha256": doc.get("spec_sha256"),
        "elapsed_s": round(sum(item["elapsed_s"] for item in summaries.values()), 1),
        "merged": bool(doc.get("merged")), "entries": list(summaries.values()),
        "retune_of": doc.get("retune_of") or None,
    }


def _abba_entry_evidence(summary: Dict[str, Any], pkg: str, name: str) -> Optional[Dict[str, Any]]:
    return next((e for e in summary["entries"] if e["entry"] == name and e["package_dir"] == pkg), None)


def _read_abba_receipts(values: Optional[List[str]]) -> Dict[str, Dict[str, Any]]:
    """解析可重复的 `--abba-receipt <mode>=<results.json>` 参数为按模式索引的摘要字典。

    同一 mode 绑定两份回执属于矛盾回执，直接报错而非静默取末项。
    """
    out: Dict[str, Dict[str, Any]] = {}
    for raw in values or []:
        mode, _, path = str(raw).partition("=")
        if not path:
            raise ValueError(f"--abba-receipt expects '<mode>=<results.json>', got {raw!r}")
        mode = mode.strip()
        path = path.strip()
        if mode in out:
            raise ValueError(
                f"duplicate --abba-receipt mode {mode!r}: {out[mode]['receipt']!r} and {path!r} conflict; "
                "bind one receipt per mode"
            )
        out[mode] = _load_abba_receipt(str(Path(path).resolve()), mode)
    return out


def _apply_pkg_gate_receipt(t: Dict[str, Any], args: argparse.Namespace) -> None:
    """校验并合并单包门禁回执中的 ABI0、双标签、生成器标记与源码摘要。"""
    receipt = _load_passed_receipt(args.gate_receipt)
    src_rec = receipt
    cand_raw = str(args.asm_file or t.get("arm64_file") or "").strip()
    matched_rec = _receipt_asm_result(receipt, cand_raw, args.project_root) if cand_raw else None
    if matched_rec is not None:
        src_rec = matched_rec
    t["abi0_verified"] = bool(t.get("abi0_verified") or src_rec.get("abi0_verified"))
    t["dual_tags_ok"] = bool(t.get("dual_tags_ok") or src_rec.get("dual_tags_ok"))
    t["c2plan9_generated"] = bool(t.get("c2plan9_generated") or src_rec.get("c2plan9_generated"))
    t["asm2arm_generated"] = bool(t.get("asm2arm_generated") or src_rec.get("asm2arm_generated"))
    if receipt.get("total_elapsed_s") is not None:
        t["pkg_gate_elapsed_s"] = receipt["total_elapsed_s"]
    t["pkg_receipt"] = str(args.gate_receipt)
    t["pkg_source_digest"] = receipt.get("source_digest")


def _sync_entry_ledger(
    doc: Dict[str, Any],
    args: argparse.Namespace,
    metrics: Dict[str, Any],
    abba_for_target: Dict[str, Dict[str, Any]],
    new_note: str,
    replace_note: bool,
) -> None:
    """将入口记录同步到匹配的 required_targets 条目，并强制校验路线锁与溯源证据。"""
    skill_builtin = _is_skill_builtin_locked(doc)
    if skill_builtin:
        if _is_avo_route(args.route):
            raise ValueError(
                "Forbidden: 阶段 3 locked perf-kernel (skill-builtin); cannot switch to avo route "
                "without explicit user confirmation"
            )
        if args.exempt_reason and "avo" in args.exempt_reason.lower():
            raise ValueError(
                "Forbidden: cannot bypass c2plan9.py / 3-library workflow with avo exempt_reason while locked to perf-kernel (skill-builtin)"
            )

    targets: List[Dict[str, Any]] = doc.get("required_targets", [])
    want_pkg = _norm_pkg(args.pkg)
    # 显式目标或包/符号提示命中一个目标时照旧；按源符号登记时，只更新本包里列出该源符号的目标文件。
    idx = _match_target_idx(targets, args.target_id or "", pkg_hint=args.pkg, sym_hint=args.symbol)
    if idx is not None and str(targets[idx].get("package") or "") and _norm_pkg(targets[idx]["package"]) != want_pkg:
        raise ValueError(
            f"--target-id {args.target_id!r} is {targets[idx]['package']!r}, but the entry is registered in {args.pkg!r}"
        )
    indexes = [idx] if idx is not None else []
    sources = {str(symbol).lstrip("·") for symbol in (getattr(args, "source_symbol", None) or [])}
    record_info: Optional[Dict[str, Any]] = None
    if sources:
        record_info = _verify_registration(args, sources, targets)
        claimed = sources | _mapping_sources(record_info or {}) | {args.symbol}
        for other in targets:
            if _norm_pkg(other.get("package")) != want_pkg or not other.get("source_dispositions"):
                continue
            overlap = claimed.intersection(other["source_dispositions"])
            if overlap:
                raise ValueError(f"delivery and source dispositions are mutually exclusive: {sorted(overlap)}")
            if args.status == "done" and not (args.asm_file and args.gate_receipt):
                raise ValueError("a mixed package delivery requires --asm-file and --gate-receipt")
        by_source = [
            position for position, target in enumerate(targets)
            if _norm_pkg(target.get("package")) == want_pkg
            and sources & {str(symbol).lstrip("·") for symbol in target.get("symbols") or []}
        ]
        indexes = sorted(set(indexes) | set(by_source))
        if not indexes:
            raise ValueError(
                f"no target in package {args.pkg!r} lists source symbols {sorted(sources)}; check --pkg or pass --target-id"
            )
    if not indexes:
        _attach_scalar_oracle(doc, args, record_info, args.work_dir)
        return
    if _is_perf_justified(args.route):
        problem = _perf_justified_registration_problem(doc, args, sources, abba_for_target, args.work_dir)
        if problem:
            raise ValueError(f"entry {args.symbol}: {problem}")
    for position in indexes:
        t = targets[position]
        # 跨文件一次登记按文件分组：每个目标只写本文件列出的源符号，入口汇总再取并集。
        own = sorted(sources & {str(symbol).lstrip("·") for symbol in t.get("symbols") or []}) if sources else []
        _apply_target_updates(t, args, skill_builtin, metrics, abba_for_target, new_note, replace_note, record_info, own)
        if args.status == "done":
            prov_failures: List[str] = []
            _check_target_provenance(t, doc, prov_failures, [])
            if prov_failures:
                raise ValueError("entry 登记缺少溯源信息：\n- " + "\n- ".join(prov_failures))
    t = targets[indexes[0]]
    rec = next((e for e in doc["entries"] if _norm_pkg(e["package"]) == _norm_pkg(args.pkg) and e["symbol"] == args.symbol), None)
    if rec is not None:
        for key in (
            "operator_id", "c2plan9_generated", "asm2arm_generated",
            "abi0_verified", "dual_tags_ok", "arm64_file", "fix_note",
        ):
            if key in t:
                rec[key] = t[key]
        merged: List[str] = []
        records: List[str] = []
        for target in targets:
            if _norm_pkg(target.get("package")) != want_pkg:
                continue
            mapping = (target.get("symbol_map") or {}).get(args.symbol)
            if mapping:
                merged = sorted(set(merged) | set(mapping.get("sources") or []))
                records = sorted(set(records) | {str(mapping.get("build_record") or "")} - {""})
        if merged:
            rec["source_symbols"] = merged
            rec["build_records"] = records
            rec["build_record"] = records[0] if len(records) == 1 else ""
    _attach_scalar_oracle(doc, args, record_info, args.work_dir)


def _perf_justified_registration_problem(
    doc: Dict[str, Any], args: argparse.Namespace, sources: set, abba_for_target: Dict[str, Any], work_dir: Path,
) -> Optional[str]:
    """登记 `perf-justified-pure-go` 前核对三把锁，证据一律重读当前回执。"""
    if args.status != "done":
        return f"{PERF_JUSTIFIED_PURE_GO} delivers the pure Go path: register it with --status done"
    if not sources:
        return f"{PERF_JUSTIFIED_PURE_GO} registers per source symbol: pass --source-symbol for every symbol it covers"
    evidence = abba_for_target.get("final")
    if evidence:
        # 与门禁同一口径：按回执路径重读，不沿用命令行解析出的摘要。
        try:
            summary = _load_abba_receipt(str(evidence["receipt"]), "final")
        except (OSError, ValueError, TypeError, KeyError) as exc:
            return f"final ABBA receipt unreadable: {exc}"
        fresh = _abba_entry_evidence(summary, _norm_pkg(args.pkg), args.symbol)
        if fresh is None:
            return "the final ABBA receipt does not cover this entry"
        evidence = fresh
    signoff = (doc.get("signoffs") or {}).get(f"{_norm_pkg(args.pkg)}/{args.symbol}#{PERF_JUSTIFIED_PURE_GO}")
    return perf_justified_problem(delivery_policy(doc), evidence, signoff, f"entry {args.symbol}")


def _verify_registration(
    args: argparse.Namespace, sources: set, targets: List[Dict[str, Any]]
) -> Optional[Dict[str, Any]]:
    """按来源登记前核对证据：来源须在记录允许的映射内，记录链与当前文件一致，回执能证明这个入口。

    c2plan9 路线必须带构建记录；其他路线只按来源登记时返回 None。
    """
    if not getattr(args, "build_record", None):
        if getattr(args, "c2plan9_generated", False) or _is_c2plan9_route(args.route):
            raise ValueError(
                f"entry {args.symbol}: --source-symbol registration needs --build-record "
                "(regenerate the *_arm64.s with c2plan9.py --batch ... --build-record)"
            )
        return None
    if not args.asm_file:
        raise ValueError("symbol mapping needs the generated *_arm64.s: pass --asm-file")
    asm_path = Path(args.asm_file)
    if not asm_path.is_absolute() and args.project_root:
        asm_path = Path(args.project_root) / asm_path
    record_info, problems = _generation_record_link(Path(args.build_record), asm_path, args.symbol)
    if problems:
        raise ValueError(f"entry {args.symbol}: the generation record does not match the current files:\n- " + "\n- ".join(problems))
    allowed = {str(key.get("symbol")) for key in record_info.get("source_keys") or []}
    outside = sorted(sources - allowed)
    if outside:
        raise ValueError(
            f"entry {args.symbol}: --source-symbol {outside} is not among the sources recorded for this entry "
            f"({sorted(allowed)}); add them to the plan and regenerate, or drop them from the registration"
        )
    # 来源键带源文件：记录里的来源所在目录必须与要写入的目标文件一致，防止把别的包的记录登记过来。
    folders = {Path(str(key.get("file") or "")).parent.as_posix() for key in record_info["source_keys"] if key.get("file")}
    for target in targets:
        if _norm_pkg(target.get("package")) != _norm_pkg(args.pkg) or not folders:
            continue
        if sources & {str(x).lstrip("·") for x in target.get("symbols") or []} \
                and folders != {Path(str(target.get("id") or "")).parent.as_posix()}:
            raise ValueError(
                f"entry {args.symbol}: its recorded sources are in {sorted(folders)}, not the directory of target "
                f"{target.get('id')}; register it with the package of the plan"
            )
    if args.gate_receipt:
        reason = _receipt_problem(Path(args.gate_receipt), args.symbol, args.pkg, str(args.asm_file), record_info, args.project_root)
        if reason:
            raise ValueError(f"entry {args.symbol}: {reason}")
    return record_info


def _scalar_receipt_problem(
    record: Dict[str, Any], symbol: str, package: str, work_dir: Path, asm_path: Optional[Path] = None,
) -> Optional[str]:
    """已验证的记录须附仍然存在的通过回执，且回执覆盖该入口。

    回执里记了受测候选文件的摘要时，再核对该摘要就是当前登记的汇编：别的候选跑出的回执不能放行改过的文件。
    """
    if record.get("verification_status") != "verified":
        return None
    path = Path(str(record.get("oracle_receipt") or ""))
    path = path if path.is_absolute() else work_dir / path
    problem = oracle_receipt_problem(path, record, function_ids=record.get("function_ids") or (), symbol=symbol, package=package)
    if problem:
        return problem
    if asm_path is None:
        return None
    try:
        measured = {str(item.get("sha256") or "") for item in (json.loads(path.read_text(encoding="utf-8")).get("candidate") or [])}
    except (OSError, ValueError, AttributeError):
        return None
    if measured and _sha256_cached(asm_path) not in measured:
        return (f"oracle receipt {path} was produced for another candidate file; rerun go_oracle.py verify "
                "on the current assembly")


def _brief_channel_c(work_dir: Path) -> Dict[Tuple[str, str], List[str]]:
    """各匹配结果的摘要里标为通道 C 的函数，键为（包目录, 符号），值为函数 ID。

    只读兜底：登记没有走完整的物化记录、门禁只拿到状态文件时，按摘要判断入口是否属于通道 C。
    摘要缺失或读不出时当作没有，不猜。
    """
    found: Dict[Tuple[str, str], List[str]] = {}
    for path in sorted(Path(work_dir).glob("matching/*/migration-briefs.json")):
        try:
            briefs = (json.loads(path.read_text(encoding="utf-8")) or {}).get("briefs") or []
        except (OSError, ValueError, AttributeError):
            continue
        for row in briefs:
            if not isinstance(row, dict) or row.get("channel") != "C":
                continue
            key = (_norm_pkg(Path(str(row.get("file") or "")).parent.as_posix()), str(row.get("symbol") or "").lstrip("·"))
            function_id = str(row.get("function_id") or "")
            if function_id and function_id not in found.setdefault(key, []):
                found[key].append(function_id)
    return found


def _channel_c_sources(
    records: Sequence[str], package: str, symbol: str, names: Sequence[str], work_dir: Path, fixed: Optional[Dict[str, Any]] = None,
) -> List[str]:
    """入口需要标量验证的来源函数，为空表示不是通道 C 入口。

    两处任一给出来源即按通道 C 处理：物化记录固定的 `channel_c_entries`（`fixed`，或由构建记录 `records` 引用），
    以及匹配摘要里标为通道 C 的来源。入口自己的符号与它覆盖的来源符号任一是通道 C 都算。
    """
    recorded = [str(fid) for fid in ((fixed or {}).get("channel_c_entries") or {}).get(symbol) or []]
    for record in records:
        try:
            inputs = json.loads(Path(record).read_text(encoding="utf-8")).get("inputs") or {}
            path = Path(str((inputs.get("materialize_record") or {}).get("path") or ""))
            outputs = json.loads(path.read_text(encoding="utf-8")).get("outputs") or [] if str(path) else []
        except (OSError, ValueError, AttributeError):
            continue
        recorded += [str(fid) for output in outputs if isinstance(output, dict)
                     for fid in (output.get("channel_c_entries") or {}).get(symbol) or []]
    wanted = {str(name).lstrip("·") for name in (*names, symbol)} - {""}
    recalled = [fids for (folder, name), fids in _brief_channel_c(work_dir).items() if folder == package and name in wanted]
    return sorted({*recorded, *(fid for fids in recalled for fid in fids)})


def _entry_scalar_oracle(
    doc: Dict[str, Any], args: argparse.Namespace, record_info: Optional[Dict[str, Any]], work_dir: Path,
) -> Optional[Dict[str, Any]]:
    """入口的标量还原记录：命令行给出时按命令行，否则取物化记录里该入口的记录，两者都没有时返回 None。

    命令行可以如实记录 `pending` 与 `needs-human-signoff`，由门禁拦截；`verified` 与 `signed-off` 必须当场满足
    放行规则。通道 C 入口登记为完成（目标状态 `migrated` 同样）时必须有记录：没有记录直接拒绝，`pending` 不能
    登记为完成，`needs-human-signoff` 如实登记后留给门禁。入口是否属于通道 C 取物化记录固定的清单，没有清单时
    按匹配摘要兜底。
    """
    route = str(getattr(args, "route", None) or "")
    # 不交付汇编的 na 与 perf-justified-pure-go 与门禁 _check_scalar_oracles 同口径豁免标量验证记录。
    if _is_na_route(route) or _is_perf_justified(route):
        return None
    symbol, package = args.symbol, _norm_pkg(args.pkg)
    signoff = (doc.get("signoffs") or {}).get(f"{package}/{symbol}")
    mode, status = getattr(args, "oracle_mode", None), getattr(args, "verification_status", None)
    done = str(args.status) == "done" or str(getattr(args, "target_status", "") or "") == "migrated"
    fixed = None
    if mode or status:
        if not (mode and status):
            raise ValueError(f"entry {symbol}: --oracle-mode and --verification-status are given together")
        try:
            record = scalar_oracle_record(
                mode, status, getattr(args, "scalar_oracle_src", None) or "", getattr(args, "oracle_receipt", None)
            )
        except ValueError as exc:
            raise ValueError(f"entry {symbol}: {exc}") from exc
    else:
        fixed = ((record_info or {}).get("scalar_oracles") or {}).get(symbol)
        if not fixed:
            sources = _channel_c_sources([], package, symbol, getattr(args, "source_symbol", None) or [], work_dir, record_info)
            if done and sources:
                raise ValueError(
                    f"entry {symbol} is a channel C entry (sources: {', '.join(sources)}); registering it done needs a "
                    "scalar verification record: pass --oracle-mode and --verification-status, or declare scalar_oracle "
                    "in the plan before materialize"
                )
            return None
        record = scalar_oracle_record(
            fixed["oracle_mode"], fixed["verification_status"], fixed.get("scalar_oracle_src") or "",
            fixed.get("oracle_receipt"),
        )
        # 物化记录带着需要标量验证的来源函数，回执按函数 ID 核对归属。
        record["function_ids"] = list(fixed.get("sources") or [])
    if done and record["verification_status"] == "pending":
        raise ValueError(f"entry {symbol}: a channel C entry cannot be registered done while its scalar verification is pending")
    if record["verification_status"] == "signed-off":
        record["signoff"] = signoff
    asm_path = _declared_asm_file(str(args.asm_file or ""), args.project_root if args.project_root else None)
    problem = (oracle_record_problem(record, signoff)
               or _scalar_receipt_problem(record, symbol, package, work_dir, asm_path))
    if problem and record["verification_status"] in ("verified", "signed-off"):
        raise ValueError(f"entry {symbol}: {problem}")
    return record


def _attach_scalar_oracle(
    doc: Dict[str, Any], args: argparse.Namespace, record_info: Optional[Dict[str, Any]], work_dir: Path
) -> None:
    """把入口的标量还原记录写入入口台账；确定不出记录时不改台账。"""
    record = _entry_scalar_oracle(doc, args, record_info, work_dir)
    if record is None:
        return
    rec = next((e for e in doc["entries"] if _norm_pkg(e["package"]) == _norm_pkg(args.pkg) and e["symbol"] == args.symbol), None)
    if rec is not None:
        rec["scalar_oracle"] = record


def _declared_asm_file(declared: str, proj: Optional[Path]) -> Optional[Path]:
    """把登记的汇编路径解析成磁盘路径；没有声明或没有工程目录时返回 None。"""
    if not declared:
        return None
    path = Path(declared)
    return path if path.is_absolute() else (proj / path if proj else None)


def _check_scalar_oracles(doc: Dict[str, Any], work_dir: Path, failures: List[str], proj: Optional[Path] = None) -> None:
    """通道 C 入口的标量还原记录：等待人工签收的入口阻断发布，已验证的复核回执，已签收的复核签收记录。

    签收记录取状态文件里由 `signoff` 命令写入的那一份，登记在入口记录里的只是它的副本。回执记了受测候选的摘要时，
    与该入口登记的汇编逐文件核对。

    入口范围不只看带了记录的条目：交付了汇编的入口按生成记录固定的 `channel_c_entries` 与匹配摘要并集判定，
    通道 C 入口缺记录同样是失败。route 为 na 或按性能理由交付纯 Go 的入口没有汇编，不在此列。
    """
    for entry in doc.get("entries") or []:
        symbol, package = entry.get("symbol", ""), _norm_pkg(entry.get("package", ""))
        if _is_na_route(entry.get("route") or ""):
            continue
        declared, records, routes = "", [], []
        for target in doc.get("required_targets") or []:
            mapping = (target.get("symbol_map") or {}).get(symbol) if _norm_pkg(target.get("package")) == package else None
            if mapping:
                declared, routes = _declared_asm(target, symbol), [*routes, mapping.get("route") or ""]
                records.append(str(mapping.get("build_record") or ""))
        if routes and all(_is_na_route(route) or _is_perf_justified(route) for route in routes):
            continue
        record = entry.get("scalar_oracle")
        if not record:
            records += [str(item) for item in [entry.get("build_record"), *(entry.get("build_records") or [])] if item]
            sources = _channel_c_sources(records, package, symbol, entry.get("source_symbols") or [], work_dir)
            if sources:
                failures.append(
                    f"Entry {entry.get('package')}/{symbol} is a channel C entry (sources: {', '.join(sources)}) without a "
                    "scalar oracle record; register it with state_manager.py entry --oracle-mode <mode> "
                    "--verification-status <status>, or declare scalar_oracle in the plan before materialize"
                )
            continue
        signoff = (doc.get("signoffs") or {}).get(f"{package}/{symbol}")
        problem = (oracle_record_problem(record, signoff)
                   or _scalar_receipt_problem(record, symbol, package, work_dir, _declared_asm_file(declared, proj)))
        if problem:
            failures.append(
                f"Entry {entry.get('package')}/{entry.get('symbol')} is not released: {problem} "
                "(verify against a runtime oracle and re-register, or record a human sign-off with state_manager.py signoff)"
            )


def _apply_target_updates(
    t: Dict[str, Any],
    args: argparse.Namespace,
    skill_builtin: bool,
    metrics: Dict[str, Any],
    abba_for_target: Dict[str, Dict[str, Any]],
    new_note: str,
    replace_note: bool,
    record_info: Optional[Dict[str, Any]] = None,
    sources: Optional[List[str]] = None,
) -> None:
    """将入口更新写入单个 required_targets 条目：状态、汇编检验、回执、标记与入口映射。"""
    t_status = args.target_status
    justified = _is_perf_justified(args.route)
    if t.get("kernel_kind") != "hw-probe" and not justified:
        if (
            args.status == "na"
            or t_status in ("na", "pure-go-verified")
            or "pure-go" in (args.route or "").lower()
            or (args.selected_isa or "").lower() == "pure-go"
        ):
            raise ValueError(
                f"Forbidden: actionable amd64 Plan 9 target {t['id']} cannot use Go fallback or na status; "
                f"implement and verify *_arm64.s ({PERF_JUSTIFIED_PURE_GO} is admitted only with its three locks)"
            )
    if not t_status:
        if justified:
            t_status = PERF_JUSTIFIED_PURE_GO
        elif args.status == "na":
            t_status = "na"
        elif args.status == "done":
            t_status = "migrated"
    if t_status:
        t["status"] = t_status
    t["route"] = args.route
    if sources:
        _preserve_legacy_evidence(t)
    elif args.selected_isa:
        t["selected_isa"] = args.selected_isa
    if new_note or replace_note:
        t["note"] = _merge_note(str(t.get("note") or ""), new_note, replace_note)

    if args.asm_file:
        t["arm64_file"] = args.asm_file
        asm_p = Path(args.asm_file)
        if not asm_p.is_absolute() and args.project_root:
            asm_p = args.project_root / asm_p
        if asm_p.is_file():
            insp = _inspect_asm_artifact(asm_p)
            if skill_builtin and insp.get("avo_generated"):
                raise ValueError(
                    f"Forbidden: {args.asm_file} has avo generator header while locked to perf-kernel (skill-builtin); "
                    "generate *_arm64.s via c2plan9.py and 3-library assets"
                )
            t["avo_generated"] = bool(t.get("avo_generated", False) or insp.get("avo_generated"))
            t["c2plan9_generated"] = bool(t.get("c2plan9_generated", False) or insp.get("c2plan9_generated"))
            t["asm2arm_generated"] = t.get("asm2arm_generated", False) or insp["asm2arm_generated"]
            t["dual_tags_ok"] = t.get("dual_tags_ok", False) or insp["dual_tags_ok"]
    if _is_avo_route(args.route) and t.get("generated_by") == "avo":
        t["avo_generated"] = True
    if args.gate_receipt:
        _apply_pkg_gate_receipt(t, args)
    route_l = args.route.lower()
    if getattr(args, "c2plan9_generated", False) or any(k in route_l for k in C2PLAN9_ROUTE_KEYS):
        t["c2plan9_generated"] = True
    if getattr(args, "operator_id", None):
        t["operator_id"] = str(args.operator_id).strip()
    if args.asm2arm_generated or any(k in route_l for k in ASM2ARM_ROUTE_KEYS):
        t["asm2arm_generated"] = True
    if args.dual_tags_ok:
        t["dual_tags_ok"] = True
    if args.abi0_verified:
        t["abi0_verified"] = True
    if getattr(args, "fix_note", None):
        t["fix_note"] = str(args.fix_note).strip()
    _record_symbol_mapping(t, args, record_info, sources or [])
    item = t["symbol_map"][args.symbol] if sources else t
    _update_entry_perf(item, args, metrics, abba_for_target)
    if sources:
        _refresh_performance_summary(t)
    _refresh_selected_isa_summary(t)
    if not t.get("source_dispositions"):
        _refresh_target_status(t, args.project_root)


def _is_na_route(route: str) -> bool:
    """route=na 表示该源符号没有 ARM64 交付，属于源端处置而不是入口映射。"""
    return (route or "").strip().lower() == "na"


def _verify_dispositions_evidence(
    doc: Dict[str, Any], targets: List[Dict[str, Any]], project_root: Path, work_dir: Path,
    args: Optional[argparse.Namespace],
) -> Dict[str, Any]:
    """按包复用一次提取。构建参数取自本次确认与最新预检，不从旧处置复原。"""
    from go_verify_gate import detect_negative_tags
    ensure_plan9_analyzer()
    from plan9_api import verify_dispositions

    preflight = work_dir / "reports" / "preflight.json"
    ctx = confirmed_asm_context(doc, preflight)
    tags = detect_negative_tags(preflight)
    go = ctx.get("go_bin")
    context = {
        "build_go": go, "go_version": ctx.get("go_version") or "", "tags": ctx.get("tags") or "",
        "amd64_level": ctx.get("amd64_level") or 1, "cgo": bool(ctx.get("cgo")),
        "baseline_tag": ctx.get("baseline_tag") or (tags[0] if tags else "noasmtest"),
    }
    if args and _is_na_route(args.route):
        if args.cgo and args.no_cgo:
            raise ValueError("--cgo and --no-cgo cannot be combined")
        for key, expected in context.items():
            value = getattr(args, key, None)
            if key == "cgo" and not (args.cgo or args.no_cgo):
                continue
            if value is not None and value != expected:
                raise ValueError(f"--{key.replace('_', '-')} contradicts confirmed context ({expected!r})")
    files = [t["asm_file"] for t in targets if t.get("source_dispositions")]
    symbols = [s for t in targets for s in t.get("source_dispositions") or {}]
    if len(symbols) != len(set(symbols)):
        raise ValueError("duplicate source dispositions in the same package")
    return verify_dispositions(project_root, work_dir, files, sorted(symbols), project_go=go, **context)


def _disposition_target(doc: Dict[str, Any], args: argparse.Namespace, symbol: str) -> Dict[str, Any]:
    """定位 route=na 登记的目标：本包内列出该源符号的目标必须唯一，多命中时用 --target-id 消歧。"""
    targets = doc.get("required_targets") or []
    candidates = [t for t in targets
                  if _norm_pkg(t.get("package")) == _norm_pkg(args.pkg)
                  and symbol in {str(s).lstrip("·") for s in t.get("symbols") or []}]
    if len(candidates) > 1:
        if args.target_id:
            candidates = [t for t in candidates if t.get("id") == args.target_id]
        if len(candidates) != 1:
            raise ValueError(
                f"source symbol {symbol!r} matches targets "
                f"{[t.get('id') for t in candidates]}; pass --target-id to disambiguate"
            )
    elif args.target_id and candidates and candidates[0].get("id") != args.target_id:
        raise ValueError(
            f"--target-id {args.target_id!r} does not own source symbol {symbol!r} in {args.pkg!r}"
        )
    if not candidates:
        raise ValueError(
            f"no target in package {args.pkg!r} lists source symbol {symbol!r}; register the disposition "
            "on the target that owns the amd64 assembly file"
        )
    return candidates[0]


def _cmd_source_disposition(args: argparse.Namespace) -> int:
    """route=na 的登记分流：把无 ARM64 交付的源端处置记入 t.source_dispositions。

    处置不进 doc.entries 或 symbol_map，不产生实际交付名或 ARM64 产物路径；证据直接按
    当前源码验证生成，不接受外部判决文件。计算入口尚未登记交付时记为待验证（pending），
    不得导致目标提前 migrated；交付登记后会重新确认同包待验证处置。
    """
    for option in ("asm_file", "gate_receipt", "abba_receipt", "build_record", "target_status",
                   "operator_id", "abi0_verified", "dual_tags_ok", "c2plan9_generated", "selected_isa",
                   "asm2arm_generated", "cutoff_applied", "metrics_json", "exempt_reason"):
        if option == "operator_id" and getattr(args, option, None) == "none":
            continue
        if getattr(args, option, None):
            raise ValueError(
                f"--{option.replace('_', '-')} does not apply to a source disposition: route=na has "
                "no ARM64 delivery, receipts or metrics"
            )
    sources = [str(s).strip().lstrip("·") for s in (getattr(args, "source_symbol", None) or [])]
    symbol = str(args.symbol).strip().lstrip("·")
    if len(sources) != 1 or sources[0] != symbol:
        raise ValueError(
            "a source disposition registers exactly one symbol: pass --source-symbol S together with "
            "--symbol S (one na registration per query TEXT)"
        )
    if args.status != "done":
        raise ValueError(
            "source dispositions register with --status done; evidence that cannot be proved fails the "
            "registration instead of recording a half state"
        )
    if not args.project_root:
        raise ValueError("source dispositions verify current sources: pass --project-root")
    doc = load_state(args.work_dir)
    t = _disposition_target(doc, args, symbol)
    if t.get("kernel_kind") == "hw-probe":
        raise ValueError(
            f"target {t.get('id')} is already exempt as hw-probe; the file-level na exemption needs no "
            "per-symbol disposition"
        )
    for other in doc.get("required_targets") or []:
        if _norm_pkg(other.get("package")) != _norm_pkg(args.pkg):
            continue
        for name, mapping in (other.get("symbol_map") or {}).items():
            if name != symbol and symbol not in _mapping_sources(mapping):
                continue
            key = mapping.get("target_key") or {}
            if not _is_na_route(mapping.get("route") or ""):
                raise ValueError(f"real delivery coverage and source dispositions are mutually exclusive: {symbol}")
            if (other is not t or name != symbol or _mapping_sources(mapping) != {symbol}
                    or key.get("symbol", symbol) != symbol
                    or _norm_pkg(key.get("package", args.pkg)) != _norm_pkg(args.pkg)
                    or str(key.get("asm_file") or mapping.get("asm_file") or "") not in ("", "None")
                    or mapping.get("build_record") or mapping.get("gate_receipt")):
                raise ValueError(f"ambiguous legacy route na mapping for {symbol}; resolve it before registration")
    # 旧版会把无产物的查询写成入口。只在同一包、同一符号且无歧义时替换，核验失败不保存。
    entries = [e for e in doc["entries"] if _norm_pkg(e.get("package")) == _norm_pkg(args.pkg)
               and e.get("symbol") == symbol]
    if len(entries) > 1 or any(
        not _is_na_route(e.get("route") or "") or e.get("build_record") or e.get("build_records")
        or set(e.get("source_symbols") or [symbol]) != {symbol} for e in entries
    ):
        raise ValueError(f"ambiguous legacy entry for {symbol}; resolve it before registration")
    if entries:
        doc["entries"].remove(entries[0])
    (t.get("symbol_map") or {}).pop(symbol, None)
    _refresh_selected_isa_summary(t)
    dispositions = t.setdefault("source_dispositions", {})
    dispositions[symbol] = {
        "route": "na", "registered_at": (dispositions.get(symbol) or {}).get("registered_at") or now_iso(),
        "note": str(args.note or ""),
    }
    _review_dispositions(doc, args.work_dir, args.project_root, args=args, registering=(t["id"], symbol))
    record = dispositions[symbol]
    save_state(args.work_dir, doc)
    print(json.dumps({
        "target": t["id"], "symbol": symbol, "status": record["status"],
        "compute_sources": record["evidence"]["symbols"][symbol]["compute_sources"],
    }, ensure_ascii=False))
    return 0


def _retire_replaced_entry(doc: Dict[str, Any], args: argparse.Namespace) -> None:
    """入口改名后撤下旧名的登记，移入 `retired_entries` 备查。

    只接受确实被取代的旧名：新入口本次按完成登记并列出旧名的全部源符号，旧名在它登记的汇编里已经没有 TEXT。
    任何一条不满足都拒绝，撤下登记不能用来绕过仍在交付的入口的证据核对。已由同一新入口退役的旧名重复传入时不再处理。
    """
    old = str(args.replaces or "").lstrip("·")
    pkg = _norm_pkg(args.pkg)
    label = f"entry {args.symbol}: --replaces {old}"
    sources = {str(symbol).lstrip("·") for symbol in args.source_symbol or []}
    if old == args.symbol or args.status != "done" or not sources:
        raise ValueError(f"{label} needs a different old name, --status done and the --source-symbol list of the new entry")
    held = [t for t in doc.get("required_targets") or []
            if _norm_pkg(t.get("package")) == pkg and old in (t.get("symbol_map") or {})]
    if not held:
        if any(_norm_pkg(item.get("package")) == pkg and (item.get("symbol"), item.get("replaced_by")) == (old, args.symbol)
               for item in doc.get("retired_entries") or []):
            return
        raise ValueError(f"{label} is not registered in package {args.pkg!r}")
    root = args.project_root or default_project_root(args.work_dir)
    for target in held:
        item = target["symbol_map"][old]
        missing = sorted(_mapping_sources(item) - sources)
        if missing:
            raise ValueError(f"{label} still covers source symbols {missing}; pass them with --source-symbol")
        asm = Path(str((item.get("target_key") or {}).get("asm_file") or target.get("arm64_file") or ""))
        asm = asm if asm.is_absolute() else Path(root) / asm
        if asm.is_file() and old in inspect_asm_header(asm.read_text(encoding="utf-8", errors="ignore"))["text_symbols"]:
            raise ValueError(f"{label} is still defined in {asm}; regenerate the file without it first")
    entries = [e for e in doc["entries"] if _norm_pkg(e.get("package")) == pkg and e.get("symbol") == old]
    doc["entries"] = [e for e in doc["entries"] if e not in entries]
    doc.setdefault("retired_entries", []).append({
        "package": args.pkg, "symbol": old, "replaced_by": args.symbol, "retired_at": now_iso(), "entries": entries,
        "mappings": {str(t.get("id")): t["symbol_map"].pop(old) for t in held},
    })


def cmd_entry(args: argparse.Namespace) -> int:
    """登记单条 Plan 9 入口迁移与性能证据，并同步更新 required_targets 台账。"""
    if _is_na_route(args.route):
        return _cmd_source_disposition(args)
    if args.gate_receipt:
        _load_passed_receipt(args.gate_receipt)
    _require_registration_evidence(args)
    doc = load_state(args.work_dir)
    metrics = json.loads(args.metrics_json) if args.metrics_json else {}
    new_note = args.note or ""
    replace_note = bool(getattr(args, "replace_note", False))
    abba = _read_abba_receipts(getattr(args, "abba_receipt", None))
    if abba:
        metrics = {**(metrics or {}), "abba": abba}
    abba_for_target: Dict[str, Dict[str, Any]] = {}
    want_pkg = _norm_pkg(args.pkg)
    for mode, summary in abba.items():
        evidence = _abba_entry_evidence(summary, want_pkg, args.symbol)
        if evidence is None:
            available = ", ".join(f"{e['package_dir']}/{e['entry']}" for e in summary["entries"])
            raise ValueError(
                f"--abba-receipt {mode}={summary['receipt']} has no entry {want_pkg}/{args.symbol} (has: {available})"
            )
        abba_for_target[mode] = evidence

    entries: List[Dict[str, Any]] = doc["entries"]
    for i, e in enumerate(entries):
        if _norm_pkg(e["package"]) == _norm_pkg(args.pkg) and e["symbol"] == args.symbol:
            merged_metrics = {**(e.get("metrics") or {}), **metrics} if metrics else (e.get("metrics") or {})
            final_note = _merge_note(str(e.get("note") or ""), new_note, replace_note)
            entries[i] = {
                "package": args.pkg,
                "symbol": args.symbol,
                "route": args.route,
                "selected_isa": args.selected_isa or e.get("selected_isa") or ("na" if args.status == "na" else ""),
                "status": args.status,
                "note": final_note,
                "metrics": merged_metrics,
                # 标量还原记录随登记保留，重新登记时由本次给出的预言机或物化记录覆盖。
                **({"scalar_oracle": e["scalar_oracle"]} if e.get("scalar_oracle") else {}),
                "updated_at": now_iso(),
            }
            break
    else:
        entries.append({
            "package": args.pkg,
            "symbol": args.symbol,
            "route": args.route,
            "selected_isa": args.selected_isa or ("na" if args.status == "na" else ""),
            "status": args.status,
            "note": new_note,
            "metrics": metrics,
            "updated_at": now_iso(),
        })

    if getattr(args, "replaces", None):
        _retire_replaced_entry(doc, args)
    _sync_entry_ledger(doc, args, metrics, abba_for_target, new_note, replace_note)
    _review_dispositions(doc, args.work_dir, args.project_root or default_project_root(args.work_dir), args=args)
    save_state(args.work_dir, doc)
    return 0


def cmd_signoff(args: argparse.Namespace) -> int:
    """录入人工签收：只对等待签收的入口生效，签收人、时间与说明写入状态文件供计划校验与门禁读取。

    签收是人的决定，模型不得代签：命令要求环境里显式设置 `KUNPENG_MIGRATION_HUMAN_SIGNOFF=1` 才执行。
    """
    if os.environ.get(SIGNOFF_ENV) != "1":
        raise ValueError(
            f"human sign-off is recorded only on request: have the reviewer set {SIGNOFF_ENV}=1 in the environment, "
            f"then rerun with --by <reviewer> and --note <reason>"
        )
    if not (args.by or "").strip() or not (args.note or "").strip():
        raise ValueError("signoff needs a non-empty --by and --note")
    doc = load_state(args.work_dir)
    key = f"{_norm_pkg(args.pkg)}/{args.symbol}"
    kind = getattr(args, "kind", None) or "scalar-oracle"
    if kind == PERF_JUSTIFIED_PURE_GO:
        return _record_pure_go_confirmation(doc, args, key)
    rec = next((e for e in doc["entries"] if _norm_pkg(e["package"]) == _norm_pkg(args.pkg) and e["symbol"] == args.symbol), None)
    record = (rec or {}).get("scalar_oracle")
    if rec is None or not record:
        raise ValueError(
            f"no scalar oracle record for {key}; register it first with state_manager.py entry "
            "--oracle-mode <mode> --verification-status needs-human-signoff"
        )
    status = record.get("verification_status")
    if status == "verified":
        raise ValueError(f"{key} is already verified against a runtime oracle; sign-off does not apply")
    if status == "signed-off":
        raise ValueError(f"{key} was already signed off; record a new verification instead of signing off again")
    signoff = {"by": args.by.strip(), "at": now_iso(), "note": args.note.strip()}
    record.update(verification_status="signed-off", scalar_verified=False, review_required=True, signoff=signoff)
    doc.setdefault("signoffs", {})[key] = dict(signoff, oracle_mode=record.get("oracle_mode"))
    save_state(args.work_dir, doc)
    print(json.dumps({"status": "signed-off", "entry": key, "signoff": signoff}, ensure_ascii=False, indent=2))
    return 0


def _record_pure_go_confirmation(doc: Dict[str, Any], args: argparse.Namespace, key: str) -> int:
    """录入「按性能理由交付纯 Go」的人工确认：确认先于登记，登记与门禁据此核对；确认只录一次。"""
    stored = doc.setdefault("signoffs", {})
    if key + "#" + PERF_JUSTIFIED_PURE_GO in stored:
        raise ValueError(f"{key} was already confirmed for {PERF_JUSTIFIED_PURE_GO}; a confirmation is recorded once")
    if not any(_norm_pkg(t.get("package")) == _norm_pkg(args.pkg) for t in doc.get("required_targets") or []):
        raise ValueError(f"no required target in package {args.pkg!r}; confirm the package and symbol of the amd64 entry")
    confirmation = {"by": args.by.strip(), "at": now_iso(), "note": args.note.strip(), "kind": PERF_JUSTIFIED_PURE_GO}
    stored[key + "#" + PERF_JUSTIFIED_PURE_GO] = confirmation
    save_state(args.work_dir, doc)
    print(json.dumps({"status": "confirmed", "entry": key, "confirmation": confirmation}, ensure_ascii=False, indent=2))
    return 0


def _check_target_abba(
    t: Dict[str, Any], failures: List[str], warnings: List[str], *, require_measurements: bool = False,
    retune: Optional[Dict[str, Any]] = None, disclosures: Optional[List[Dict[str, Any]]] = None,
) -> None:
    """校验已迁移目标是否携带合规的 final ABBA 实测证据、胜出档位与小输入退化处置。

    候选在每个实测长度上都输给纯 Go 基线时，只有经核对属实的「调优后重测」（见 `_retune_problem`）才把这项退化
    从失败降为警告并写入 `disclosures` 供报告披露；否则照旧阻断。
    """
    tid = t.get("id", "<unknown>")
    evidence = (t.get("abba") or {}).get("final")
    no_bench = t.get("has_benchmarks") is False and not require_measurements
    if not evidence:
        if no_bench:
            warnings.append(f"Target {tid} has no benchmarks; ABBA performance evidence was not produced")
        else:
            failures.append(
                f"Target {tid} has no final ABBA evidence "
                "(run plan9_verify_entries.py run --mode final, then state_manager.py entry --abba-receipt final=<results.json>)"
            )
        return
    if require_measurements and (evidence.get("functional") not in (True, "passed")
                                 or not evidence.get("workloads") or evidence.get("rounds", 0) <= 0):
        failures.append(f"Target {tid} final ABBA requires passing functional checks and measured workloads")
        return
    if not evidence.get("perf_compared"):
        if no_bench:
            warnings.append(f"Target {tid} final ABBA evidence is functional-only (no benchmarks)")
        else:
            failures.append(
                f"Target {tid} final ABBA evidence has no performance comparison; "
                "rerun with benchmarks or record --exempt-reason"
            )
        return
    baseline, selected = evidence.get("baseline"), evidence.get("selected")
    ratio = evidence.get("geomean_ratio")
    if not selected or selected == baseline and _regressed_candidates(evidence):
        problem, proof = _retune_problem(evidence, dict(retune or {}, label=tid))
        if not problem:
            warnings.append(
                f"Target {tid} regressed over the whole measured range and still does after the retune and re-test "
                f"({', '.join(proof['changed'])}); delivered under the strict assembly policy and disclosed in the report"
            )
            (disclosures if disclosures is not None else []).append({
                "kind": "whole-range-regression", "target": tid, "entry": evidence.get("entry"),
                "package": evidence.get("package_dir"), "policy": "strict",
                "previous_receipt": proof["previous_receipt"], "candidates": proof["candidates"],
            })
            return
        failures.append(problem)
        return
    if not selected or selected == baseline:
        if evidence.get("adaptive_stop") == "decisive_regression":
            failures.append(
                f"Target {tid} lost ABBA decisively to the pure Go baseline; keep tuning the candidate (Go fallback is forbidden)"
            )
            return
        if isinstance(ratio, (int, float)) and ratio <= 1.0 + _abba_noise_band():
            warnings.append(
                f"Target {tid} ABBA stayed within noise band vs baseline ({ratio}) — accepted under Plan C single-tier policy"
            )
            return
        # 基线胜出时选中的是基线行，它没有比值：诊断写出每个候选的比值，不用 None 掩盖差距。
        ratios = ", ".join(f"{item.get('id')}={item.get('geomean_ratio')}" for item in evidence.get("candidates") or [])
        failures.append(
            f"Target {tid} ABBA did not beat baseline or failed tolerance (selected {selected or 'none'}; "
            f"candidate ratio {ratios or 'none recorded'}); " + (
                f"it is faster from length {split} on, so send shorter inputs to Go with plan9_deliver.py run --cutoff instead of changing the kernel"
                if (split := next((item["cutoff"]["length"] for item in evidence.get("candidates") or [] if item.get("cutoff")), None))
                else "tune candidate or pass --rounds")
        )
        return
    reason = evidence.get("selection_reason")
    if reason not in ACCEPTED_SELECTION_REASONS:
        failures.append(f"Target {tid} ABBA selection reason {reason!r} is not an accepted win")
    if evidence.get("micro_regressions") and not (t.get("cutoff_applied") or t.get("exempt_reason")):
        failures.append(
            f"Target {tid} has micro-input regressions {evidence['micro_regressions']} "
            "without --cutoff-applied or --exempt-reason"
        )
    tier = evidence.get("selected_tier")
    declared = str(t.get("selected_isa") or "")
    if not tier:
        failures.append(
            f"Target {tid} ABBA evidence has no tier; rebuild the spec with plan9_verify_entries.py scaffold"
        )
    elif declared and declared != tier:
        failures.append(f"Target {tid} selected_isa={declared!r} does not match the ABBA winner tier {tier!r}")
    if isinstance(ratio, (int, float)):
        if ratio > 1.0 + _abba_noise_band():
            failures.append(f"Target {tid} ABBA geomean {ratio} is slower than the pure Go baseline beyond the noise band")
        elif ratio > 1.0:
            warnings.append(f"Target {tid} ABBA geomean {ratio} is within the noise band; inconclusive")


def _check_target_freshness(
    t: Dict[str, Any], proj: Path, failures: List[str], warnings: List[str],
    package_digests: Optional[Dict[str, str]] = None,
) -> None:
    """同一包本轮只计算一次生产源码摘要，各交付入口分别核对登记时的单包回执。"""
    tid = t.get("id", "<unknown>")
    mapped = {
        name: item for name, item in (t.get("symbol_map") or {}).items()
        if item.get("status") == "done" and not _is_na_route(item.get("route") or "")
        and ("gate_receipt" in item or "gate_receipt_sha256" in item)
    }
    recorded = t.get("pkg_source_digest")
    if not mapped:
        # 旧目标只保存文件级摘要，无法按入口重读回执。
        if not t.get("pkg_receipt"):
            return
        if not recorded:
            warnings.append(f"Target {tid} pkg gate receipt has no source digest; freshness was not checked")
            return
    pkg = _norm_pkg(t.get("package"))
    if package_digests is None:
        package_digests = {}
    try:
        from go_verify_gate import package_source_digest

        if pkg not in package_digests:
            package_digests[pkg] = package_source_digest(proj, pkg)["digest"]
        current = package_digests[pkg]
    except (ImportError, ValueError, OSError) as exc:
        (failures if mapped else warnings).append(f"Target {tid} source digest could not be recomputed: {exc}")
        return
    if recorded and current != recorded:
        failures.append(
            f"Target {tid} package sources changed since pkg gate receipt {t.get('pkg_receipt')}; "
            "rerun go_verify_gate.py pkg --stage full and the final ABBA"
        )

    # 同一文件多入口常共用回执。只在这次复核内复用读取结果，避免沿用上次验收的缓存。
    receipts = {}
    for symbol, item in sorted(mapped.items()):
        label = f"Target {tid} entry {symbol}"
        if not item.get("gate_receipt"):
            failures.append(f"{label}: missing gate receipt; re-register with --gate-receipt")
            continue
        path = Path(str(item["gate_receipt"]))
        try:
            if path not in receipts:
                receipts[path] = _load_passed_receipt(path), _file_sha256(path)
            receipt, digest = receipts[path]
        except (OSError, ValueError) as exc:
            failures.append(f"{label}: {exc}")
            continue
        if "gate_receipt_sha256" in item and digest != item["gate_receipt_sha256"]:
            failures.append(f"{label}: gate receipt {path} changed after registration; re-register with --gate-receipt")
        elif receipt.get("source_digest") != current:
            failures.append(f"{label}: package sources changed since pkg gate receipt {path} or missing source digest")
        elif not item.get("build_record"):
            # 有构建记录的入口已由 _verified_delivery_sources 核对包、文件与符号。
            asm = (item.get("target_key") or {}).get("asm_file") or t.get("arm64_file") or ""
            reason = _receipt_problem(path, symbol, pkg, asm, {}, proj)
            if reason:
                failures.append(f"{label}: {reason}")


def _verified_delivery_sources(
    t: Dict[str, Any], proj: Optional[Path], failures: List[str], *,
    fresh: Optional[Dict[str, Any]] = None, source_digest: Optional[str] = None,
    registering: Optional[str] = None,
) -> set:
    """入口逐一核验。混合包还须绑定生效的 ARM64 TEXT 与本包实测回执。"""
    covered: set = set()
    pkg = _norm_pkg(t.get("package"))
    for symbol, item in sorted((t.get("symbol_map") or {}).items()):
        label = f"Target {t.get('id')} entry {symbol}"
        if _is_na_route(item.get("route") or ""):
            if t.get("kernel_kind") != "hw-probe":
                failures.append(f"{label} has route na; re-register it as a source disposition")
            continue
        if _is_perf_justified(item.get("route")):
            # 按性能理由交付纯 Go：没有 ARM64 产物，来源符号由三把锁的核验交代（见 `_check_perf_justified`）。
            if item.get("status") == "done":
                covered |= _mapping_sources(item)
            continue
        if item.get("status") != "done":
            continue
        key = item.get("target_key") or {}
        asm = str(key.get("asm_file") or item.get("asm_file") or "")
        path = _mapping_asm_path(item, t, proj)
        record = item.get("build_record")
        info: Dict[str, Any] = {}
        problems: List[str] = []
        if record:
            info, problems = _generation_record_link(Path(record), path, symbol)
            recorded = str(item.get("build_record_sha256") or "")
            if info.get("sha256") and info["sha256"] != recorded:
                problems.append(f"generation record {record} changed after registration; re-register with --build-record")
            if not problems and not _mapping_sources(item) <= _mapping_sources(info):
                problems.append("source symbols do not match the generation record")
        elif _is_c2plan9_route(item.get("route") or ""):
            problems.append("missing generation record; re-register with --build-record")
        if fresh is not None:
            if (not asm or path is None or not path.is_file() or path.suffix != ".s"
                    or path.is_symlink() or path.resolve().parent != (proj.resolve() / pkg)
                    or key.get("symbol") != symbol or _norm_pkg(key.get("package")) != pkg):
                problems.append("missing or mismatched ARM64 assembly path, package or entry")
            else:
                asm = path.resolve().relative_to(proj.resolve()).as_posix()
                active = ((fresh.get("activity") or {}).get(asm) or {}).get("active") or {}
                header = inspect_asm_header(path.read_text(encoding="utf-8", errors="ignore"))
                if active.get("arm64") is not True or symbol not in header["text_symbols"] or not header["dual_tags_ok"]:
                    problems.append(f"{asm} has no active dual-tagged ARM64 TEXT for {symbol}")
                if header["c2plan9_generated"] and not record:
                    problems.append("c2plan9 artifact requires --build-record")
        if not problems and (record or fresh is not None):
            receipt = item.get("gate_receipt")
            if not receipt:
                problems.append("missing gate receipt; re-register with --gate-receipt")
            else:
                reason = _receipt_problem(Path(receipt), symbol, pkg, asm, info, proj, source_digest=source_digest)
                if reason:
                    problems.append(reason)
        sources = _mapping_sources(item)
        if fresh is not None:
            # 跨文件时只在本文件计入显式来源，生成记录中的来源也须与本文件的登记一致。
            required = {str(s).lstrip("·") for s in t.get("symbols") or []}
            sources = {str(s).lstrip("·") for s in item.get("sources") or []}
            if not sources or not sources <= required or (record and sources != _mapping_sources(info) & required):
                problems.append("missing or unrelated source symbols")
            for disposition in (fresh.get("symbols") or {}).values():
                for caller in disposition.get("callers") or []:
                    entries = caller.get("target_entries") or {}
                    for source in sources & entries.keys():
                        if entries[source] != f"arm64:{asm}:·{symbol}(SB)":
                            problems.append(f"{source}: registered ARM64 delivery differs from the shared dispatch")
        if problems:
            if registering == symbol:
                raise ValueError(f"{label}: " + "; ".join(problems))
            failures.extend(f"{label}: {problem}" for problem in problems)
        else:
            covered |= sources
    return covered


def _check_target_provenance(
    t: Dict[str, Any], doc: Dict[str, Any], failures: List[str], warnings: List[str]
) -> None:
    """校验已迁移目标是否记录了对应生成器溯源、算子 ID 以及修复记录或免修说明。"""
    tid = t.get("id", "<unknown>")
    if t.get("status") != "migrated" or t.get("kernel_kind") == "hw-probe":
        return
    route = str(t.get("route") or "").lower()
    if any(k in route for k in C2PLAN9_ROUTE_KEYS):
        if not t.get("c2plan9_generated"):
            failures.append(
                f"Target {tid} route {route!r} lacks c2plan9 provenance "
                "(--c2plan9-generated, or an arm64 file whose header names c2plan9.py)"
            )
    elif any(k in route for k in ASM2ARM_ROUTE_KEYS):
        if not t.get("asm2arm_generated"):
            failures.append(
                f"Target {tid} route {route!r} lacks asm2arm provenance "
                "(--asm2arm-generated, or an arm64 file whose header names asm2arm_tool)"
            )
    elif _is_avo_route(route) and not t.get("avo_generated"):
        failures.append(f"Target {tid} route {route!r} lacks avo provenance (--asm-file with an avo header)")
    if not str(t.get("operator_id") or "").strip():
        failures.append(
            f"Target {tid} has no operator_id; pass --operator-id <matched operator>, "
            "or `none` when the briefs matched no operator"
        )
    if not (doc.get("fixes") or []) and not str(t.get("fix_note") or "").strip():
        failures.append(
            f"Target {tid} has neither a fix record nor a fix_note; record fixes with "
            "state_manager.py fix, or pass --fix-note \"<why no fix was needed>\""
        )


def _check_eval_report(work_dir: Path, failures: List[str], warnings: List[str]) -> None:
    """校验可选的 reports/eval_report.json 结构与对比口径；文件缺失时仅给出告警。"""
    path = work_dir / "reports" / "eval_report.json"
    if not path.is_file():
        warnings.append(
            "reports/eval_report.json 缺失：未与官方 arm64 实测对比时须在交付说明写明，不得编造数字"
        )
        return
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        failures.append(f"reports/eval_report.json 无法解析：{exc}")
        return
    method = doc.get("method") or {}
    protocol = str(method.get("protocol") or "")
    if "-benchtime=" not in protocol or "-count=" not in protocol:
        failures.append("eval_report.json 的 method.protocol 必须写明 -benchtime 与 -count")
    if not str(method.get("official_tree") or "").strip():
        failures.append("eval_report.json 缺少 method.official_tree（官方实现路径）")
    vs = ((doc.get("performance") or {}).get("vs_official")) or {}
    if not isinstance(vs, dict) or not vs:
        failures.append("eval_report.json 的 performance.vs_official 为空")
        return
    for bench, row in vs.items():
        if not isinstance(row, dict):
            failures.append(f"eval_report.json 的 {bench} 不是对象")
            continue
        main = row.get("geomean_mine_over_official")
        rows_only = row.get("geomean_mine_over_official_fastgo_rows_only")
        if not isinstance(main, (int, float)):
            failures.append(f"eval_report.json 的 {bench} 缺少 geomean_mine_over_official")
            continue
        if rows_only is None:
            continue
        if not isinstance(rows_only, (int, float)):
            failures.append(f"eval_report.json 的 {bench} 的 fastgo 专属行几何平均不是数字")
            continue
        main_wl = row.get("workloads")
        only_wl = row.get("fastgo_rows_workloads")
        if not isinstance(only_wl, int):
            failures.append(
                f"eval_report.json 的 {bench} 给了 fastgo 专属行几何平均，却没有 fastgo_rows_workloads；"
                "两列的负载数必须都能核对"
            )
            continue
        if isinstance(main_wl, int) and main_wl < only_wl:
            failures.append(
                f"eval_report.json 的 {bench} 主值只统计了 {main_wl} 个负载，少于 fastgo 专属行的 {only_wl} 个；"
                "主值必须包含对照行，fastgo 专属行只能作为补充列"
            )


def _csrc_manifest_problem(work_dir: Path) -> Optional[str]:
    """已导出的 reports/csrc_manifest.json 缺失、为空或不可解析时返回原因，否则返回 None。"""
    manifest = work_dir / "reports" / "csrc_manifest.json"
    if not manifest.is_file():
        return "reports/csrc_manifest.json 缺失：运行 migration_workspace.py patch 导出 build/csrc"
    try:
        doc = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return f"reports/csrc_manifest.json 无法解析：{exc}"
    return None if doc.get("files") else "reports/csrc_manifest.json 没有登记任何 C 源文件"


def _check_csrc_manifest(work_dir: Path, targets: List[Dict[str, Any]], failures: List[str], warnings: List[str]) -> None:
    """校验 c2plan9 目标对应的 C 源文件或已导出清单存在，确保交付物可复现。

    阶段 5 只要求 C 源在手：清单由 `migration_workspace.py patch` 产出，而 patch 自己要先过门禁，
    所以清单必须已导出只能在阶段 6 结束时判（`_require_csrc_manifest`）。
    """
    if not any(t.get("c2plan9_generated") for t in targets):
        return
    if (work_dir / "reports" / "csrc_manifest.json").is_file():
        problem = _csrc_manifest_problem(work_dir)
        if problem:
            failures.append(problem)
        return
    csrc = work_dir / "build" / "csrc"
    if csrc.is_dir() and any(p.is_file() for p in csrc.rglob("*.c")):
        return
    failures.append(
        "存在 c2plan9 生成的入口，但 build/csrc 与 reports/csrc_manifest.json 都缺失："
        "先把 C 源放进 $WORK_DIR/build/csrc，再运行 migration_workspace.py patch 导出，否则交付补丁无法复现 *_arm64.s"
    )


def _require_csrc_manifest(work_dir: Path, targets: List[Dict[str, Any]], project_root: Optional[Path] = None) -> None:
    """阶段 6 结束前，c2plan9 目标必须已有非空清单，否则交付补丁无法复现 *_arm64.s。"""
    for target in targets:
        for symbol, item in sorted((target.get("symbol_map") or {}).items()):
            if item.get("status") != "done" or not item.get("build_record"):
                continue
            _, problems = _generation_record_link(
                Path(str(item["build_record"])), _mapping_asm_path(item, target, project_root), symbol
            )
            if problems:
                raise ValueError(f"阶段 6 cannot be closed, entry {symbol} of {target.get('id')}: " + "; ".join(problems))
    if not any(t.get("c2plan9_generated") for t in targets):
        return
    problem = _csrc_manifest_problem(work_dir)
    if problem:
        raise ValueError(f"阶段 6 cannot be closed: {problem}")
    # 闭合前核对可重建性：登记记录用到的输入与依赖都要在归档里，并在空目录里实际重编、逐符号比较。
    # 存在 c2plan9 入口时上面的检查已保证清单存在。
    if (work_dir / "reports" / "csrc_manifest.json").is_file():
        from migration_workspace import check_rebuildable

        for item in check_rebuildable(work_dir / "reports"):
            raise ValueError(f"阶段 6 cannot be closed, the C source archive cannot rebuild the kernels: {item}")


def cmd_fix(args: argparse.Namespace) -> int:
    """向状态文档的 fixes 列表追加一条问题修复记录。"""
    doc = load_state(args.work_dir)
    doc["fixes"].append({
        "time": now_iso(),
        "summary": args.summary,
        "root_cause": args.root_cause or "",
        "action": args.action or "",
        "files": args.files or [],
    })
    save_state(args.work_dir, doc)
    return 0


def fmt_duration(start_s: str, end_s: str) -> str:
    """计算两个本地时间字符串的耗时并格式化为中文分秒，缺失或无效时返回状态文本。"""
    if not start_s or not end_s:
        return "未完成"
    try:
        dt = int((datetime.strptime(end_s, "%Y-%m-%d %H:%M:%S") - datetime.strptime(start_s, "%Y-%m-%d %H:%M:%S")).total_seconds())
        if dt < 0:
            dt = 0
        m, s = divmod(dt, 60)
        return f"{m}分{s:02d}秒"
    except ValueError:
        return "-"


def changed_files_from_baseline(work_dir: Path, project_root: Optional[Path]) -> List[str]:
    """列出工作副本相对 source_baseline.json 基线提交的全部变更与未跟踪文件。

    即使工作副本内已产生本地提交导致 `git status` 为空，仍按基线 commit 准确比对。
    """
    if not project_root or not project_root.is_dir():
        return []
    baseline_file = work_dir / "reports" / "source_baseline.json"
    head = load_json_dict(baseline_file).get("head")
    if head:
        try:
            diff_out = subprocess.check_output(
                ["git", "-C", str(project_root), "diff", "--name-status", "--no-renames", "-z", head],
                stderr=subprocess.DEVNULL,
            )
            untracked_out = subprocess.check_output(
                ["git", "-C", str(project_root), "ls-files", "--others", "--exclude-standard", "-z"],
                stderr=subprocess.DEVNULL,
            )
            seen: Dict[str, str] = {}
            fields = diff_out.split(b"\0")
            for idx in range(0, len(fields) - 1, 2):
                status = fields[idx].decode("ascii", "replace").strip()
                path = os.fsdecode(fields[idx + 1])
                if status and path:
                    seen[path] = f"{status} {path}"
            for raw in untracked_out.split(b"\0"):
                path = os.fsdecode(raw)
                if path and path not in seen:
                    seen[path] = f"A {path}"
            return [seen[k] for k in sorted(seen)]
        except (OSError, subprocess.SubprocessError):
            pass
    try:
        out = subprocess.check_output(
            ["git", "-C", str(project_root), "status", "--short", "--no-renames", "-z", "--untracked-files=all"],
            stderr=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    rows: List[str] = []
    for rec in out.split(b"\0"):
        if not rec:
            continue
        status = rec[:2].decode("ascii", "replace").strip()
        path = os.fsdecode(rec[3:])
        if path:
            rows.append(f"{status} {path}")
    return rows


_X86_MACRO = r"(?:__x86_64__|__amd64__|__i386__|_M_X64)"
_X86_GUARD_RE = re.compile(rf"\b{_X86_MACRO}\b")
_NEGATED_X86_GUARD_RE = re.compile(rf"#\s*ifndef\s+{_X86_MACRO}|!\s*\(?\s*defined\s*\(?\s*{_X86_MACRO}")
_NON_X86_ARCH_RE = re.compile(r"\b(?:__aarch64__|__arm64__|_M_ARM64|__arm__)\b")


def _is_x86_exclusive_guard(directive: str) -> bool:
    """预处理分支只在 x86 上编译时为 True；x86 宏被否定或与非 x86 架构宏并列时都不算。"""
    return (
        bool(_X86_GUARD_RE.search(directive))
        and not _NEGATED_X86_GUARD_RE.search(directive)
        and not _NON_X86_ARCH_RE.search(directive)
    )


def _is_amd64_only_go_file(path: Path, txt: str) -> bool:
    """判断 Go 源文件是否仅限 amd64 平台编译（依据文件名后缀或头部构建标签）。"""
    if "_amd64." in path.name:
        return True
    for tag in extract_build_tags(txt):
        if "amd64" in tag and "!amd64" not in tag and "arm64" not in tag:
            return True
    return False


def _scan_c_lines_for_unguarded_x86(lines: List[Tuple[int, str]], rel: str) -> List[str]:
    """扫描带行号的 C 代码行，检出未受 x86 专属预处理宏保护的 x86 内建函数与头文件。"""
    hits: List[str] = []
    guard_stack: List[bool] = []
    for ln_no, raw in lines:
        s = raw.strip()
        if s.startswith("#"):
            if re.match(r"#\s*(?:if|ifdef|ifndef)\b", s):
                guard_stack.append(_is_x86_exclusive_guard(s))
                continue
            if re.match(r"#\s*elif\b", s):
                if guard_stack:
                    guard_stack[-1] = _is_x86_exclusive_guard(s)
                continue
            if re.match(r"#\s*else\b", s):
                if guard_stack:
                    guard_stack[-1] = False
                continue
            if re.match(r"#\s*endif\b", s):
                if guard_stack:
                    guard_stack.pop()
                continue
        if any(guard_stack):
            continue
        if s.startswith("//"):
            continue
        x86, inline, _ = c_arch_signals(s)
        # 生成源的任意内联汇编均需复核。CGO 交付沿用原指令范围，不能因 asm("yield") 拒绝 ARM。
        if x86 or (inline and re.search(r"\b(?:__asm__|asm\s+volatile)\b", s)):
            hits.append(
                f"Unguarded x86 CGO intrinsic/header in {rel}:{ln_no} "
                "(wrap with #if defined(__x86_64__) or provide ARM64 branch)"
            )
    return hits


def _check_unguarded_cgo_x86(proj: Path) -> List[str]:
    """扫描非 amd64 专属的 CGO 文件及同目录 C/H 源码，返回未加架构守卫的 x86 代码告警。"""
    if not proj.is_dir():
        return []
    hits: List[str] = []
    cgo_dirs_non_amd64_only: Dict[Path, bool] = {}
    go_cgo_files: List[Tuple[Path, str]] = []
    for gp in sorted(proj.rglob("*.go")):
        rel = gp.relative_to(proj).as_posix()
        if _in_excluded_dir(rel) or gp.name.endswith("_test.go"):
            continue
        txt = gp.read_text(encoding="utf-8", errors="ignore")
        if 'import "C"' not in txt:
            continue
        amd64_only = _is_amd64_only_go_file(gp, txt)
        if not amd64_only:
            cgo_dirs_non_amd64_only[gp.parent] = True
            go_cgo_files.append((gp, txt))
        else:
            cgo_dirs_non_amd64_only.setdefault(gp.parent, False)

    for gp, txt in go_cgo_files:
        rel = gp.relative_to(proj).as_posix()
        c_lines: List[Tuple[int, str]] = []
        in_block = False
        for i, ln in enumerate(txt.splitlines(), 1):
            if ln.strip() == 'import "C"':
                break
            if "/*" in ln:
                in_block = True
            if in_block:
                # 外层是 Go 的 CGO 序言，单行块注释内部也是真实 C 源码。
                c_lines.append((i, ln.strip().removeprefix("/*").removesuffix("*/")))
            elif ln.strip().startswith("//") and not ln.strip().startswith(("//go:build", "// +build")):
                c_lines.append((i, ln.strip()[2:]))
            if "*/" in ln:
                in_block = False
        hits.extend(_scan_c_lines_for_unguarded_x86(c_lines, rel))

    for ext in ("*.c", "*.h"):
        for cp in sorted(proj.rglob(ext)):
            rel = cp.relative_to(proj).as_posix()
            if _in_excluded_dir(rel) or "_amd64." in cp.name:
                continue
            if not cgo_dirs_non_amd64_only.get(cp.parent, False):
                continue
            txt = cp.read_text(encoding="utf-8", errors="ignore")
            hits.extend(_scan_c_lines_for_unguarded_x86(list(enumerate(txt.splitlines(), 1)), rel))
    return hits


_PENDING_ID_RE = re.compile(r"^-\s*id:\s*([A-Za-z0-9_.:-]+)")


def _parse_pending_item_ids(path: Path) -> List[str]:
    """从阶段 1/2 待确认项 Markdown 中提取全部 `- id: <id>` 条目标识。"""
    try:
        text = path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return []
    ids: List[str] = []
    for line in text.splitlines():
        m = _PENDING_ID_RE.match(line)
        if m:
            ids.append(m.group(1))
    return ids


def _switch_backup_dir(work_dir: Path, dep: str) -> Path:
    """计算某依赖切换前原文件备份目录，保留 `.`、`-` 与 `_` 以保持兼容路径格式。"""
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", dep) or "dep"
    return work_dir / "reports" / "switch_backup" / safe


def _append_switch_failure(work_dir: Path, entry: Dict[str, Any], reason: str) -> None:
    """向 reports/switch_failures.txt 追加一条依赖切换失败审计日志。"""
    p = work_dir / "reports" / "switch_failures.txt"
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("a", encoding="utf-8") as fh:
        fh.write(f"{now_iso()}\t{entry.get('dep', '')}\t{entry.get('kind', '')}\t{reason}\n")


def _find_switch_item(items: List[Dict[str, Any]], dep: str) -> Dict[str, Any]:
    """按依赖名称查找 switch_items 记录，未找到时抛出 ValueError。"""
    for item in items:
        if item.get("dep") == dep:
            return item
    raise ValueError(f"Dependency switch item not found: {dep} (run switch --action plan first)")


def _rollback_switch_item(work_dir: Path, proj: Path, entry: Dict[str, Any]) -> List[str]:
    """从备份目录恢复依赖切换涉及的文件并记录回滚时间。"""
    backup = Path(entry.get("backup_dir") or _switch_backup_dir(work_dir, str(entry.get("dep", ""))))
    restored: List[str] = []
    for rel in entry.get("backed_up") or []:
        src = backup / rel
        if not src.is_file():
            continue
        dst = proj / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        restored.append(rel)
    entry["rolled_back_at"] = now_iso()
    return restored


def _switch_module_files(proj: Path, entry: Dict[str, Any]) -> Tuple[List[Tuple[str, Path]], List[Tuple[str, Path]]]:
    """取切换登记涉及的 go.mod 与 go.sum（相对路径, 实际路径）；未登记时回退根 go.mod 与同目录 go.sum。"""
    files = [str(rel) for rel in (entry.get("files") or [])]
    gomods = list(dict.fromkeys(rel for rel in files if Path(rel).name == "go.mod")) or ["go.mod"]
    gosums = list(dict.fromkeys(rel for rel in files if Path(rel).name == "go.sum"))
    if not gosums:
        gosums = list(dict.fromkeys(str(Path(rel).parent / "go.sum") for rel in gomods))
    return [(rel, proj / rel) for rel in gomods], [(rel, proj / rel) for rel in gosums]


def _is_local_replace_target(target: str) -> bool:
    """判断 replace 目标是否为本机路径形态（以 . 或 / 开头，或绝对路径）。"""
    text = str(target or "").strip()
    return bool(text) and (text.startswith((".", "/")) or Path(text).is_absolute())


def _verify_switch_item(proj: Path, entry: Dict[str, Any]) -> List[str]:
    """校验单条依赖切换的文件存在性、二进制架构及登记的各 go.mod/go.sum 目标引用。"""
    problems: List[str] = []
    kind = str(entry.get("kind") or "replace")
    target = str(entry.get("target") or "")
    if kind == "skip":
        return problems
    for rel in entry.get("files") or []:
        f = proj / rel
        if not f.is_file():
            problems.append(f"recorded file missing after switch: {rel}")
            continue
        if f.suffix in (".so", ".a"):
            try:
                out = subprocess.run(["file", str(f)], capture_output=True, text=True, timeout=30).stdout
            except (OSError, subprocess.SubprocessError):
                out = ""
            if out and "aarch64" not in out:
                problems.append(f"binary is not aarch64: {rel} ({out.strip()})")
    if kind in ("replace", "path") and target:
        # 远端 module@version 形式的 replace 目标不在盘上，只有本地路径形态才查存在性
        if kind == "path" or target.startswith((".", "/")):
            cand = Path(target)
            resolved = cand if cand.is_absolute() else (proj / cand)
            if not resolved.exists():
                problems.append(f"switch target does not exist: {target}")
    gomods, gosums = _switch_module_files(proj, entry)
    if kind == "replace" and target:
        for rel, gomod in gomods:
            if not gomod.is_file():
                problems.append(f"recorded go.mod missing after switch: {rel}")
            elif target not in gomod.read_text(encoding="utf-8", errors="ignore"):
                problems.append(f"{rel} does not reference switched target: {target}")
    if kind == "version" and target:
        dep = str(entry.get("dep") or "")
        req_re = re.compile(rf"(?m)^\s*(?:require\s+)?{re.escape(dep)}\s+{re.escape(target)}(?:\s|$)")
        for rel, gomod in gomods:
            if not gomod.is_file():
                problems.append(f"{rel} missing; cannot verify version switch")
            elif not req_re.search(gomod.read_text(encoding="utf-8", errors="ignore")):
                problems.append(f"{rel} does not require {dep} {target}")
        for rel, gosum in gosums:
            if not gosum.is_file():
                problems.append(f"{rel} missing; cannot verify version switch")
                continue
            gosum_txt = gosum.read_text(encoding="utf-8", errors="ignore")
            if f"{dep} {target} " not in gosum_txt and f"{dep} {target}/go.mod" not in gosum_txt:
                problems.append(f"{rel} has no entry for {dep} {target}")
    if not entry.get("files") and not target:
        problems.append("switch item records neither --files nor --target; nothing to verify")
    return problems


def default_project_root(work_dir: Path) -> Path:
    """未传 --project-root 时的工作副本路径：读 source_baseline.json 的 project；旧记录回退 $WORK_DIR/source。"""
    project = load_json_dict(work_dir / "reports" / "source_baseline.json").get("project")
    return Path(project) if project else work_dir / "source"


def cmd_switch(args: argparse.Namespace) -> int:
    """管理阶段 3 依赖切换台账：支持 plan（含备份）、record、verify 与 rollback。"""
    doc = load_state(args.work_dir)
    items: List[Dict[str, Any]] = doc.setdefault("switch_items", [])
    proj = args.project_root or default_project_root(args.work_dir)
    action = args.action

    if action == "plan":
        if not args.dep:
            raise ValueError("switch --action plan requires --dep")
        entry = next((i for i in items if i.get("dep") == args.dep), None)
        if entry is None:
            entry = {"dep": args.dep}
            items.append(entry)
        entry["kind"] = args.kind or "replace"
        entry["target"] = args.target or ""
        if entry["kind"] == "replace":
            entry["portable_warning"] = _is_local_replace_target(entry["target"])
            entry["portable_warning_detail"] = (
                "补丁与 go.mod 不可跨机复用；交付前改为远端 module@version，或在报告中写明该本机路径"
                if entry["portable_warning"] else ""
            )
        entry["files"] = list(args.files or [])
        entry["status"] = "planned"
        entry["planned_at"] = now_iso()
        entry["note"] = args.note or entry.get("note", "")
        backup = _switch_backup_dir(args.work_dir, args.dep)
        backed: List[str] = []
        for rel in entry["files"]:
            src = proj / rel
            if not src.is_file():
                continue
            dst = backup / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            backed.append(rel)
        entry["backup_dir"] = str(backup)
        entry["backed_up"] = backed
        save_state(args.work_dir, doc)
        print(json.dumps({
            "dep": entry["dep"],
            "kind": entry["kind"],
            "status": entry["status"],
            "backed_up": backed,
            "backup_dir": entry["backup_dir"],
        }, ensure_ascii=False, indent=2))
        return 0

    if action == "record":
        if not args.dep or not args.result:
            raise ValueError("switch --action record requires --dep and --result applied|failed")
        entry = _find_switch_item(items, args.dep)
        entry["recorded_at"] = now_iso()
        entry["note"] = args.note or entry.get("note", "")
        if args.result == "applied":
            entry["status"] = "applied"
        else:
            entry["status"] = "failed"
            _append_switch_failure(args.work_dir, entry, args.note or "switch reported failed")
            if args.rollback:
                entry["rolled_back"] = _rollback_switch_item(args.work_dir, proj, entry)
                entry["status"] = "rolled-back"
        save_state(args.work_dir, doc)
        print(json.dumps({"dep": entry["dep"], "status": entry["status"]}, ensure_ascii=False, indent=2))
        return 0

    if action == "verify":
        targets = [i for i in items if (not args.dep or i.get("dep") == args.dep)]
        if not targets:
            raise ValueError("switch --action verify found no matching items (run --action plan first)")
        problems: List[str] = []
        for entry in targets:
            item_problems = _verify_switch_item(proj, entry)
            if item_problems:
                entry["status"] = "failed"
                entry["verify_problems"] = item_problems
                problems.extend(f"{entry.get('dep')}: {p}" for p in item_problems)
                _append_switch_failure(args.work_dir, entry, "; ".join(item_problems))
            else:
                entry["status"] = "verified"
                entry["verified_at"] = now_iso()
                entry.pop("verify_problems", None)
        save_state(args.work_dir, doc)
        print(json.dumps({
            "verified": [e["dep"] for e in targets if e.get("status") == "verified"],
            "problems": problems,
        }, ensure_ascii=False, indent=2))
        return 0 if not problems else 2

    if action == "rollback":
        if not args.dep:
            raise ValueError("switch --action rollback requires --dep")
        entry = _find_switch_item(items, args.dep)
        restored = _rollback_switch_item(args.work_dir, proj, entry)
        entry["status"] = "rolled-back"
        save_state(args.work_dir, doc)
        print(json.dumps({"dep": entry["dep"], "restored": restored, "status": entry["status"]}, ensure_ascii=False, indent=2))
        return 0

    raise ValueError(f"Unsupported switch action: {action}")


def _accel_original_digest_problem(entries: Any, af: Path, rel: str) -> str:
    """skipped 项必须仍是基线原件：基线缺失、条目缺失或摘要不一致都如实报告失败原因。"""
    if not isinstance(entries, dict) or not entries:
        return "no source baseline entries; cannot prove the file is still the original"
    entry = entries.get(rel)
    if not isinstance(entry, list) or len(entry) != 2 or not isinstance(entry[1], str):
        return f"no usable baseline digest for the original file (entry={entry!r})"
    if hash_file_sha256(af) != entry[1]:
        return "file content differs from the original baseline snapshot; the recorded skip decision no longer applies"
    return ""


def _check_accel_tags(
    doc: Dict[str, Any],
    accels: List[Dict[str, Any]],
    proj: Path,
    work_dir: Path,
    failures: List[str],
) -> None:
    """按真实构建活动性重验加速标签台账：done 须两端均生效，skipped 须仍是原件且活动性未变。

    工具核实：以确认入档的判定上下文对当前源文件重跑一次 classify_constraints（同一
    上下文一个批次），只认 active 的 amd64/arm64 两布尔，不认 verdict 或标签文本子串
    （`!arm64`、架构矛盾、含 arm64 的其他标签、文件缺失在旧子串检查下都能通过）。
    上下文复核复用 confirmed_asm_context，登记的 go 工具必须存在且可执行，缺工具不得
    回退系统 go；台账为空也必须与当前预检候选集合核对一致（重扫后未重新确认即在此拦
    下），两侧都为空的旧流程不追加任何构建要求；当前预检的每个候选都必须在台账中
    （按路径计数，不用集合去重），重扫后不再入候选的历史项由本函数重新分类，不以清单
    成员资格下结论；skipped 项按基线摘要核对仍是原件，且当前活动性须与登记时确认的
    布尔一致。备注文本属人审记录，不构成实测证明。
    """
    label = "accel_tag_targets"
    preflight_path = work_dir / "reports" / "preflight.json"
    try:
        records = _accel_index(accels)
        current = _accel_preflight_candidates(work_dir)
    except ValueError as exc:
        failures.append(f"{label}: {exc}")
        return
    if not records and not current:
        return
    for path, item in records.items():
        if item.get("status") not in ("done", "pending", "skipped"):
            failures.append(f"accel_tag_target {path}: invalid status {item.get('status')!r}")
    pending_accels = [a["path"] for a in accels if a.get("status") == "pending"]
    if pending_accels:
        failures.append(f"Unresolved missing_arm64_accel_files ({len(pending_accels)}): {', '.join(pending_accels)}")
    try:
        ctx = confirmed_asm_context(doc, preflight_path)
    except ValueError as exc:
        failures.append(f"{label}: {exc}")
        return
    go_bin = str(ctx.get("go_bin") or "")
    if not os.path.isabs(go_bin) or not os.path.isfile(go_bin) or not os.access(go_bin, os.X_OK):
        failures.append(
            f"{label}: recorded go tool {go_bin!r} is missing or not an executable absolute path; "
            "rerun preflight and confirm (no fallback to a system go)"
        )
        return
    absent = sorted(current.keys() - records.keys())
    if absent:
        failures.append(
            f"{label}: current preflight candidate set {absent} missing from accel_tag_targets "
            "(rescan keeps history items, but every current candidate must be re-confirmed); "
            "rerun preflight and confirm"
        )
        return
    if not proj.is_dir():
        failures.append(f"{label}: project copy not found at {proj}; cannot verify build activity")
        return
    decided = [a for a in accels if a.get("status") in ("done", "skipped")]
    if not decided:
        return
    try:
        ensure_plan9_analyzer()
        from plan9_api import PreparationError, classify_constraints  # type: ignore

        outcome = classify_constraints(
            proj, work_dir, go_bin, [str(a["path"]) for a in decided],
            tags=str(ctx.get("tags") or ""), go_version=str(ctx.get("go_version") or ""),
            amd64_level=int(ctx.get("amd64_level") or 1), cgo=bool(ctx.get("cgo")),
        )
    except (ImportError, PreparationError, OSError, ValueError, TypeError, subprocess.SubprocessError) as exc:
        failures.append(
            f"{label}: build-activity re-classification failed ({exc}); rerun preflight and confirm"
        )
        return
    active_map: Dict[str, Dict[str, bool]] = outcome.get("active") or {}
    reasons: Dict[str, str] = outcome.get("reasons") or {}
    entries = None
    if any(a["status"] == "skipped" for a in decided):
        entries = load_json_dict(work_dir / "reports" / "source_baseline.json").get("entries")
    for a in decided:
        rel = a["path"]
        af = proj / rel
        if not af.is_file() or af.resolve() != proj.resolve() / rel:
            failures.append(f"accel_tag_target {rel}: source file missing or symlinked in project copy")
            continue
        if a.get("status") == "skipped":
            digest_problem = _accel_original_digest_problem(entries, af, rel)
            if digest_problem:
                failures.append(f"accel_tag_target {rel}: {digest_problem}")
                continue
        probe = active_map.get(rel)
        if probe is None:
            failures.append(
                f"accel_tag_target {rel}: build activity unclassified "
                f"({reasons.get(rel) or 'no verdict'}); rerun preflight and confirm"
            )
            continue
        if a.get("status") == "done":
            if probe.get("amd64") is not True or probe.get("arm64") is not True:
                failures.append(
                    f"accel_tag_target {rel} marked done but build activity is "
                    f"amd64={probe.get('amd64')} arm64={probe.get('arm64')}; both endpoints must select the file"
                )
        elif not str(a.get("note") or "").strip():
            failures.append(f"accel_tag_target {rel} marked skipped without a specific non-empty reason")
        elif type(a.get("amd64_active")) is not bool or type(a.get("arm64_active")) is not bool:
            failures.append(
                f"accel_tag_target {rel} marked skipped without recorded confirmed build activity; "
                "re-register it with accel-tag --status skipped"
            )
        elif (probe.get("amd64"), probe.get("arm64")) != (a.get("amd64_active"), a.get("arm64_active")):
            failures.append(
                f"accel_tag_target {rel} marked skipped but current build activity "
                f"amd64={probe.get('amd64')} arm64={probe.get('arm64')} differs from the confirmed "
                f"amd64={a.get('amd64_active')} arm64={a.get('arm64_active')}; "
                "re-check the file and the recorded reason"
            )


def _check_repo_receipt(work_dir: Path, doc: Dict[str, Any], failures: List[str]) -> bool:
    """校验阶段 5 全仓回归回执的存在性、非 dry-run 与通过状态，返回是否通过。

    Plan 9 已迁移、Sonic Native 已完成或 C++ 委托已合入，任一成立都必须有实测回执。
    """
    repo_receipt = work_dir / "reports" / "repo_gate_receipt.json"
    targets = doc.get("required_targets") or []
    has_migrated = any(t.get("status") in ("migrated", PERF_JUSTIFIED_PURE_GO) for t in targets)
    sonic_done = any(str(e.get("status")) == "done" for e in (doc.get("sonic_native_targets") or []))
    cpp_merged = any(d.get("status") in ("applied", "verified") for d in (doc.get("delegations") or []))
    if repo_receipt.is_file():
        try:
            rdoc = json.loads(repo_receipt.read_text(encoding="utf-8"))
            if rdoc.get("dry_run"):
                failures.append(f"repo_gate_receipt.json 是 dry-run 计划，不是实测证据：{repo_receipt}")
            elif rdoc.get("passed"):
                return True
            else:
                failures.append(f"Full-repo 阶段 5 gate receipt failed: {repo_receipt}")
        except (OSError, ValueError):
            failures.append(f"Corrupt repo_gate_receipt.json: {repo_receipt}")
    elif has_migrated or sonic_done or cpp_merged:
        failures.append("Missing required 阶段 5 full-repo gate receipt: reports/repo_gate_receipt.json (run go_verify_gate.py repo)")
    return False


def _index_final_abba(work_dir: Path) -> Tuple[Dict[Tuple[str, str], Dict[str, Any]], List[str]]:
    """读取自动放置的 final 回执，与显式指定的回执执行相同的校验。"""
    path = work_dir / "build/verify/abba/final/results.json"
    if not path.exists():
        return {}, []
    try:
        summary = _load_abba_receipt(str(path), "final")
    except (OSError, ValueError, TypeError) as exc:
        return {}, [str(exc)]
    return {(e["package_dir"], e["entry"]): e for e in summary["entries"]}, []


def _delivered_abba_names(t: Dict[str, Any]) -> List[str]:
    """目标须逐项实测的交付入口名：完成交付映射优先，旧式登记回退源符号与目标 ID。

    多源合并为一个交付入口时只需一份实测；改名后的入口以登记名为准。route=na 的源端处置
    没有 ARM64 产物，从来不是交付：它们记在 source_dispositions 并由 gate 单独重验，
    不进入逐交付 ABBA 清单。
    """
    mapping = t.get("symbol_map") or {}
    names = sorted(str(k) for k, v in mapping.items()
                   if v.get("status") == "done" and k and not _is_na_route(v.get("route") or ""))
    if names or t.get("source_dispositions"):
        return names
    names = [str(s).lstrip("·") for s in (t.get("symbols") or []) if s]
    if names:
        return names
    tid = str(t.get("id") or "")
    return [tid] if tid else []


def _bound_final_abba(
    t: Dict[str, Any], work_dir: Path, failures: List[str]
) -> Optional[Dict[str, Any]]:
    """显式登记也必须重读原始结果，不沿用状态中的历史成功结论。"""
    bound = (t.get("abba") or {}).get("final")
    if not bound:
        return None
    tid = t.get("id", "<unknown>")
    if bound.get("mode") != "final":
        failures.append(f"Target {tid} bound final ABBA evidence declares mode {bound.get('mode')!r}")
        return None
    path = work_dir / str(bound.get("receipt") or "")
    if not path.is_file():
        failures.append(f"Target {tid} bound final ABBA receipt missing: {path}")
        return None
    try:
        summary = _load_abba_receipt(str(path), "final")
    except (OSError, ValueError, TypeError) as exc:
        failures.append(f"Target {tid} invalid final ABBA receipt: {exc}")
        return None
    pkg, name = bound.get("package_dir"), bound.get("entry")
    evidence = _abba_entry_evidence(summary, pkg, name)
    if not evidence:
        failures.append(f"Target {tid} bound final ABBA receipt {path} no longer contains {pkg}/{name}")
    return evidence


def _entry_final_abba(t, name, index, work_dir, failures):
    """登记过的入口只认其当前原始回执，即使丢失也不得用旧索引替代。"""
    pkg = _norm_pkg(t.get("package"))
    item = (t.get("symbol_map") or {}).get(name) or {}
    bound = (item.get("abba") or {}).get("final")
    if not bound:
        legacy = (t.get("abba") or {}).get("final")
        if legacy and legacy.get("entry") == name:
            bound = legacy
    if not bound:
        return index.get((pkg, name))
    label = f"{t.get('id')} entry {name}"
    if bound.get("entry") != name or _norm_pkg(bound.get("package_dir")) != pkg:
        failures.append(f"Target {label} bound final ABBA evidence does not match {pkg}/{name}")
        return None
    return _bound_final_abba({"id": label, "abba": {"final": bound}}, work_dir, failures)


def _review_dispositions(
    doc: Dict[str, Any], work_dir: Path, proj: Path, *, args: Optional[argparse.Namespace] = None,
    registering: Optional[Tuple[str, str]] = None, failures: Optional[List[str]] = None,
) -> set:
    """登记、重新确认与验收按包重查一次。验收只报告问题，不覆盖已登记的证据。"""
    targets = doc.get("required_targets") or []
    packages = {_norm_pkg(t.get("package")) for t in targets if t.get("source_dispositions")}
    if args:
        packages.intersection_update({_norm_pkg(args.pkg)})
    if not packages:
        return packages
    from go_verify_gate import package_source_digest
    ensure_plan9_analyzer()
    from plan9_api import compare_evidence, evidence_for_symbol

    grouped: Dict[str, List[Dict[str, Any]]] = {pkg: [] for pkg in packages}
    for t in targets:
        pkg = _norm_pkg(t.get("package"))
        if pkg in grouped and t.get("kernel_kind") != "hw-probe":
            grouped[pkg].append(t)
    for pkg, group in grouped.items():
        try:
            fresh = _verify_dispositions_evidence(doc, group, proj, work_dir, args)
            digest = package_source_digest(proj, pkg)["digest"]
        except (ValueError, OSError, KeyError, RuntimeError, subprocess.SubprocessError) as exc:
            reason = f"source disposition verification failed for {pkg}: {exc}"
            if registering:
                raise ValueError(reason) from exc
            if failures is not None:
                failures.append(reason)
                continue
            for t in group:
                for rec in (t.get("source_dispositions") or {}).values():
                    rec.update(status="pending", pending_reason=reason)
                if t.get("source_dispositions"):
                    _refresh_target_status(t, covered=set())
            continue

        problems: List[str] = []
        entry = args.symbol if args and not registering and args.source_symbol else None
        delivered = {
            t["id"]: _verified_delivery_sources(t, proj, problems, fresh=fresh, source_digest=digest, registering=entry)
            for t in group
        }
        package_delivery = set().union(*delivered.values())
        for t in group:
            tid = t["id"]
            dispositions = t.get("source_dispositions") or {}
            required = {str(s).lstrip("·") for s in t.get("symbols") or []}
            source = proj / t["asm_file"]
            actual = set(inspect_asm_header(source.read_text(encoding="utf-8", errors="ignore"))["text_symbols"]) \
                if source.is_file() else set()
            if actual != required or not required:
                problems.append(f"Target {tid} source TEXT symbols differ from confirm; rerun preflight and confirm")
            covered = set(delivered[tid])
            for symbol, rec in sorted(dispositions.items()):
                label = f"Target {tid} source disposition {symbol}"
                item = (fresh.get("symbols") or {}).get(symbol) or {}
                compute = set(item.get("compute_sources") or [])
                issues = []
                if rec.get("route") != "na" or symbol not in required or (item.get("asm") or {}).get("file") != t["asm_file"]:
                    issues.append("wrong route, target file or source symbol")
                if item.get("verdict") != "qualified" or not compute:
                    issues.extend(item.get("reasons") or ["no qualified query with compute sources"])
                if symbol in package_delivery:
                    issues.append("delivery coverage and source dispositions are mutually exclusive")
                if registering == (tid, symbol):
                    if issues:
                        raise ValueError(f"{label} is not a provable pure platform query: " + "; ".join(issues))
                    rec["evidence"] = evidence_for_symbol(fresh, symbol)
                else:
                    issues.extend(compare_evidence(rec.get("evidence") or {}, fresh, symbol=symbol))
                if not compute <= package_delivery:
                    issues.append(f"dispatch sources {sorted(compute - package_delivery)} have no registered delivery")
                if failures is not None:
                    if rec.get("status") != "done":
                        issues.append(f"status is {rec.get('status')!r}; re-register the disposition or delivery")
                else:
                    rec["status"] = "pending" if issues else "done"
                    if issues:
                        rec["pending_reason"] = "; ".join(issues)
                    else:
                        rec.pop("pending_reason", None)
                if issues:
                    problems.append(f"{label}: " + "; ".join(issues))
                else:
                    covered.add(symbol)
            if failures is not None:
                if not delivered[tid] or covered != required:
                    problems.append(f"Target {tid} needs real delivery and complete source coverage; "
                                    f"uncovered symbols: {sorted(required - covered)}")
            else:
                _refresh_target_status(t, covered=covered if actual == required and delivered[tid] else set())
        if failures is not None:
            failures.extend(problems)
    return packages


def _declared_asm(t: Dict[str, Any], name: str) -> str:
    """入口登记的 ARM64 汇编路径：入口映射优先，其次文件级声明。"""
    item = (t.get("symbol_map") or {}).get(name) or {}
    return str((item.get("target_key") or {}).get("asm_file") or item.get("asm_file") or t.get("arm64_file") or "")


def _entry_asm_digests(t: Dict[str, Any], name: str, proj: Path) -> List[str]:
    """入口登记的 ARM64 汇编在当前源码树里的摘要，供核对重测回执测的是不是交付的文件。"""
    path = _declared_asm_file(_declared_asm(t, name), proj)
    return [_sha256_cached(path)] if path and path.is_file() else []


def _check_perf_justified(doc: Dict[str, Any], t: Dict[str, Any], work_dir: Path, failures: List[str]) -> None:
    """`perf-justified-pure-go` 的最终验收：逐入口重读 final 回执，核对交付策略、退化证据与人工确认。"""
    tid = t.get("id", "<unknown>")
    mapping = t.get("symbol_map") or {}
    names = sorted(name for name, item in mapping.items() if _is_perf_justified(item.get("route")))
    if not names:
        failures.append(
            f"Target {tid} is registered as {PERF_JUSTIFIED_PURE_GO} without a per-symbol entry; "
            "re-register it with --source-symbol"
        )
        return
    policy = delivery_policy(doc)
    index, _ = _index_final_abba(work_dir)
    for name in names:
        label = f"Target {tid} entry {name}"
        evidence = _entry_final_abba(t, name, index, work_dir, failures)
        key = f"{_norm_pkg(t.get('package'))}/{name}#{PERF_JUSTIFIED_PURE_GO}"
        problem = perf_justified_problem(policy, evidence, (doc.get("signoffs") or {}).get(key), f"Target {label}")
        if problem:
            failures.append(problem)


def _check_targets_abba_and_freshness(
    doc: Dict[str, Any],
    work_dir: Path,
    proj: Path,
    repo_passed: bool,
    failures: List[str],
    warnings: List[str],
    disclosures: Optional[List[Dict[str, Any]]] = None,
) -> None:
    """逐项核验强制迁移目标的汇编产物、双标签、溯源、源码新鲜度、ABBA 与路线锁。"""
    targets: List[Dict[str, Any]] = doc.get("required_targets", [])
    package_digests: Dict[str, str] = {}
    abba_by_pkg_entry, abba_problems = _index_final_abba(work_dir)
    failures.extend(abba_problems)
    skill_builtin = _is_skill_builtin_locked(doc)
    mixed_packages = _review_dispositions(doc, work_dir, proj, failures=failures)
    probes = {t.get("id") or "<unknown>": t for t in targets if t.get("kernel_kind") == "hw-probe"}
    if probes:
        current = (load_json_dict(work_dir / "reports" / "preflight.json").get("project") or {}).get("plan9_asm") or {}
        context = doc.get("asm_judgment_context") or {}
        if context != current.get("constraint_context"):
            failures.append(f"hw-probe {sorted(probes)}: missing or changed preflight context")
        failures.extend(_probe_failures(probes, proj, work_dir, context))
        for path, target in probes.items():
            if (target.get("status") != "na" or not str(target.get("exempt_reason") or "").strip()
                    or target.get("asm_file") != path):
                failures.append(f"hw-probe {path}: require a matching source and documented na decision")

    for t in targets:
        tid = t.get("id", "<unknown>")
        unresolved = _performance_labels(t, "regressed_unfixed")
        for label in unresolved:
            failures.append(f"Target {label} has unresolved micro-input performance regression (apply cutoff dispatch or exempt_reason)")
        if t.get("status") == PERF_JUSTIFIED_PURE_GO or any(
            _is_perf_justified(item.get("route")) for item in (t.get("symbol_map") or {}).values()
        ):
            # 按性能理由交付纯 Go：没有 ARM64 产物，只核验三把锁。
            _check_perf_justified(doc, t, work_dir, failures)
            continue
        if t.get("kernel_kind") != "hw-probe" and t.get("status") != "migrated":
            failures.append(
                f"Actionable amd64 Plan 9 target {tid} must be migrated to arm64 asm "
                f"(got status={t.get('status')!r}; pure-Go fallback / na is forbidden)"
            )
        # 记录链与覆盖对未完成的文件同样核对：剩余源符号要能定位到缺哪条有效记录。
        mixed = _norm_pkg(t.get("package")) in mixed_packages
        if not mixed:
            covered = _verified_delivery_sources(t, proj, failures)
            if t.get("symbol_map"):
                for symbol in t.get("symbols") or []:
                    name = str(symbol).lstrip("·")
                    if name not in covered:
                        failures.append(f"Target {tid}: no valid generation record covers source symbol {name}")
            elif t.get("c2plan9_generated") and t.get("status") == "migrated":
                failures.append(f"Target {tid} was registered without source symbols and a generation record; "
                                "re-register with --source-symbol, --build-record and --gate-receipt")
        if t.get("status") != "migrated":
            continue
        insp: Optional[Dict[str, bool]] = None
        if t.get("arm64_file") and proj.is_dir():
            ap = Path(t["arm64_file"])
            if not ap.is_absolute():
                ap = proj / ap
            if not ap.is_file():
                failures.append(f"Target {tid} declared arm64_file does not exist: {t['arm64_file']}")
            else:
                insp = _inspect_asm_artifact(ap)

        has_abi0 = bool(t.get("abi0_verified") or (insp and insp.get("has_text_symbol") and repo_passed))
        has_dual = bool(t.get("dual_tags_ok") or (insp and insp.get("dual_tags_ok")))
        if not has_abi0:
            failures.append(f"Target {tid} missing ABI0 verification (--abi0-verified or valid TEXT symbol + passed repo gate)")
        if not has_dual:
            failures.append(f"Target {tid} missing Go 1.16+ dual build tags (`//go:build` + `// +build`)")
        _check_target_provenance(t, doc, failures, warnings)
        if not mixed:
            _check_target_freshness(t, proj, failures, warnings, package_digests)
        if t.get("kernel_kind") != "hw-probe" and (mixed or doc.get("track") in ("perf-kernel", "generator")):
            names = _delivered_abba_names(t)
            missing: List[str] = []
            for name in names:
                evidence = _entry_final_abba(t, name, abba_by_pkg_entry, work_dir, failures)
                if evidence is None:
                    missing.append(name)
                    continue
                # 逐入口结果各自判定并保留：多入口目标的失败消息必须指明是哪个交付入口。
                item = (t.get("symbol_map") or {}).get(name) or {}
                disposition = item if len(names) > 1 or "regressed_unfixed" in item else t
                label = tid if len(names) == 1 else f"{tid} entry {name}"
                t_eval = {
                    **t,
                    "id": label,
                    "abba": {**(t.get("abba") or {}), "final": evidence},
                    "selected_isa": _entry_declared_isa(t, name),
                    "cutoff_applied": disposition.get("cutoff_applied"),
                    "exempt_reason": disposition.get("exempt_reason"),
                }
                _check_target_abba(
                    t_eval, failures, warnings, require_measurements=mixed, disclosures=disclosures,
                    retune={"label": label, "asm_digests": _entry_asm_digests(t, name, proj)},
                )
            if missing:
                listing = ", ".join(missing)
                if t.get("has_benchmarks") is False and not mixed:
                    warnings.append(
                        f"Target {tid} has no benchmarks; ABBA performance evidence was not produced (missing: {listing})"
                    )
                else:
                    failures.append(
                        f"Target {tid} has no final ABBA evidence for delivered entry(es) {listing} "
                        "(run plan9_verify_entries.py run --mode final, then state_manager.py entry --abba-receipt final=<results.json>)"
                    )
            bound = (t.get("abba") or {}).get("final")
            if bound and bound.get("entry") not in names:
                _bound_final_abba(t, work_dir, failures)
                warnings.append(
                    f"Target {tid} bound final ABBA evidence is for {bound.get('package_dir')}/{bound.get('entry')}, "
                    "which is not a delivered entry of this target; check the registered entry name"
                )

        route_str = str(t.get("route") or "")
        exempt_str = str(t.get("exempt_reason") or "")
        if skill_builtin:
            if _is_avo_route(route_str) or t.get("avo_generated") or (insp and insp.get("avo_generated")) or ("avo" in exempt_str.lower()):
                failures.append(
                    f"Target {tid} used avo route while locked to perf-kernel (skill-builtin)"
                )


def _check_workspace_hygiene(
    doc: Dict[str, Any],
    work_dir: Path,
    proj: Path,
    source_root: Optional[Path],
    failures: List[str],
    warnings: List[str],
) -> None:
    """检查遗留草稿、散落 C 文件与调试测试、未守卫 CGO x86 代码以及原始源码只读校验。"""
    for note_path in (work_dir / "reports" / "CONTINUATION_NOTES.md", work_dir / "CONTINUATION_NOTES.md"):
        if note_path.is_file():
            failures.append(f"Forbidden partial continuation artifact present: {note_path}")

    if proj.is_dir():
        cont = [
            p for p in proj.rglob("CONTINUATION_NOTES.md")
            if not _in_excluded_dir(p.relative_to(proj).as_posix())
        ]
        if cont:
            failures.append(f"Forbidden CONTINUATION_NOTES.md in project copy: {cont[0]}")

        baseline_entries = load_json_dict(work_dir / "reports" / "source_baseline.json").get("entries") or {}
        # 已登记为 applied/verified 的 C++ 委托落盘文件是合法新增 .c；其余非 CGO 目录新增 .c 一律拦截。
        delegated_files = {
            str(rel) for item in (doc.get("delegations") or [])
            if item.get("status") in ("applied", "verified")
            for rel in (item.get("applied_files") or [])
        }
        for cp in proj.rglob("*.c"):
            rel = cp.relative_to(proj).as_posix()
            if _in_excluded_dir(rel) or rel in baseline_entries or rel in delegated_files:
                continue
            pkg_has_cgo = any(
                'import "C"' in gp.read_text(encoding="utf-8", errors="ignore")
                for gp in cp.parent.glob("*.go")
            )
            if not pkg_has_cgo:
                failures.append(f"Stray non-CGO .c file inside Go package dir (move to $WORK_DIR/build/csrc/): {rel}")

        stray_debug_re = re.compile(r"(?:_probe_test|_debug_.*_test|_tier_bench_test)\.go$")
        for gp in proj.rglob("*_test.go"):
            rel = gp.relative_to(proj).as_posix()
            if _in_excluded_dir(rel) or rel in baseline_entries:
                continue
            if stray_debug_re.search(gp.name):
                failures.append(f"Stray debug/probe test file must be removed before patch export: {rel}")

        failures.extend(_check_unguarded_cgo_x86(proj))

    # 校验原始 SOURCE_ROOT 与起始基线逐字节一致
    baseline_file = work_dir / "reports" / "source_baseline.json"
    if baseline_file.is_file():
        try:
            from migration_workspace import require_unchanged
            bdata = json.loads(baseline_file.read_text(encoding="utf-8"))
            src = source_root or Path(bdata.get("source") or doc.get("source_root", ""))
            if src.is_dir():
                require_unchanged(src, bdata["entries"], snapshot_mode=bdata.get("snapshot_mode"))
            else:
                warnings.append(f"Source root not mounted for checksum check: {src}")
        except ValueError as exc:
            failures.append(str(exc))
        except (OSError, ImportError) as exc:
            warnings.append(f"Could not verify baseline checksum: {exc}")


def _gate_common(
    doc: Dict[str, Any],
    work_dir: Path,
    proj: Path,
    source_root: Optional[Path],
    targets: List[Dict[str, Any]],
    accels: List[Dict[str, Any]],
    failures: List[str],
    warnings: List[str],
) -> bool:
    """所有路线共用的门禁：阶段确认、待确认项、依赖切换、加速标签、全仓回执与工作区洁净。

    返回全仓回归回执是否通过，供 Plan 9 路线继续核对。
    """
    if not doc.get("track"):
        failures.append("Track not selected in migration_state.json (run state_manager.py confirm)")
    # 确认时判定上下文仅作诊断：验收命令继承 GOFLAGS/GOAMD64/CGO_ENABLED 等环境，
    # gate 没有完整 build context 记录可比，证据不足以自动宣称上下文一致或不一致，
    # 不得据此判失败；语义与构建要求仍须按真实构建记录独立验证。
    ctx = doc.get("asm_judgment_context") or {}
    if ctx.get("classified"):
        warnings.append(
            "asm_judgment_context at confirm time (tags=%r cgo=%r amd64_level=%r "
            "go_version=%r requested=%r): acceptance commands inherit GOFLAGS/GOAMD64/"
            "CGO_ENABLED from the environment and no complete build-context record is "
            "compared here; treat the recorded judgment scope as unverified evidence and "
            "re-check against the real build records"
            % (ctx.get("tags") or "", bool(ctx.get("cgo")), ctx.get("amd64_level") or 1,
               ctx.get("go_version") or "", ctx.get("go_version_requested") or ""))
    actionable = [t for t in targets if t.get("kernel_kind") != "hw-probe"]
    if actionable and doc.get("track") == "lightweight":
        failures.append("Forbidden track 'lightweight' while actionable amd64 Plan 9 asm targets exist")
    if targets and not doc.get("decisions"):
        failures.append("No 阶段 3 user decisions recorded in migration_state.json")

    # 阶段 3 前置产物：待确认项必须逐条有决策记录，依赖切换项必须全部 verified
    decisions = doc.get("decisions") or {}
    for pend_name in ("stage_1_pending_items.md", "stage_2_pending_items.md"):
        pend_file = work_dir / "reports" / pend_name
        if not pend_file.is_file():
            continue
        for item_id in _parse_pending_item_ids(pend_file):
            alias_id = DECISION_ALIASES.get(item_id)
            if item_id not in decisions and (not alias_id or alias_id not in decisions):
                failures.append(
                    f"Unresolved 阶段 3 pending item {item_id} from {pend_name} "
                    f"(run state_manager.py decision --id {item_id} --choice <option>)"
                )

    for item in doc.get("switch_items") or []:
        if item.get("status") != "verified":
            failures.append(
                f"Dependency switch item {item.get('dep')} not verified "
                f"(status={item.get('status')!r}; run state_manager.py switch --action verify --dep {item.get('dep')})"
            )
        if item.get("portable_warning"):
            warnings.append(
                f"Dependency switch item {item.get('dep')} uses a local-path replace target {item.get('target')}: "
                f"{item.get('portable_warning_detail') or 'the patch cannot be reused on another machine'}"
            )

    _check_accel_tags(doc, accels, proj, work_dir, failures)
    repo_passed = _check_repo_receipt(work_dir, doc, failures)
    _check_workspace_hygiene(doc, work_dir, proj, source_root, failures, warnings)
    _check_eval_report(work_dir, failures, warnings)
    _check_scalar_oracles(doc, work_dir, failures, proj if proj and proj.is_dir() else None)
    return repo_passed


def _gate_plan9(
    doc: Dict[str, Any],
    work_dir: Path,
    proj: Path,
    targets: List[Dict[str, Any]],
    repo_passed: bool,
    failures: List[str],
    warnings: List[str],
    disclosures: List[Dict[str, Any]],
) -> None:
    """Plan 9 路线的独立门禁：目标完成度、产物与溯源、ABBA、源码新鲜度与 C 源清单。"""
    if not targets:
        return
    pending = [t["id"] for t in targets if t.get("status") == "pending"]
    if pending:
        failures.append(f"Incomplete required_targets still pending ({len(pending)}): {', '.join(pending)}")

    in_prog = [t["id"] for t in targets if t.get("status") == "in_progress"]
    if in_prog:
        failures.append(f"Unfinished in_progress targets ({len(in_prog)}): {', '.join(in_prog)}")

    _check_targets_abba_and_freshness(doc, work_dir, proj, repo_passed, failures, warnings, disclosures)
    _check_csrc_manifest(work_dir, targets, failures, warnings)


def _gate_sonic_native(doc: Dict[str, Any], work_dir: Path, proj: Path, failures: List[str]) -> None:
    """Sonic Native 路线的独立门禁：台账完整性、产物形态、C++ 委托前置与 loader 切换决策。"""
    entries: List[Dict[str, Any]] = doc.get("sonic_native_targets") or []
    decisions = doc.get("decisions") or {}

    def _choice(key: str) -> str:
        return str((decisions.get(key) or {}).get("choice") or "").strip()

    if not entries:
        if "sonic-native" in (_choice("generator_route"), _choice("dep_generator_route")):
            skipped = {_choice(key) for key in ("env_asm2arm_toolchain", "generator_route", "dep_generator_route")}
            if "skip_sonic_native" not in skipped:
                failures.append(
                    "generator_route=sonic-native 但没有任何 sonic_native_targets 登记"
                    "（运行 state_manager.py sonic-entry，或登记 skip_sonic_native 决策）"
                )
        return

    scope = doc.get("sonic_native_scope") or {}
    adapt_files = [str(x) for x in (scope.get("c_adapt_files") or [])]
    if adapt_files and _choice("dep_native_c_delegation") == "delegate":
        record = _delegation_record(doc, "sonic_native_c_adapt")
        if record is None:
            failures.append(
                "需源码级适配的 Sonic Native C 源选择了 dep_native_c_delegation=delegate，"
                "但 delegations 里没有 applied/verified 的 sonic_native_c_adapt 记录"
            )
        else:
            for rel in record.get("applied_files") or []:
                if not (proj / str(rel)).is_file():
                    failures.append(f"delegated Sonic Native C file missing on disk: {rel}")

    preflight = load_json_dict(work_dir / "reports" / "preflight.json") or {}
    confirmed_vl = ((preflight.get("host") or {}).get("capabilities") or {}).get("sve_vl_bytes")
    for entry in entries:
        eid = entry.get("id") or "<unknown>"
        status = str(entry.get("status") or "")
        if status in ("pending", "in_progress"):
            failures.append(f"Sonic Native target {eid} not finished (status={status!r})")
            continue
        if status != "done":
            continue
        mode = str(entry.get("mode") or "")
        problems = _sonic_output_problems(proj, mode, entry.get("output_files") or [])
        mode_problem = _sonic_entry_mode_problem(doc, mode, work_dir)
        if mode_problem:
            problems.append(mode_problem)
        if mode == "SL" and not entry.get("zero_branch_checked"):
            problems.append("SL entry has no zero_branch_checked record")
        if str(entry.get("tier") or "") == "sve" and entry.get("vl_bytes") != confirmed_vl:
            problems.append(
                f"tier=sve vl_bytes={entry.get('vl_bytes')!r} does not match the preflight confirmed "
                f"sve_vl_bytes={confirmed_vl!r}"
            )
        failures.extend(f"Sonic Native target {eid}: {problem}" for problem in problems)

    loader = ((preflight.get("project") or {}).get("generators") or {}).get("sonic_loader") or {}
    needs_switch = bool(loader.get("needs_switch_review") or scope.get("loader_needs_switch"))
    jit_done = [e for e in entries if str(e.get("mode")) == "JIT" and str(e.get("status")) == "done"]
    if not (jit_done and needs_switch):
        return
    choice = _choice("dep_sonic_loader_switch")
    upstream = str(loader.get("upstream_module") or "")
    if choice in ("remote_replace_or_require", "local_replace_loader"):
        item = next((i for i in (doc.get("switch_items") or []) if i.get("dep") == upstream), None)
        if item is None or item.get("status") != "verified":
            failures.append(
                "存在 mode=JIT 的已完成项且预检标记 sonic_loader.needs_switch_review："
                f"dep_sonic_loader_switch={choice} 要求 switch_items 里有 {upstream or 'loader'} 且 status=verified"
            )
    elif choice == "fallback_sl_exception":
        failures.append(
            "dep_sonic_loader_switch=fallback_sl_exception 禁止存在 mode=JIT 的已完成项："
            f"{', '.join(str(e.get('id') or '') for e in jit_done)}"
        )


def _gate_cgo_and_cpp(doc: Dict[str, Any], proj: Path, failures: List[str]) -> None:
    """独立 C/C++ 委托路线的门禁：选择 delegate 时必须有 standalone_cpp 委托记录且文件落盘。"""
    decisions = doc.get("decisions") or {}
    if str((decisions.get("dep_standalone_cpp") or {}).get("choice") or "").strip() != "delegate":
        return
    record = _delegation_record(doc, "standalone_cpp")
    if record is None:
        failures.append(
            "dep_standalone_cpp=delegate 但 delegations 里没有 applied/verified 的 standalone_cpp 记录"
            "（运行 state_manager.py delegation --purpose standalone_cpp）"
        )
        return
    for rel in record.get("applied_files") or []:
        if not (proj / str(rel)).is_file():
            failures.append(f"delegated standalone C/C++ file missing on disk: {rel}")


def evaluate_gate(
    doc: Dict[str, Any],
    work_dir: Path,
    project_root: Optional[Path] = None,
    source_root: Optional[Path] = None,
) -> Dict[str, Any]:
    """执行阶段 5 发布门禁检查，防止半成品、未验证目标或脏工作区被交付。"""
    failures: List[str] = []
    warnings: List[str] = []
    disclosures: List[Dict[str, Any]] = []
    targets: List[Dict[str, Any]] = doc.get("required_targets", [])
    accels: List[Dict[str, Any]] = doc.get("accel_tag_targets", [])
    proj = project_root or default_project_root(work_dir)

    repo_passed = _gate_common(doc, work_dir, proj, source_root, targets, accels, failures, warnings)
    _gate_plan9(doc, work_dir, proj, targets, repo_passed, failures, warnings, disclosures)
    _gate_sonic_native(doc, work_dir, proj, failures)
    _gate_cgo_and_cpp(doc, proj, failures)

    counts = {
        "total": len(targets),
        "pending": sum(1 for t in targets if t.get("status") == "pending"),
        "in_progress": sum(1 for t in targets if t.get("status") == "in_progress"),
        "migrated": sum(1 for t in targets if t.get("status") == "migrated"),
        "na": sum(1 for t in targets if t.get("status") == "na"),
        "perf_justified_pure_go": sum(1 for t in targets if t.get("status") == PERF_JUSTIFIED_PURE_GO),
    }
    return {"passed": len(failures) == 0, "failures": failures, "warnings": warnings, "counts": counts,
            "disclosures": disclosures}


def _repo_receipt_path(work_dir: Path) -> Optional[Path]:
    """返回全仓回归回执路径；文件不存在时返回 None。"""
    cand = work_dir / "reports" / "repo_gate_receipt.json"
    return cand if cand.is_file() else None


def _collect_delivery_inputs(work_dir: Path) -> Dict[str, Any]:
    """只读收集阶段 6 总结报告可引用的全部运行产物快照，缺失项返回空值或空列表。"""
    reports = work_dir / "reports"
    verify = work_dir / "build" / "verify"
    repo_receipt = load_json_dict(_repo_receipt_path(work_dir)) or None
    pkg_receipts: List[Dict[str, Any]] = []
    if verify.is_dir():
        for p in sorted(verify.glob("pkg_*_gate.json")):
            doc = load_json_dict(p)
            if doc:
                pkg_receipts.append(doc)
    abba_results: List[Dict[str, Any]] = []
    if verify.is_dir():
        for p in sorted(verify.glob("abba/*/results.json")):
            doc = load_json_dict(p)
            if doc:
                abba_results.append(doc)
    binary_files: List[str] = []
    bf = reports / "binary_files.txt"
    if bf.is_file():
        try:
            binary_files = [ln.strip() for ln in bf.read_text(encoding="utf-8", errors="ignore").splitlines() if ln.strip()]
        except OSError:
            binary_files = []
    return {
        "preflight": load_json_dict(reports / "preflight.json") or None,
        "repo_receipt": repo_receipt,
        "pkg_receipts": pkg_receipts,
        "abba_results": abba_results,
        "profile": load_json_dict(reports / "profile_coverage.json") or None,
        "dep_analysis": load_json_dict(reports / "stage_2_analysis.json") or None,
        "binary_files": binary_files,
        "baseline": load_json_dict(reports / "source_baseline.json") or None,
    }


def _abba_scan(abba_results: List[Dict[str, Any]]) -> Tuple[List[str], List[str]]:
    """从 ABBA 结果集合中提取去重排序后的待验证项列表与功能失败项列表。"""
    pending: List[str] = []
    failed: List[str] = []
    for res in abba_results:
        mode = str(res.get("mode") or "?")
        for entry in res.get("entries") or []:
            name = f"{entry.get('package_dir', '')}/{entry.get('entry', '')}".strip("/")
            for vname, variant in (entry.get("variants") or {}).items():
                variant = variant or {}
                if str(variant.get("functional", "")) == "failed":
                    failed.append(f"{name}（{mode} / {vname}）")
                    continue
                if str(variant.get("performance", "")) == "待验证":
                    pending.append(f"{name}（{mode} / {vname}）")
            if str(entry.get("reason", "")).find("待验证") >= 0:
                pending.append(f"{name}（{mode}）")
    return sorted(set(pending)), sorted(set(failed))


def _changed_file_rows(doc: Dict[str, Any], changed: List[str]) -> List[List[str]]:
    """将基线差异文件列表与修复、切换、加速标签及汇编目标台账关联为报表行。"""
    detail: Dict[str, Dict[str, str]] = {}

    def put(path: str, desc: str, reason: str, source: str) -> None:
        """为单个文件路径登记修改描述、原因与来源，已填描述与原因不被后续覆盖。"""
        if not path:
            return
        cur = detail.setdefault(path, {"desc": "", "reason": "", "source": ""})
        if not cur["desc"]:
            cur["desc"] = desc
        if not cur["reason"]:
            cur["reason"] = reason
        if source and source not in cur["source"]:
            cur["source"] = (cur["source"] + " / " + source) if cur["source"] else source

    for fx in doc.get("fixes") or []:
        for path in fx.get("files") or []:
            put(path, fx.get("action") or fx.get("summary", ""), fx.get("root_cause", ""), "修复记录")
    for item in doc.get("switch_items") or []:
        for path in item.get("files") or []:
            put(
                path,
                f"依赖切换 {item.get('kind', '-')} → {item.get('target') or '-'}",
                "命中免检清单的 ARM 适配依赖",
                "依赖切换",
            )
    for accel in doc.get("accel_tag_targets") or []:
        status = str(accel.get("status") or "")
        if status == "done":
            put(accel.get("path", ""), "构建标签补入 arm64", "纯 Go 加速开关缺 arm64", "加速标签")
        elif status == "skipped":
            put(
                accel.get("path", ""),
                "保留原构建标签（人工审查）",
                str(accel.get("note") or "按真实构建活动复核后保留架构限制"),
                "加速标签",
            )
    for t in doc.get("required_targets") or []:
        arm = t.get("arm64_file") or ""
        put(
            arm,
            "新增 arm64 汇编实现",
            f"amd64 Plan 9 汇编缺 arm64 对应物（{', '.join(t.get('isa_tags') or []) or 'SCALAR'}）",
            "强制迁移目标",
        )

    rows: List[List[str]] = []
    for entry in changed:
        parts = entry.split(None, 1)
        status = parts[0] if len(parts) == 2 else ""
        path = parts[1] if len(parts) == 2 else entry
        info = detail.get(path, {})
        rows.append([
            path,
            status or "-",
            info.get("desc") or "未记录",
            info.get("reason") or "未记录",
            info.get("source") or "基线差异",
        ])
    return rows


def _classify_changed(path: str) -> str:
    """按文件名后缀与构建配置约定归类改动文件，用于报告修改统计。"""
    name = Path(path).name
    if name.endswith(".go"):
        return "源码文件"
    if name.endswith(".s") or name.endswith(".S"):
        return "Go 汇编文件"
    if name in ("go.mod", "go.sum", "go.work", "Makefile", "makefile", "GNUmakefile", "BUILD", "BUILD.bazel", "WORKSPACE", "MODULE.bazel", ".bazelrc", "BLADE_ROOT") or name.endswith(".bzl"):
        return "构建配置文件"
    return "其他"


def _native_touched(doc: Dict[str, Any]) -> bool:
    """判断本轮迁移是否涉及 sonic 或 asm2arm Native 优化路径。"""
    for item in (doc.get("entries") or []) + (doc.get("required_targets") or []):
        blob = f"{item.get('route', '')} {item.get('generated_by', '')}".lower()
        if "sonic" in blob or "asm2arm" in blob:
            return True
    return bool(doc.get("sonic_native_targets"))


def _avo_targets(doc: Dict[str, Any]) -> List[str]:
    """收集路线或生成器标记为 avo 的强制迁移目标 ID 列表。"""
    out: List[str] = []
    for t in doc.get("required_targets") or []:
        blob = f"{t.get('route', '')} {t.get('generated_by', '')}".lower()
        if "avo" in blob:
            out.append(t.get("id", ""))
    return [x for x in out if x]


def _abba_cell(t: Dict[str, Any]) -> str:
    """将目标的 final ABBA 证据格式化为目标清单表格中的单行单元格文本。"""
    override = str(t.get("abba_cell_text") or "")
    if override:
        return override
    evidence = (t.get("abba") or {}).get("final")
    if not evidence:
        return "未实测"
    if not evidence.get("perf_compared"):
        return "仅功能"
    if not evidence.get("selected") or evidence.get("selected") == evidence.get("baseline"):
        return "落选"
    reason = str(evidence.get("selection_reason") or "-")
    ratio = evidence.get("geomean_ratio")
    return f"{reason} {ratio}" if isinstance(ratio, (int, float)) else reason


def _resolve_target_abba_view(
    t: Dict[str, Any],
    abba_index: Dict[Tuple[str, str], Dict[str, Any]],
    work_dir: Path,
) -> Dict[str, Any]:
    """报告视角的目标 ABBA 视图：与门禁同源补齐自动索引证据并保留逐入口结果。

    已迁移的非 hw-probe 目标按交付入口逐项解析；单入口目标把证据补进 `abba.final`，
    多入口目标生成逐入口单元格文本与 `abba_per_entry` 列表，使报告与门禁结论一致。
    """
    if t.get("kernel_kind") == "hw-probe" or t.get("status") != "migrated":
        return t
    names = _delivered_abba_names(t)
    if not names:
        return t
    per = [(name, _entry_final_abba(t, name, abba_index, work_dir, [])) for name in names]
    if not any(ev is not None for _, ev in per):
        return {**t, "abba": {k: v for k, v in (t.get("abba") or {}).items() if k != "final"}}
    if len(per) == 1:
        name, ev = per[0]
        if ev is None:
            return t
        return {**t, "abba": {**(t.get("abba") or {}), "final": ev}}
    cell = "; ".join(
        f"{name}:{_abba_cell({'abba': {'final': ev}}) if ev else '未实测'}" for name, ev in per
    )
    return {**t, "abba_cell_text": cell, "abba_per_entry": per}


def _collect_summary_facts(doc: Dict[str, Any], work_dir: Path, proj: Optional[Path]) -> Dict[str, Any]:
    """聚合阶段 6 总结报告所需的全部运行事实与派生索引。"""
    changed = changed_files_from_baseline(work_dir, proj if (proj and proj.is_dir()) else None)
    inputs = _collect_delivery_inputs(work_dir)
    preflight = inputs["preflight"] or {}
    host = preflight.get("host") or {}
    project = preflight.get("project") or {}
    repo_receipt = inputs["repo_receipt"] or {}
    gate = doc.get("gate") or {}
    delivery = doc.get("delivery") or {}
    targets = doc.get("required_targets") or []
    switch_items = doc.get("switch_items") or []
    host_arch = str(host.get("arch") or "")
    build_sys = project.get("build_system") or {}
    go_mod = build_sys.get("go_mod") or {}
    phases = doc["phases"]
    unprofiled = [t.get("id", "") for t in targets if not t.get("covered") or t.get("profile_status") not in ("covered",)]
    cutoff_targets = [label for t in targets for label in _performance_labels(t, "cutoff_applied")]
    abba_pending, abba_failed = _abba_scan(inputs["abba_results"])
    unknown_mods = [
        str(m.get("name", "")) for m in (inputs["dep_analysis"] or {}).get("modules", []) or []
        if "待验证" in str(m.get("verdict", ""))
    ]
    baseline_ok = bool(inputs["baseline"]) and not [w for w in (gate.get("warnings") or []) if "baseline" in w or "checksum" in w]
    caps = host.get("capabilities") or {}
    vl_b = caps.get("sve_vl_bytes")
    vl_desc = f"{vl_b}B ({int(vl_b) * 8}-bit, {caps.get('sve_vl_source') or 'unknown'})" if vl_b else ("不支持 SVE" if not caps.get("sve") else "未知")
    # 报告与门禁读同一份自动索引并按交付入口逐项解析，避免“门禁已过、报告仍称缺证据”。
    abba_index, _ = _index_final_abba(work_dir)
    resolved_targets = [_resolve_target_abba_view(t, abba_index, work_dir) for t in targets]
    return {
        "changed": changed,
        "inputs": inputs,
        "host": host,
        "project": project,
        "repo_receipt": repo_receipt,
        "repo_steps": repo_receipt.get("steps") or [],
        "gate": gate,
        "delivery": delivery,
        "targets": resolved_targets,
        "switch_items": switch_items,
        "host_arch": host_arch,
        "build_sys": build_sys,
        "go_mod": go_mod,
        "phases": phases,
        "unprofiled": unprofiled,
        "cutoff_targets": cutoff_targets,
        "abba_pending": abba_pending,
        "abba_failed": abba_failed,
        "unknown_mods": unknown_mods,
        "baseline_ok": baseline_ok,
        "vl_desc": vl_desc,
    }


def _final_evidence(targets: List[Dict[str, Any]]) -> List[Tuple[str, Dict[str, Any]]]:
    """已迁移目标的 final 性能结论，按入口展开成 `(名称, 结论)`；没有结论的给空字典。"""
    found: List[Tuple[str, Dict[str, Any]]] = []
    for t in targets:
        if t.get("status") != "migrated" or t.get("kernel_kind") == "hw-probe":
            continue
        tid, per = t.get("id", ""), t.get("abba_per_entry")
        rows = per if per is not None else [(None, (t.get("abba") or {}).get("final"))]
        found.extend((f"{tid}（入口 {name}）" if name else tid, evidence or {}) for name, evidence in rows)
    return found


def _render_summary_advisory(doc: Dict[str, Any], facts: Dict[str, Any]) -> List[str]:
    """渲染总结报告头信息与「一、重要提示与建议」章节。"""
    phases = facts["phases"]
    ph1_start = (phases.get("1") or {}).get("start", "")
    ph6 = phases.get(DELIVERY_PHASE) or {}
    build_sys = facts["build_sys"]
    gate = facts["gate"]
    host_arch = facts["host_arch"]
    repo_receipt = facts["repo_receipt"]
    delivery = facts["delivery"]
    switch_items = facts["switch_items"]

    lines: List[str] = [
        "# Kunpeng (ARM64) Go 迁移总结报告",
        "",
        f"- 项目：`{doc['source_root']}`",
        f"- 目标机 SVE 向量长度 (VL)：{facts['vl_desc']}",
        f"- 原始源码校验：{'与本轮起始基线一致' if facts['baseline_ok'] else '未完成（见「必须执行」）'}",
        f"- 构建系统：{build_sys.get('primary') or '未记录'}"
        + (f"（封装层：{', '.join(build_sys.get('wrappers') or [])}）" if build_sys.get("wrappers") else ""),
        f"- 迁移路径：`{doc.get('track') or '未记录'}`（{doc.get('track_reason', '')}）",
        f"- 迁移日期：{ph1_start or '未记录'} ~ {ph6.get('end') or '进行中'}",
        f"- 最终状态：{'阶段 5 验收通过' if gate.get('passed') else '未验收（gate 未通过或未执行）'}",
        f"- 生成时间：{now_iso()}",
        "",
        "## 一、重要提示与建议",
        "",
        "### 必须执行",
        "",
        "- [ ] x86 双架构兼容性验证：在 x86 环境对干净副本执行 `git apply reports/migration.patch` 后运行 `go build ./...` 与 `go test ./...`",
    ]
    for warn in gate.get("warnings") or []:
        lines.append(f"- [ ] {warn}")
    if host_arch and host_arch not in ("aarch64", "arm64"):
        lines.append("- [ ] 在鲲鹏 aarch64 主机重跑 `go_verify_gate.py repo`，本轮未在目标机产生实测证据")
    if not repo_receipt:
        lines.append("- [ ] 补跑 `go_verify_gate.py repo` 生成 `reports/repo_gate_receipt.json`")
    if repo_receipt and repo_receipt.get("compat_go") in (None, ""):
        lines.append("- [ ] 指定 `--compat-go` 重跑一次 Go 1.16 兼容构建（本轮未执行）")
    for item in delivery.get("followups") or []:
        lines.append(f"- [ ] {item}")
    disclosures = gate.get("disclosures") or []
    if disclosures:
        lines += ["", "### 性能退化披露", ""]
        for item in disclosures:
            if item.get("kind") != "whole-range-regression":
                continue
            for candidate in item.get("candidates") or []:
                lines.append(
                    f"- `{item.get('target')}` 入口 `{item.get('entry')}`：候选 `{candidate.get('id')}`（`{candidate.get('tier')}`）"
                    f"在每个实测长度上都慢于纯 Go 基线（几何平均比值 `{candidate.get('geomean_ratio')}`，"
                    f"退化长度 {candidate.get('regressed_lengths') or '未按长度解析'}），经调优重测后仍退化，"
                    f"按严格汇编模式交付并在此披露；上一轮回执 `{item.get('previous_receipt')}`"
                )

    lines += ["", "### 建议关注", ""]
    attention: List[str] = []
    if _native_touched(doc):
        attention.append(
            "Native迁移优化仅支持鲲鹏平台运行。此说明仅针对本次新增或更新的 arm64 Native 优化路径，原有 x86 分支保持原来的运行支持范围。"
        )
    avo_ids = _avo_targets(doc)
    if avo_ids:
        attention.append(
            f"avo 生成的内核（{', '.join(avo_ids[:5])}）未进入算子优化流程，性能以 avo 产物为准，后续可回阶段 4 二轮优化"
        )
    if facts["unprofiled"]:
        attention.append(f"以下目标未被基准覆盖，性能排序依据不足：{', '.join(facts['unprofiled'][:8])}")
    if facts["cutoff_targets"]:
        attention.append(f"以下入口已登记长度 cutoff，短输入结果见各自实测：{', '.join(facts['cutoff_targets'][:8])}")
    for label, evidence in _final_evidence(facts["targets"]):
        if evidence.get("short_regressions"):
            attention.append(f"目标 {label} 只按长输入裁定（{(evidence.get('input_focus') or {}).get('basis')}），"
                             f"短输入慢于纯 Go：{', '.join(evidence['short_regressions'][:6])}")
    if facts["abba_pending"] or facts["abba_failed"]:
        attention.append(
            f"ABBA 存在待验证 {len(facts['abba_pending'])} 项、功能失败 {len(facts['abba_failed'])} 项，详见「三、待验证与未实测项」"
        )
    if facts["unknown_mods"]:
        attention.append(f"以下依赖的 ARM 兼容性未知待验证，部署前建议完整功能测试：{', '.join(facts['unknown_mods'][:8])}")
    for item in switch_items:
        if item.get("verify_problems"):
            attention.append(f"依赖 {item.get('dep')} 切换校验曾失败：{'; '.join(item.get('verify_problems') or [])}")
        if item.get("status") == "rolled-back":
            attention.append(f"依赖 {item.get('dep')} 的切换已回滚，需重新确认处置方式")
        if item.get("portable_warning"):
            attention.append(
                f"依赖 {item.get('dep')} 的 replace 目标是本机路径 {item.get('target')}："
                f"{item.get('portable_warning_detail') or '补丁不可跨机复用'}"
            )
    attention.extend(delivery.get("attention") or [])
    lines += [f"- {a}" for a in attention] or ["- 无"]

    lines += [
        "",
        "### 本次迁移产出",
        "",
        f"- `kunpeng_confirmed.md` 新增登记：{', '.join(i.get('dep', '') for i in switch_items) or '无'}",
        f"- 修复记录条数：{len(doc.get('fixes') or [])}（`state_manager.py fix` 登记口径）",
        f"- 全仓回归步骤数：{len(facts['repo_steps'])}（`repo_gate_receipt.json` 实际执行口径）",
        f"- 最终编译状态：{'通过' if repo_receipt.get('passed') else '未记录或未通过'}",
        f"- 编译方式：{'ARM 原生编译' if host_arch in ('aarch64', 'arm64') else ('交叉编译（x86→arm64）' if host_arch else '未记录')}",
    ]
    return lines


def _render_phase_durations(phases: Dict[str, Any]) -> List[str]:
    """渲染「二、各阶段执行时长」表格及合计行。"""
    lines: List[str] = [
        "",
        "## 二、各阶段执行时长",
        "",
        "| 阶段 | 开始时间 | 结束时间 | 耗时 |",
        "| --- | --- | --- | --- |",
    ]
    total_seconds = 0
    open_phases = False
    for ph_id in sorted(phases, key=lambda x: int(x) if x.isdigit() else 99):
        p = phases[ph_id]
        start_s = p.get("start", "")
        end_s = p.get("end", "")
        if p.get("skipped"):
            duration = "跳过"
        elif not start_s:
            duration = "-"
        elif not end_s:
            duration = "已中止" if p.get("abort") else "进行中"
            open_phases = True
        else:
            duration = fmt_duration(start_s, end_s)
            try:
                total_seconds += int(
                    (datetime.strptime(end_s, "%Y-%m-%d %H:%M:%S") - datetime.strptime(start_s, "%Y-%m-%d %H:%M:%S")).total_seconds()
                )
            except ValueError:
                pass
        lines.append(f"| 阶段 {ph_id} | {start_s or '-'} | {end_s or p.get('abort', '-')} | {duration} |")
    m, s = divmod(max(total_seconds, 0), 60)
    caveat = "（不含未闭合的阶段）" if open_phases else ""
    lines.append(f"| **合计** | | | {m}分{s:02d}秒{caveat} |")
    return lines


def _render_pending_and_decisions(doc: Dict[str, Any], facts: Dict[str, Any]) -> List[str]:
    """渲染「三、待验证与未实测项」与「四、关键决策与用户确认」章节。"""
    host_arch = facts["host_arch"]
    repo_receipt = facts["repo_receipt"]
    lines: List[str] = ["", "## 三、待验证与未实测项", ""]
    pending: List[str] = []
    if host_arch and host_arch not in ("aarch64", "arm64"):
        pending.append(f"运行主机为 {host_arch}，ARM64 实测与性能数据未在目标机产生")
    if not repo_receipt:
        pending.append("缺少 `reports/repo_gate_receipt.json`，全仓回归证据不完整")
    if repo_receipt and repo_receipt.get("compat_go") in (None, ""):
        pending.append("未执行 Go 1.16 兼容构建（`compat_go` 未检测到）")
    for tid in facts["unprofiled"]:
        pending.append(f"目标 {tid} 未被基准覆盖（`profile_status` 非 covered）")
    for label, evidence in _final_evidence(facts["targets"]):
        if not evidence or not evidence.get("perf_compared"):
            pending.append(f"目标 {label} 缺少 final ABBA 性能证据")
        elif not evidence.get("selected") or evidence.get("selected") == evidence.get("baseline"):
            pending.append(f"目标 {label} 的 ABBA 入选的是纯 Go 基线（候选落选）")
        elif isinstance(evidence.get("geomean_ratio"), (int, float)) and evidence["geomean_ratio"] > 1.0:
            pending.append(f"目标 {label} 的 ABBA 几何均值 {evidence['geomean_ratio']} 落在噪声带内，未决")
    pending.extend(f"ABBA 待验证：{item}" for item in facts["abba_pending"])
    pending.extend(f"ABBA 功能失败：{item}" for item in facts["abba_failed"])
    pending.extend(f"依赖 {name} 的 ARM 兼容性未知待验证" for name in facts["unknown_mods"])
    pending.append("x86 运行测试未执行，交付后需在 x86 机器补跑")
    lines += [f"- {p}" for p in pending]

    lines += ["", "## 四、关键决策与用户确认", ""]
    if doc["decisions"]:
        for k, v in doc["decisions"].items():
            note = v.get("note", "")
            lines.append(f"- `{k}`: **{v.get('choice', '')}** {('（' + note + '）') if note else ''}")
    else:
        lines.append("- 无额外待确认决策")
    return lines


def _render_targets_and_entries(doc: Dict[str, Any], targets: List[Dict[str, Any]]) -> List[str]:
    """渲染「五、强制迁移目标清单」与「六、Plan 9 入口迁移与优化选型明细」章节。"""
    lines: List[str] = []
    if targets:
        lines += [
            "",
            "## 五、强制迁移目标清单",
            "",
            "| 目标 ID | 行数 | CPU 占比 | 路线 | 选定 ISA | 编译/算子 | ABI0 | 双标签 | 状态 | ABBA | 说明 |",
            "| --- | ---: | ---: | --- | --- | :---: | :---: | :---: | --- | --- | --- |",
        ]
        for t in targets:
            gen_cell = t.get("operator_id") or ("c2plan9" if t.get("c2plan9_generated") else ("asm2arm" if t.get("asm2arm_generated") else "-"))
            lines.append(
                f"| `{t['id']}` | {t.get('lines', 0)} | {t.get('cpu_pct', 0.0):.1f}% | "
                f"{t.get('route') or '-'} | {t.get('selected_isa') or '-'} | "
                f"{gen_cell} | "
                f"{'Y' if t.get('abi0_verified') else '-'} | "
                f"{'Y' if t.get('dual_tags_ok') else '-'} | "
                f"{t.get('status')} | {_abba_cell(t)} | {t.get('exempt_reason') or t.get('note') or ''} |"
            )
        disposition_rows = []
        for t in targets:
            for symbol, rec in sorted((t.get("source_dispositions") or {}).items()):
                item = ((rec.get("evidence") or {}).get("symbols") or {}).get(symbol) or {}
                query = (item.get("asm") or {}).get("query") or {}
                callers = item.get("callers") or []
                disposition_rows.append((
                    t["id"], symbol, str(query.get("op") or "-"), str(rec.get("status")),
                    ", ".join(sorted({str(c.get("function")) for c in callers})) or "-",
                    ", ".join(item.get("compute_sources") or []) or "-",
                ))
        if disposition_rows:
            lines += [
                "",
                "### 源端处置（无 ARM64 交付）",
                "",
                "| 目标 ID | 源符号 | 查询指令 | 状态 | 调用方 | 分派计算源 |",
                "| --- | --- | --- | --- | --- | --- |",
            ]
            for row in disposition_rows:
                lines.append("| " + " | ".join(f"`{cell}`" if idx < 2 else str(cell)
                                               for idx, cell in enumerate(row)) + " |")

    lines += [
        "",
        "## 六、Plan 9 入口迁移与优化选型明细",
        "",
        "| 包 | 入口 | 迁移路线 | 选定 ISA | 状态 | 说明 |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for e in doc["entries"]:
        lines.append(
            f"| `{e['package']}` | `{e['symbol']}` | {e['route']} | {e['selected_isa']} | {e['status']} | {e['note']} |"
        )
    if not doc["entries"]:
        lines.append("| - | - | - | - | 无 Plan 9 汇编改造 | - |")
    return lines


def _render_changed_and_fixes(doc: Dict[str, Any], facts: Dict[str, Any]) -> List[str]:
    """渲染「七、修改文件清单」「八、修复记录」与「九、依赖切换（阶段 3）」章节。"""
    lines: List[str] = [
        "",
        "## 七、修改文件清单（相对原始基线）",
        "",
        "| 文件路径 | 改动 | 修改点描述 | 修改原因 | 来源 |",
        "| --- | --- | --- | --- | --- |",
    ]
    rows = _changed_file_rows(doc, facts["changed"])
    if rows:
        for row in rows:
            lines.append("| " + " | ".join(f"`{row[0]}`" if idx == 0 else row[idx] for idx in range(len(row))) + " |")
    else:
        lines.append("| - | - | 无源码改动 | - | - |")

    counts: Dict[str, int] = {}
    for row in rows:
        counts[_classify_changed(row[0])] = counts.get(_classify_changed(row[0]), 0) + 1
    lines += [
        "",
        "### 修改统计",
        "",
        f"- 修改文件总数：{len(rows)}",
        f"- 源码文件（.go）：{counts.get('源码文件', 0)}",
        f"- Go 汇编文件（.s）：{counts.get('Go 汇编文件', 0)}",
        f"- 构建配置文件：{counts.get('构建配置文件', 0)}",
        f"- 其他：{counts.get('其他', 0)}",
        "",
        "### 未纳入 patch 的二进制改动",
        "",
    ]
    if facts["inputs"]["binary_files"]:
        lines += ["| 文件路径 | 处理建议 |", "| --- | --- |"]
        for path in facts["inputs"]["binary_files"]:
            lines.append(f"| `{path}` | 重新编译 / 从 Kunpeng 环境获取 / 随依赖包分发 |")
    else:
        lines.append("- 无二进制改动，或 `reports/binary_files.txt` 未生成")

    lines += ["", "## 八、修复记录", ""]
    if doc["fixes"]:
        for idx, fx in enumerate(doc["fixes"], 1):
            lines.append(f"{idx}. [{fx['time']}] **{fx['summary']}**：根因：{fx['root_cause']}；处理：{fx['action']}")
    else:
        lines.append("- 无修复记录")

    lines += [
        "",
        "## 九、依赖切换（阶段 3）",
        "",
        "| 依赖 | 切换方式 | 目标 | 状态 | 备注 |",
        "| --- | --- | --- | --- | --- |",
    ]
    switch_items = facts["switch_items"]
    if switch_items:
        for item in switch_items:
            lines.append(
                f"| `{item.get('dep', '')}` | {item.get('kind', '-')} | {item.get('target') or '-'} | "
                f"{item.get('status', '-')} | {item.get('note', '')} |"
            )
    else:
        lines.append("| - | - | - | - | 本轮无依赖切换 |")
    return lines


def _render_process_and_commands(
    doc: Dict[str, Any], facts: Dict[str, Any], reports: Path
) -> List[str]:
    """渲染「十、迁移过程摘要」与「十一、编译与验证命令、编译产物」章节。"""
    project = facts["project"]
    plan9 = project.get("plan9_asm") or {}
    cgo = project.get("cgo") or {}
    routing = project.get("routing") or {}
    targets = facts["targets"]
    inputs = facts["inputs"]
    repo_receipt = facts["repo_receipt"]
    repo_steps = facts["repo_steps"]
    build_sys = facts["build_sys"]
    go_mod = facts["go_mod"]
    accel_done = sum(1 for a in doc.get("accel_tag_targets") or [] if a.get("status") == "done")
    migrated_cnt = sum(1 for t in targets if t.get("status") == "migrated")
    justified_cnt = sum(1 for t in targets if t.get("status") == PERF_JUSTIFIED_PURE_GO)
    if routing.get("ai_migration_required") is False:
        scan = "未触发"
    elif (_collect_combined_decisions(doc, {}).get("env_ai_migration")
          in SKIP_CHOICES["missing_ai_migration"]):
        scan = "按确认决定跳过"
    elif routing.get("ai_migration_required") is True:
        scan = "预检要求扫描，执行结果须核对扫描报告"
    else:
        scan = "未记录扫描要求"
    phase4_row = (
        f"| 4 源码适配与按包优化 | AI Migration Tool {scan}，加速标签修复 {accel_done} 个，"
        f"目标共 {len(targets)} 个，已迁移 {migrated_cnt} 个"
        + (f"，按性能理由交付纯 Go {justified_cnt} 个" if justified_cnt else "")
        + f"，ABBA 结果文件 {len(inputs['abba_results'])} 份 | "
        "`preflight.json`、`user_decisions.md`、`required_targets`、`build/verify/abba/*/results.json` |"
    )
    lines: List[str] = [
        "",
        "## 十、迁移过程摘要",
        "",
        "| 阶段 | 关键结果 | 数据来源 |",
        "| --- | --- | --- |",
        f"| 1 环境检测与准备 | 主机 {facts['host_arch'] or '未记录'}；构建系统 {build_sys.get('primary') or '未记录'}；"
        f"Go 要求 {go_mod.get('toolchain') or go_mod.get('go_version') or '未声明'} | `preflight.json`、`environment_check_report.md` |",
        f"| 2 依赖分析与静态兼容性评估 | 外部模块 {go_mod.get('require_count', 0)} 个；CGO 文件 {len(cgo.get('files') or [])} 个；"
        f"amd64 `.s` {plan9.get('amd64_files', 0)} 个（缺 arm64 {plan9.get('missing_arm64_count', 0)} 个） | "
        "`dependency_analysis_<项目名>.md`、`stage_2_pending_items.md`、`stage_2_switch_list.md` |",
        f"| 3 汇总待确认项与条件确认 | 决策 {len(doc.get('decisions') or {})} 条；切换依赖 {len(facts['switch_items'])} 个 | `user_decisions.md`、`switch_items` |",
        phase4_row,
        f"| 5 全仓回归与验收 | 回执 {'通过' if repo_receipt.get('passed') else '缺失或未通过'}；"
        f"步骤 {len(repo_steps)} 个；OOM 恢复 {repo_receipt.get('oom_recovered', '未记录')} | "
        "`repo_gate_receipt.json`、`migration_state.json` 的 `gate` |",
        f"| 6 报告、补丁与交付 | 报告与补丁{'已生成' if (reports / 'migration.patch').is_file() else '待生成'} | 本报告、`migration.patch` |",
        "",
        "## 十一、编译与验证命令、编译产物",
        "",
    ]
    if repo_steps:
        lines += ["| 步骤 | 命令 | 结果 |", "| --- | --- | --- |"]
        for step in repo_steps:
            cmd = str(step.get("cmd", "")).replace("|", "\\|")
            lines.append(f"| {step.get('name', '-')} | `{cmd}` | {'通过' if step.get('passed') else '未通过'} |")
    else:
        lines.append("- 编译命令：未记录（`repo_gate_receipt.json` 缺失或无 steps）")
    if inputs["pkg_receipts"]:
        lines.append(f"- 单包门禁回执 {len(inputs['pkg_receipts'])} 份，命令明细见各 `build/verify/pkg_*_gate.json`")
    lines += [
        "- 编译产物路径以各步实际命令和工作目录为准。构建缓存不作为交付物",
        f"- 交付产物：`reports/migration.patch`{'' if (reports / 'migration.patch').is_file() else '（未生成）'}、"
        f"`reports/binary_files.txt`{'' if (reports / 'binary_files.txt').is_file() else '（未生成）'}",
    ]
    arm_files = [t.get("arm64_file") for t in targets if t.get("arm64_file")]
    if arm_files:
        lines.append(f"- 新增 arm64 汇编：{', '.join(f'`{p}`' for p in arm_files[:12])}")
    return lines


def _render_paths_and_eval(work_dir: Path, reports: Path, proj: Optional[Path]) -> List[str]:
    """渲染「十二、相关文件路径」与「附、与官方 arm64 实测对比」章节。"""
    lines: List[str] = ["", "## 十二、相关文件路径", "", "| 文件 | 路径 |", "| --- | --- |"]
    for label, rel in (
        ("环境检测报告", "reports/environment_check_report.md"),
        ("阶段 1 待确认项", "reports/stage_1_pending_items.md"),
        ("依赖分析报告", f"reports/dependency_analysis_{(proj.name if proj else '')}.md"),
        ("阶段 2 待确认项", "reports/stage_2_pending_items.md"),
        ("待切换清单", "reports/stage_2_switch_list.md"),
        ("用户决策记录", "reports/user_decisions.md"),
        ("全仓回归回执", "reports/repo_gate_receipt.json"),
        ("算子优化报告", "reports/plan9_operator_optimization_report.md"),
        ("迁移 patch", "reports/migration.patch"),
        ("二进制改动清单", "reports/binary_files.txt"),
        ("依赖 ARM 适配免检清单", "kunpeng_confirmed.md"),
    ):
        exists = (work_dir / rel).is_file()
        lines.append(f"| {label} | `{rel}`{'' if exists else '（未生成）'} |")

    eval_doc = load_json_dict(reports / "eval_report.json")
    lines += ["", "## 附、与官方 arm64 实测对比", ""]
    if eval_doc:
        method = eval_doc.get("method") or {}
        lines.append(f"- 官方实现：`{method.get('official_tree') or '未记录'}`")
        lines.append(f"- 协议：{method.get('protocol') or '未记录'}")
        lines.append("- 指标：`geomean_mine_over_official`，小于 1 表示迁移版更快；主值含对照行，fastgo 专属行单列。")
        lines += ["", "| 基准 | 主值（含对照行） | fastgo 专属行 | 负载数 |", "| --- | ---: | ---: | ---: |"]
        for bench, row in ((eval_doc.get("performance") or {}).get("vs_official") or {}).items():
            if not isinstance(row, dict):
                continue
            main = row.get("geomean_mine_over_official")
            only = row.get("geomean_mine_over_official_fastgo_rows_only")
            lines.append(
                f"| `{bench}` | {main if main is not None else '未记录'} | "
                f"{only if only is not None else '-'} | {row.get('workloads', '-')} |"
            )
    else:
        lines.append("- 未提供 `reports/eval_report.json`；未与官方 arm64 实测对比时须在交付说明写明，不得编造数字。")
    return lines


def _render_delegations_and_sonic(doc: Dict[str, Any]) -> List[str]:
    """delegations 或 sonic_native_targets 非空时各输出一张精简汇总表；两者都为空时不产生小节。"""
    lines: List[str] = []
    delegations = doc.get("delegations") or []
    if delegations:
        lines += ["", "## 十三、C++ 委托台账", "",
                  "| 用途 | 任务目录 | 状态 | 落盘文件 | patch 摘要 |", "| --- | --- | --- | --- | --- |"]
        for item in delegations:
            files = ", ".join(f"`{rel}`" for rel in (item.get("applied_files") or [])) or "-"
            digest = str(item.get("patch_sha256") or "")
            lines.append(
                f"| {item.get('purpose', '')} | `{item.get('task_dir', '')}` | {item.get('status', '')} | "
                f"{files} | {('`' + digest[:12] + '`') if digest else '-'} |"
            )
    sonic_targets = doc.get("sonic_native_targets") or []
    if sonic_targets:
        lines += ["", "## 十四、Sonic Native 目标台账", "",
                  "| 目标 | 模式 | 状态 | 档位 | VL | 产物 |", "| --- | --- | --- | --- | --- | --- |"]
        for item in sonic_targets:
            outputs = ", ".join(f"`{rel}`" for rel in (item.get("output_files") or [])) or "-"
            vl = item.get("vl_bytes")
            lines.append(
                f"| `{item.get('id', '')}` | {item.get('mode', '')} | {item.get('status', '')} | "
                f"{item.get('tier') or '-'} | {vl if vl is not None else '-'} | {outputs} |"
            )
    return lines


def _write_summary_markdown(doc: Dict[str, Any], work_dir: Path, proj: Optional[Path]) -> Path:
    """汇总运行证据并渲染阶段 6 迁移总结报告 `reports/migration_summary_report.md`。"""
    reports = work_dir / "reports"
    reports.mkdir(parents=True, exist_ok=True)
    facts = _collect_summary_facts(doc, work_dir, proj)
    lines: List[str] = []
    lines.extend(_render_summary_advisory(doc, facts))
    lines.extend(_render_phase_durations(facts["phases"]))
    lines.extend(_render_pending_and_decisions(doc, facts))
    lines.extend(_render_targets_and_entries(doc, facts["targets"]))
    lines.extend(_render_changed_and_fixes(doc, facts))
    lines.extend(_render_process_and_commands(doc, facts, reports))
    lines.extend(_render_paths_and_eval(work_dir, reports, proj))
    lines.extend(_render_delegations_and_sonic(doc))
    summary_path = reports / "migration_summary_report.md"
    summary_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return summary_path


def _write_user_decisions_markdown(doc: Dict[str, Any], work_dir: Path) -> Optional[Path]:
    """将阶段 3 用户决策表渲染到 `reports/user_decisions.md`；无决策时返回 None。"""
    decisions = doc.get("decisions") or {}
    if not decisions:
        return None
    reports = work_dir / "reports"
    reports.mkdir(parents=True, exist_ok=True)
    lines = [
        "# 用户决策记录（阶段 3）",
        "",
        "| 决策 ID | 选择 | 问题 | 备注 | 记录时间 |",
        "| --- | --- | --- | --- | --- |",
    ]
    for key, val in decisions.items():
        lines.append(
            f"| `{key}` | **{val.get('choice', '')}** | {val.get('question', '')} | "
            f"{val.get('note', '')} | {val.get('recorded_at', '')} |"
        )
    out = reports / "user_decisions.md"
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return out


def _resolve_repo_receipt_start(work_dir: Optional[Path]) -> Optional[str]:
    """从全仓回归回执中推断阶段 5 开始时间：首次运行的开始时间、本次运行的开始时间，都没有时按耗时反推。"""
    if not work_dir:
        return None
    for candidate in (
        work_dir / "reports" / "repo_gate_receipt.json",
        work_dir / "build" / "verify" / "repo_gate_receipt.json",
    ):
        rdoc = load_json_dict(candidate)
        if not rdoc:
            continue
        started_at = str(rdoc.get("first_started_at") or rdoc.get("started_at") or "").strip()
        if started_at:
            try:
                datetime.strptime(started_at, "%Y-%m-%d %H:%M:%S")
                return started_at
            except ValueError:
                pass
        elapsed = rdoc.get("total_elapsed_s")
        if isinstance(elapsed, (int, float)) and elapsed > 0:
            try:
                ts = max(0.0, candidate.stat().st_mtime - float(elapsed))
                return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")
            except (OSError, ValueError, OverflowError):
                pass
    return None


def _clamp_phase_ts(candidate_s: Optional[str], low_s: Optional[str], high_s: str) -> Optional[str]:
    """将候选阶段时间戳裁剪到 [low_s, high_s] 区间内，保证各阶段时间单调不倒流。"""
    if not candidate_s:
        return None
    try:
        cand_dt = datetime.strptime(candidate_s, "%Y-%m-%d %H:%M:%S")
        high_dt = datetime.strptime(high_s, "%Y-%m-%d %H:%M:%S")
        if cand_dt > high_dt:
            cand_dt = high_dt
        if low_s:
            low_dt = datetime.strptime(low_s, "%Y-%m-%d %H:%M:%S")
            if cand_dt < low_dt:
                cand_dt = low_dt
        return cand_dt.strftime("%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None


def _close_open_phases(doc: Dict[str, Any], work_dir: Optional[Path] = None) -> None:
    """按单调顺序补齐缺失的阶段起止时间。

    阶段 5 的结束与阶段 6 的开始只在 gate 通过后写入；已存在的起止时间不覆盖。
    """
    now = now_iso()
    phases = doc["phases"]
    gate_passed = bool((doc.get("gate") or {}).get("passed"))
    repo_start = _clamp_phase_ts(_resolve_repo_receipt_start(work_dir), None, now)

    ordered = PHASE_IDS[:-1]
    ph5 = phases.setdefault(REGRESSION_PHASE, {})
    if not ph5.get("start"):
        ph4 = phases.get("4") or {}
        ph5["start"] = _clamp_phase_ts(repo_start, ph4.get("end") or ph4.get("start"), now) or now
    if gate_passed:
        ph6 = phases.setdefault(DELIVERY_PHASE, {})
        if not ph6.get("start"):
            ph6["start"] = ph5.get("end") or now

    def next_start(idx: int) -> Optional[str]:
        """查找 idx 之后首个未跳过且已记录开始时间的阶段起点。"""
        for later in ordered[idx + 1:] + (DELIVERY_PHASE,):
            lp = phases.get(later) or {}
            if lp.get("skipped"):
                continue
            if lp.get("start"):
                return str(lp["start"])
        return None

    prev = doc.get("created_at") or now
    for ph_id in ordered:
        ph = phases.setdefault(ph_id, {})
        if ph.get("skipped"):
            continue
        if not ph.get("start"):
            ph["start"] = prev
        prev = ph.get("end") or ph.get("start") or now

    for idx, ph_id in enumerate(ordered):
        ph = phases[ph_id]
        if ph.get("skipped") or ph.get("end"):
            continue
        if ph_id == REGRESSION_PHASE and not gate_passed:
            continue
        boundary = next_start(idx) or now
        ph["end"] = _clamp_phase_ts(boundary, ph.get("start"), now) or now


def _auto_render_operator_report(work_dir: Path, doc: Optional[Dict[str, Any]] = None) -> Optional[Path]:
    """当 build/verify 目录存在时调用 plan9_verify_entries 自动渲染算子优化报告。"""
    verify_dir = work_dir / "build" / "verify"
    if not verify_dir.is_dir():
        return None
    try:
        import plan9_verify_entries
        out_path = work_dir / "reports" / "plan9_operator_optimization_report.md"
        return plan9_verify_entries.render_operator_report_from_dir(verify_dir, out_path, state_doc=doc)
    except (ImportError, OSError, ValueError):
        return None


def cmd_gate(args: argparse.Namespace) -> int:
    """阶段 5 验收：只判定放行并推进阶段，不生成交付报告。"""
    doc = load_state(args.work_dir)
    prev = doc.get("gate") or {}
    if prev.get("passed") and not getattr(args, "rerun", False):
        raise ValueError(
            f"gate 已于 {prev.get('checked_at')} 放行；复评必须显式传 --rerun（会记入 gate.reruns）"
        )
    res = evaluate_gate(doc, args.work_dir, args.project_root, args.source_root)
    reruns = list(prev.get("reruns") or [])
    if prev.get("passed"):
        reruns.append({"at": now_iso(), "passed": res["passed"]})
    doc["gate"] = {
        "passed": res["passed"],
        "failures": res["failures"],
        "warnings": res["warnings"],
        "counts": res["counts"],
        "disclosures": res.get("disclosures") or [],
        "checked_at": now_iso(),
        "reruns": reruns,
    }
    if res["passed"]:
        _close_open_phases(doc, args.work_dir)
    save_state(args.work_dir, doc)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res["passed"] else 1


def cmd_render(args: argparse.Namespace) -> int:
    """阶段 6：生成交付报告（可重复执行，幂等）。"""
    doc = load_state(args.work_dir)
    proj = args.project_root or default_project_root(args.work_dir)
    if (doc.get("phases", {}).get(DELIVERY_PHASE) or {}).get("end") and not getattr(args, "allow_late_render", False):
        raise ValueError(
            f"阶段 {DELIVERY_PHASE} 已闭合；报告必须在闭合前生成。确需补渲染时传 --allow-late-render（会记入 delivery.late_render）"
        )
    if args.allow_partial:
        require_partial_bypass_opt_in("render")
        set_partial_bypass(doc, "render", True)
    else:
        if doc.get("required_targets"):
            gate = evaluate_gate(doc, args.work_dir, proj if proj.is_dir() else None)
            if not gate["passed"]:
                sys.stderr.write("ERROR: Release gate failed; complete all required_targets and pass `state_manager.py gate` before rendering final summary:\n")
                for f in gate["failures"]:
                    sys.stderr.write(f"  - {f}\n")
                return 1
            doc["gate"] = {
                "passed": gate["passed"],
                "failures": gate["failures"],
                "warnings": gate["warnings"],
                "counts": gate["counts"],
                "disclosures": gate.get("disclosures") or [],
                "checked_at": now_iso(),
                "reruns": list((doc.get("gate") or {}).get("reruns") or []),
            }
        set_partial_bypass(doc, "render", False)

    delivery = doc.setdefault("delivery", {})
    if getattr(args, "allow_late_render", False):
        delivery["late_render"] = now_iso()
    for kind, values in (("followups", args.followup), ("attention", args.attention)):
        if not values:
            continue
        bucket = delivery.setdefault(kind, [])
        for item in values:
            if item not in bucket:
                bucket.append(item)
        delivery["updated_at"] = now_iso()

    _close_open_phases(doc, args.work_dir)
    save_state(args.work_dir, doc)
    _auto_render_operator_report(args.work_dir, doc)

    summary_path = _write_summary_markdown(doc, args.work_dir, proj)
    _write_user_decisions_markdown(doc, args.work_dir)
    print(str(summary_path))
    return 0


DELEGATION_PURPOSES = ("sonic_native_c_adapt", "standalone_cpp")
DELEGATION_STATUSES = ("applied", "verified", "skipped")
SONIC_MODES = ("SL", "JIT")
SONIC_ENTRY_STATUSES = ("pending", "in_progress", "done", "skipped")
SONIC_TIERS = ("scalar", "neon", "sve")


def _delegation_record(doc: Dict[str, Any], purpose: str) -> Optional[Dict[str, Any]]:
    """取某用途已落盘的 C++ 委托记录（applied 或 verified），没有则返回 None。"""
    for item in doc.get("delegations") or []:
        if item.get("purpose") == purpose and item.get("status") in ("applied", "verified"):
            return item
    return None


def _delegation_applied_files(proj: Path, rels: Sequence[str], require_existing: bool) -> List[str]:
    """校验委托落盘文件：必须是项目内相对路径且不含软链接；applied/verified 还须已落盘为常规文件。"""
    base = proj.resolve()
    out: List[str] = []
    for raw in rels or []:
        rel = str(raw).strip()
        cand = Path(rel)
        if not rel or cand.is_absolute() or ".." in cand.parts:
            raise ValueError(f"--applied-file must stay inside the project root: {raw}")
        probe = proj
        for part in cand.parts:
            probe = probe / part
            if probe.is_symlink():
                raise ValueError(f"--applied-file must not be a symlink: {rel}")
        if not (proj / cand).resolve().is_relative_to(base):
            raise ValueError(f"--applied-file escapes the project root: {rel}")
        if require_existing and not (proj / cand).is_file():
            raise ValueError(f"--applied-file is not an existing regular file under the project root: {rel}")
        out.append(cand.as_posix())
    return out


def cmd_delegation(args: argparse.Namespace) -> int:
    """登记 C++ 委托交接记录：按 (purpose, task_dir) 幂等更新 delegations 台账。"""
    doc = load_state(args.work_dir)
    proj = args.project_root or default_project_root(args.work_dir)
    require_files = args.status in ("applied", "verified")
    if require_files and not args.applied_file:
        raise ValueError(f"delegation --status {args.status} requires at least one --applied-file")
    record: Dict[str, Any] = {
        "purpose": args.purpose,
        "task_dir": str(args.task_dir),
        "status": args.status,
        "applied_files": _delegation_applied_files(proj, args.applied_file or [], require_files),
        "note": args.note or "",
        "updated_at": now_iso(),
    }
    if args.patch:
        patch = Path(args.patch)
        if not patch.is_file():
            raise ValueError(f"--patch is not a file: {patch}")
        record["patch"] = str(patch)
        record["patch_sha256"] = _file_sha256(patch)
    items: List[Dict[str, Any]] = doc.setdefault("delegations", [])
    idx = next((i for i, item in enumerate(items)
                if item.get("purpose") == args.purpose and str(item.get("task_dir")) == record["task_dir"]), None)
    if idx is None:
        record["registered_at"] = now_iso()
        items.append(record)
    else:
        record["registered_at"] = items[idx].get("registered_at") or now_iso()
        items[idx] = {**items[idx], **record}
    save_state(args.work_dir, doc)
    print(json.dumps(items[idx if idx is not None else -1], ensure_ascii=False, indent=2))
    return 0


def _sonic_generated_marker(path: Path) -> bool:
    """JIT 产物形态：.go 头部须带 asm2arm_tool 或 Code generated 生成标记。"""
    try:
        head = "\n".join(path.read_text(encoding="utf-8", errors="ignore").splitlines()[:64])
    except OSError:
        return False
    return "asm2arm_tool" in head or "Code generated" in head


def _sonic_output_problems(proj: Path, mode: str, output_files: Sequence[str]) -> List[str]:
    """Sonic Native 产物形态：全部产物须在项目内存在；SL 需带生成头与双标签的 .s，JIT 需带生成标记的 .go。

    登记与门禁共用这一份判定：门禁重新读盘，不沿用登记时的结论。
    """
    problems: List[str] = []
    paths: List[Path] = []
    for rel in output_files or []:
        path = proj / str(rel)
        if not path.is_file():
            problems.append(f"output file missing under project root: {rel}")
            continue
        paths.append(path)
    if mode == "SL":
        asm_files = [path for path in paths if path.suffix == ".s"]
        if not asm_files:
            problems.append("SL mode requires at least one .s output file")
        for path in asm_files:
            info = _inspect_asm_artifact(path)
            if not info["asm2arm_generated"]:
                problems.append(f"{path.name} has no asm2arm_tool generated header")
            if not info["dual_tags_ok"]:
                problems.append(f"{path.name} is missing the dual //go:build and // +build tags")
    elif mode == "JIT":
        go_files = [path for path in paths if path.suffix == ".go"]
        if not go_files:
            problems.append("JIT mode requires at least one .go output file")
        for path in go_files:
            if not _sonic_generated_marker(path):
                problems.append(f"{path.name} has no asm2arm_tool / Code generated header")
    return problems


def _sve_vl_problem(tier: str, vl_bytes: Any) -> Optional[str]:
    """SVE 档位必须给出 16 至 256 之间、16 的倍数的向量长度。"""
    if tier != "sve":
        return None
    if not isinstance(vl_bytes, int) or isinstance(vl_bytes, bool):
        return "tier=sve requires --vl-bytes"
    if not (16 <= vl_bytes <= 256) or vl_bytes % 16:
        return f"tier=sve requires --vl-bytes between 16 and 256 in multiples of 16 (got {vl_bytes})"
    return None


def cmd_sonic_entry(args: argparse.Namespace) -> int:
    """登记 Sonic Native 目标：按 包:符号 幂等更新 sonic_native_targets 台账。"""
    doc = load_state(args.work_dir)
    proj = args.project_root or default_project_root(args.work_dir)
    outputs = [str(x) for x in (args.output_file or [])]
    if args.status != "skipped":
        mode_problem = _sonic_entry_mode_problem(doc, args.mode, args.work_dir)
        if mode_problem:
            raise ValueError(f"sonic-entry refused for {_norm_pkg(args.pkg)}:{args.symbol}: {mode_problem}")
    if args.status == "done":
        scope = doc.get("sonic_native_scope") or {}
        adapt_files = [str(x) for x in (scope.get("c_adapt_files") or [])]
        choice = str(((doc.get("decisions") or {}).get("dep_native_c_delegation") or {}).get("choice") or "").strip()
        if adapt_files and choice == "delegate" and _delegation_record(doc, "sonic_native_c_adapt") is None:
            raise ValueError(
                "sonic-entry refused: 阶段 3 选择 dep_native_c_delegation=delegate 且存在需源码级适配的 native C"
                f"（{', '.join(adapt_files[:5])}），先运行 state_manager.py delegation --purpose sonic_native_c_adapt"
            )
        problems = _sonic_output_problems(proj, args.mode, outputs)
        vl_problem = _sve_vl_problem(args.tier or "", args.vl_bytes)
        if vl_problem:
            problems.append(vl_problem)
        if problems:
            raise ValueError(f"sonic-entry refused for {_norm_pkg(args.pkg)}:{args.symbol}: " + "; ".join(problems))
    entry: Dict[str, Any] = {
        "id": f"{_norm_pkg(args.pkg)}:{args.symbol}",
        "package": _norm_pkg(args.pkg),
        "symbol": args.symbol,
        "mode": args.mode,
        "status": args.status,
        "output_files": outputs,
        "c_sources": [str(x) for x in (args.c_source or [])],
        "tier": args.tier or "",
        "vl_bytes": args.vl_bytes,
        "dual_tags_ok": bool(args.dual_tags_ok),
        "zero_branch_checked": bool(args.zero_branch_checked),
        "loader_switched": bool(args.loader_switched),
        "note": args.note or "",
        "updated_at": now_iso(),
    }
    items: List[Dict[str, Any]] = doc.setdefault("sonic_native_targets", [])
    idx = next((i for i, item in enumerate(items) if item.get("id") == entry["id"]), None)
    if idx is None:
        entry["registered_at"] = now_iso()
        items.append(entry)
    else:
        entry["registered_at"] = items[idx].get("registered_at") or now_iso()
        items[idx] = {**items[idx], **entry}
    save_state(args.work_dir, doc)
    print(json.dumps(items[idx if idx is not None else -1], ensure_ascii=False, indent=2))
    return 0


def _add_stage_subparsers(sub: Any) -> None:
    """注册阶段 1 至阶段 3 相关的初始化、阶段打点、路线、决策、切换与确认子命令。"""
    p_init = sub.add_parser("init")
    p_init.add_argument("--work-dir", required=True, type=Path)
    p_init.add_argument("--source-root", required=True, type=Path)
    p_init.add_argument("--task-id", default=None, help="Task directory name under $TASKS_ROOT (defaults to basename of work dir)")

    p_ph = sub.add_parser("phase")
    p_ph.add_argument("--work-dir", required=True, type=Path)
    p_ph.add_argument("--phase", required=True, choices=list(PHASE_IDS), help="Stage id 1-6 (1 环境检测与准备, 2 依赖分析与静态兼容性评估, 3 汇总待确认项与条件确认, 4 源码适配与按包优化, 5 全仓回归与验收, 6 报告、补丁与交付)")
    p_ph.add_argument("--event", required=True, choices=["start", "end", "abort"])

    p_tr = sub.add_parser("set-track")
    p_tr.add_argument("--work-dir", required=True, type=Path)
    p_tr.add_argument("--track", required=True, choices=["lightweight", "generator", "perf-kernel"])
    p_tr.add_argument("--reason")

    p_dec = sub.add_parser("decision")
    p_dec.add_argument("--work-dir", required=True, type=Path)
    p_dec.add_argument("--id", required=True, help="Pending item id (env_* from 阶段 1, dep_* from 阶段 2) or decision key")
    p_dec.add_argument("--choice", required=True)
    p_dec.add_argument("--question", help="Original question text, rendered into reports/user_decisions.md")
    p_dec.add_argument("--note")

    p_sw = sub.add_parser("switch")
    p_sw.add_argument("--work-dir", required=True, type=Path)
    p_sw.add_argument("--action", required=True, choices=["plan", "record", "verify", "rollback"])
    p_sw.add_argument("--dep", help="Dependency name as recorded in stage_2_switch_list.md")
    p_sw.add_argument("--project-root", type=Path)
    p_sw.add_argument("--kind", choices=["replace", "branch", "url", "path", "version", "remove", "skip"], help="Switch kind for --action plan")
    p_sw.add_argument("--target", help="ARM branch/commit, URL, path or version (with --kind version) the dependency is switched to")
    p_sw.add_argument("--files", nargs="*", help="Project-relative files the switch touches (backed up before editing)")
    p_sw.add_argument("--result", choices=["applied", "failed"], help="Outcome for --action record")
    p_sw.add_argument("--note")
    p_sw.add_argument("--rollback", action="store_true", help="Restore backups when --result failed")

    p_conf = sub.add_parser("confirm")
    p_conf.add_argument("--work-dir", required=True, type=Path)
    p_conf.add_argument("--preflight", required=True, type=Path)
    p_conf.add_argument("--track", default="auto", choices=["auto", "lightweight", "generator", "perf-kernel"])
    p_conf.add_argument("--reason")
    p_conf.add_argument("--decision", action="append", default=[], help="KEY=VALUE user decision (repeatable)")
    p_conf.add_argument("--na", action="append", default=[], help="PATH_OR_SUBSTR=REASON (hw-probe only; repeatable)")


def _add_execution_subparsers(sub: Any) -> None:
    """注册阶段 4 至阶段 6 的排序、派发、加速标签、入口、修复、门禁与渲染子命令。"""
    p_prio = sub.add_parser("prioritize")
    p_prio.add_argument("--work-dir", required=True, type=Path)
    p_prio.add_argument("--target", action="append", default=[], help="TARGET_OR_PKG=CPU_PCT (repeatable)")
    p_prio.add_argument("--profile-report", type=Path, help="Coverage-guarded JSON from go_verify_gate.py profile (sorting only)")

    p_batch = sub.add_parser("next-batch")
    p_batch.add_argument("--work-dir", required=True, type=Path)
    p_batch.add_argument("--max-parallel", type=int, default=1, help="Max Go packages to claim per batch (default: 1, serial single-agent)")

    p_acc = sub.add_parser("accel-tag")
    p_acc.add_argument("--work-dir", required=True, type=Path)
    p_acc.add_argument("--path", required=True)
    p_acc.add_argument("--status", required=True, choices=["done", "skipped"])
    p_acc.add_argument("--note")

    p_ent = sub.add_parser("entry")
    p_ent.add_argument("--work-dir", required=True, type=Path)
    p_ent.add_argument("--pkg", required=True)
    p_ent.add_argument("--symbol", required=True)
    p_ent.add_argument("--route", required=True)
    p_ent.add_argument("--selected-isa")
    p_ent.add_argument("--status", required=True)
    p_ent.add_argument("--note")
    p_ent.add_argument("--metrics-json")
    p_ent.add_argument(
        "--abba-receipt",
        action="append",
        default=[],
        metavar="MODE=RESULTS_JSON",
        help="plan9_verify_entries results.json per ABBA mode (e.g. final=<path>); "
        "records rounds and elapsed seconds into the entry metrics",
    )
    p_ent.add_argument("--target-id", help="Matching entry ID in required_targets")
    p_ent.add_argument("--target-status", choices=["pending", "migrated", "na", PERF_JUSTIFIED_PURE_GO])
    p_ent.add_argument("--asm-file", help="Generated *_arm64.s path to inspect c2plan9/build-tag headers")
    p_ent.add_argument("--project-root", type=Path)
    p_ent.add_argument("--abi0-verified", action="store_true")
    p_ent.add_argument("--cutoff-applied", action="store_true")
    p_ent.add_argument("--c2plan9-generated", action="store_true")
    p_ent.add_argument("--asm2arm-generated", action="store_true")
    p_ent.add_argument("--operator-id", help="Matched 3-library operator ID (e.g. crc32c, simd-mask-scan-loop)")
    p_ent.add_argument("--dual-tags-ok", action="store_true")
    p_ent.add_argument("--fix-note", help="Why no fix record was needed for this entry (required when fixes is empty)")
    p_ent.add_argument("--gate-receipt", type=Path, help="Receipt JSON from go_verify_gate.py pkg")
    p_ent.add_argument(
        "--source-symbol", action="append", default=[], metavar="SYMBOL",
        help="Source assembly symbol implemented by this entry (repeatable); must be among the sources recorded for the "
             "entry, and every symbol of the target file needs a valid mapping before the file counts as migrated",
    )
    p_ent.add_argument(
        "--build-record", type=Path,
        help="Generation record written by c2plan9.py --batch ... --build-record; required for c2plan9 entries and "
             "checked against the materialize record, batch manifest and current files",
    )
    p_ent.add_argument("--replaces", metavar="OLD_SYMBOL",
                       help="Old name of a renamed entry: retire its registration once this entry covers all of its source "
                            "symbols and the old TEXT is gone from the assembly")
    p_ent.add_argument("--replace-note", action="store_true", help="Overwrite existing note instead of merging")
    p_ent.add_argument("--exempt-reason")
    p_ent.add_argument("--oracle-mode", choices=list(ORACLE_MODES),
                       help="channel C entry: oracle used to verify the restored scalar.c (given together with --verification-status)")
    p_ent.add_argument("--verification-status", choices=list(VERIFICATION_STATUSES),
                       help="channel C entry: scalar.c verification state; needs-human-signoff blocks the gate until a human signs off")
    p_ent.add_argument("--scalar-oracle-src", help="channel C entry: work-dir relative path of the restored scalar.c")
    p_ent.add_argument("--oracle-receipt", help="channel C entry: differential receipt that proves scalar.c against the runtime oracle")
    p_ent.add_argument("--build-go", help="route=na only: Go >= 1.23 launcher for source disposition verification")
    p_ent.add_argument("--go-version", help="route=na only: effective project Go version for verification")
    p_ent.add_argument("--tags", help="route=na only: effective project build tags for verification")
    p_ent.add_argument("--amd64-level", type=int, choices=range(1, 5),
                       help="route=na only: GOAMD64 level for verification (default: preflight context)")
    p_ent.add_argument("--cgo", action="store_true", help="route=na only: enable the cgo build tag in verification")
    p_ent.add_argument("--no-cgo", action="store_true", help="route=na only: disable the cgo build tag in verification")
    p_ent.add_argument("--baseline-tag", help="route=na only: check the first negative tag detected by preflight "
                                              "(fallback: noasmtest); verification flags must match the confirmed context")

    p_del = sub.add_parser("delegation")
    p_del.add_argument("--work-dir", required=True, type=Path)
    p_del.add_argument("--project-root", type=Path)
    p_del.add_argument("--purpose", required=True, choices=list(DELEGATION_PURPOSES))
    p_del.add_argument("--task-dir", required=True)
    p_del.add_argument("--status", required=True, choices=list(DELEGATION_STATUSES))
    p_del.add_argument("--patch", type=Path)
    p_del.add_argument("--applied-file", action="append", default=[],
                       help="Project-root relative file written by the delegation (repeatable)")
    p_del.add_argument("--note", default="")

    p_son = sub.add_parser("sonic-entry")
    p_son.add_argument("--work-dir", required=True, type=Path)
    p_son.add_argument("--project-root", type=Path)
    p_son.add_argument("--pkg", required=True)
    p_son.add_argument("--symbol", required=True)
    p_son.add_argument("--mode", required=True, choices=list(SONIC_MODES))
    p_son.add_argument("--status", required=True, choices=list(SONIC_ENTRY_STATUSES))
    p_son.add_argument("--output-file", action="append", default=[])
    p_son.add_argument("--c-source", action="append", default=[])
    p_son.add_argument("--tier", choices=list(SONIC_TIERS))
    p_son.add_argument("--vl-bytes", type=int)
    p_son.add_argument("--dual-tags-ok", action="store_true")
    p_son.add_argument("--zero-branch-checked", action="store_true")
    p_son.add_argument("--loader-switched", action="store_true")
    p_son.add_argument("--note", default="")

    p_fix = sub.add_parser("fix")
    p_fix.add_argument("--work-dir", required=True, type=Path)
    p_fix.add_argument("--summary", required=True)
    p_fix.add_argument("--root-cause")
    p_fix.add_argument("--action")
    p_fix.add_argument("--files", nargs="*")

    p_sign = sub.add_parser("signoff", help="Record a human sign-off for an entry awaiting needs-human-signoff")
    p_sign.add_argument("--work-dir", required=True, type=Path)
    p_sign.add_argument("--pkg", required=True)
    p_sign.add_argument("--symbol", required=True)
    p_sign.add_argument("--kind", default="scalar-oracle", choices=["scalar-oracle", PERF_JUSTIFIED_PURE_GO],
                        help="scalar-oracle: the entry's scalar.c; perf-justified-pure-go: delivering pure Go for performance")
    p_sign.add_argument("--by", required=True, help="name of the human reviewer (the model must not sign off itself)")
    p_sign.add_argument("--note", required=True, help="what the reviewer checked and why the entry may ship without a runtime oracle")

    p_gate = sub.add_parser("gate")
    p_gate.add_argument("--work-dir", required=True, type=Path)
    p_gate.add_argument("--project-root", type=Path)
    p_gate.add_argument("--source-root", type=Path)
    p_gate.add_argument("--rerun", action="store_true", help="Re-evaluate a gate that already passed; recorded under gate.reruns")

    p_ren = sub.add_parser("render")
    p_ren.add_argument("--work-dir", required=True, type=Path)
    p_ren.add_argument("--project-root", type=Path)
    p_ren.add_argument(
        "--allow-partial",
        action="store_true",
        help=(
            "绕过门禁渲染草稿报告；需设置 KUNPENG_MIGRATION_ALLOW_PARTIAL=1，"
            "且用过之后阶段 6 闭合会被拒绝"
        ),
    )
    p_ren.add_argument("--followup", action="append", default=[], help="追加「必须执行」项（可重复，幂等写入状态）")
    p_ren.add_argument("--allow-late-render", action="store_true", help="Render after 阶段 6 was already closed; recorded under delivery.late_render")
    p_ren.add_argument("--attention", action="append", default=[], help="追加「建议关注」项（可重复，幂等写入状态）")


def _build_parser() -> argparse.ArgumentParser:
    """构建 state_manager 命令行解析器并注册全部子命令。"""
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)
    _add_stage_subparsers(sub)
    _add_execution_subparsers(sub)
    return ap


def main() -> int:
    """命令行主入口：解析子命令并分发执行，将预期异常转换为退出码 2。"""
    args = _build_parser().parse_args()
    handlers = {
        "init": cmd_init,
        "phase": cmd_phase,
        "set-track": cmd_set_track,
        "decision": cmd_decision,
        "switch": cmd_switch,
        "confirm": cmd_confirm,
        "prioritize": cmd_prioritize,
        "next-batch": cmd_next_batch,
        "accel-tag": cmd_accel_tag,
        "entry": cmd_entry,
        "delegation": cmd_delegation,
        "sonic-entry": cmd_sonic_entry,
        "signoff": cmd_signoff,
        "fix": cmd_fix,
        "gate": cmd_gate,
        "render": cmd_render,
    }
    try:
        return int(handlers[args.cmd](args) or 0)
    except (ValueError, FileNotFoundError, KeyError, OSError) as exc:
        sys.stderr.write(f"state_manager: ERROR: {exc}\n")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
