#!/usr/bin/env python3
"""从 plan9-cfg 的 CPG 输出生成函数摘要（Function Briefs）。

为每个 amd64 Plan 9 汇编函数汇总宿主声明、纯 Go 回退实现、GC 指针写告警、
指令与循环指纹、整数立即数、数据流和可观察的读写。
纯标准库，Python 3.9+。
"""

from __future__ import annotations

import argparse
from functools import lru_cache
import json
from pathlib import Path
import re
import sys
from typing import Any, Dict, List, Optional, Set, Tuple

sys.dont_write_bytecode = True
_SRC_DIR = Path(__file__).resolve().parents[1]
if str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))
from analyzer_common import ANALYSIS_ASSETS_DIR, ensure_import_paths  # noqa: E402

ensure_import_paths()

from go_signature import compare_go_signatures  # noqa: E402
from cpg import dispatch_targets, graph_for_analysis  # noqa: E402
import run  # noqa: E402
from plan9_frame import (
    SCOPE_MODES, classify_function_scope, eligible_frame, external_jump_targets, go_jump_target, local_transfer,
)  # noqa: E402
from plan9_flow import ValueFlow  # noqa: E402
import plan9_loop_opt  # noqa: E402
import plan9_regions  # noqa: E402
import static_ir  # noqa: E402
from plan9_isa import data_index, integer_immediate, literal_immediate  # noqa: E402


class _Signal:
    """将固定指令族展开为集合。只对允许的字母数字后缀做前缀检查。"""

    def __init__(self, row):
        if set(row) - {"exact", "families", "prefixes", "alpha_prefixes"}:
            raise ValueError(f"未知的指令信号字段 {row}")
        self.exact = set(row.get("exact", ()))
        for stems, suffixes in row.get("families", ()):
            self.exact.update(stem + suffix for stem in stems for suffix in suffixes)
        self.prefixes = tuple(row.get("prefixes", ()))
        self.alpha_prefixes = tuple(row.get("alpha_prefixes", ()))
        names = self.exact.union(self.prefixes, self.alpha_prefixes)
        if not names or any(not s.isascii() or not s.isalnum() or s != s.upper() for s in names):
            raise ValueError(f"无效的指令信号 {row}")

    def match(self, op):
        if op in self.exact:
            return True
        if len(op) < 2 or not op.isascii():
            return False
        return (op.startswith(self.prefixes) and op.isalnum()) or (
            op.startswith(self.alpha_prefixes) and op.isalpha()
        )


_SIGNALS_PATH = ANALYSIS_ASSETS_DIR / "recognition" / "signals.json"
_SIGNALS = json.loads(_SIGNALS_PATH.read_text(encoding="utf-8"))
if _SIGNALS["schema_version"] != 1:
    raise ValueError(f"不支持的指令信号表版本 {_SIGNALS_PATH}")
ISA_OP_RULES = [(name, _Signal(row)) for name, row in _SIGNALS["isa"].items()]
AMD64_IDIOM_RULES = [(name, _Signal(row)) for name, row in _SIGNALS["idioms"].items()]
_BULK_MOVE = _Signal(_SIGNALS["bulk_move"])


@lru_cache(maxsize=4096)
def _opcode_signals(op):
    """仅缓存信号表对助记符的不可变结果。编码、寄存器和循环上下文每次重算。"""
    isa = frozenset(tag for tag, rule in ISA_OP_RULES if rule.match(op))
    idioms = tuple(name for name, rule in AMD64_IDIOM_RULES if rule.match(op))
    return isa, idioms, _BULK_MOVE.match(op)


def classify_instruction_isa(op: str, args: List[str], encoding: Optional[str] = None) -> Set[str]:
    """优先使用编码证据。缺少证据时按寄存器和指令族给出粗粒度 ISA 标签。"""
    op_u = op.upper()
    tags = set(_opcode_signals(op_u)[0])
    arg_blob = " ".join(args)
    if encoding == "evex" or re.search(r"\bZ\d+\b|\bK[0-7]\b", arg_blob):
        # V 前缀的通用提示不能把同一条 EVEX 同时算成 AVX2。
        tags.discard("AVX2")
        tags.add("AVX512")
    elif encoding == "vex" or re.search(r"\bY\d+\b", arg_blob):
        tags.add("AVX2")
    return tags


def _normalized_opcode(ins):
    """只将已建模的零掩码后缀归入基础指令族；替换适用性仍由站点证据判定。"""
    op = ins.get("op", "").upper()
    lane = ins.get("lane_effect") or {}
    if op.endswith(".Z") and not ins.get("gaps") and (lane.get("mask") or {}).get("inactive") == "zero":
        op = op[:-2]
    return op


def _instruction_signals(ins):
    op = _normalized_opcode(ins)
    lane = ins.get("lane_effect") or {}
    args = ins.get("args", [])
    if ins.get("operands"):
        args = [a.get("register") or a.get("index") or "" for a in ins["operands"]]
    return op, classify_instruction_isa(op, args, lane.get("encoding"))


def _function_signals(
    blocks: List[Dict[str, Any]],
    loop_block_ids: Set[str],
) -> Tuple[int, int, List[str], Set[str], Set[str]]:
    """统计总指令数、向量指令数，并提取 amd64 SIMD 与算法惯用法信号列表。"""
    isa_tags: Set[str] = set()
    opcodes: Set[str] = set()
    total_insns = 0
    vec_insns = 0
    bulk_moves = 0
    idioms: Set[str] = set()

    for b in blocks:
        in_loop = b.get("id") in loop_block_ids
        for ins in b.get("instructions", []):
            total_insns += 1
            op_u, ins_tags = _instruction_signals(ins)
            if op_u:
                opcodes.add(op_u)
            isa_tags.update(ins_tags)
            if ins_tags & {"SSE", "AVX2", "AVX512", "AES_CRYPTO"}:
                vec_insns += 1
            _, matched, bulk = _opcode_signals(op_u)
            idioms.update(matched)
            if bulk and (in_loop or matched):
                bulk_moves += 1

    if bulk_moves >= 2:
        idioms.add("bulk_zero_copy")
    return total_insns, vec_insns, sorted(idioms), isa_tags, opcodes


def extract_amd64_signals(
    blocks: List[Dict[str, Any]],
    loop_block_ids: Set[str],
) -> Tuple[int, int, List[str]]:
    """返回独立信号统计，与完整指纹复用相同分类。"""
    return _function_signals(blocks, loop_block_ids)[:3]


def extract_immediates(instructions: List[Dict[str, Any]]) -> List[int]:
    """保留可达指令中的全部整数立即数，包含顺序、重复值和符号。地址位移不属于整数立即数。"""
    result = []
    for ins in instructions:
        operands = ins.get("operands")
        values = map(integer_immediate, operands) if operands else map(literal_immediate, ins.get("args", []))
        result.extend(value for value in values if value is not None)
    return result


SNIPPET_LINES = 60
KEY_REGION_LIMIT = 12


def _fingerprint_function(fn: Dict[str, Any], frame: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """提取单个 amd64 汇编函数的 ISA、访存模式、循环控制、GC 指针写、整数立即数、SIMD 惯用法与外跳目标特征。

    ABI 参数与返回槽的读写属于调用约定流量，不计入函数的业务访存模式。
    宿主帧只对 ABI0 入口适用；寄存器 ABI 的入口不按 ABI0 布局过滤访存。
    """
    frame = plan9_regions.applicable_frame(fn, frame)
    blocks = [b for b in fn.get("blocks", []) if b.get("reachable", True)]
    insns = [ins for b in blocks for ins in b.get("instructions", [])]

    gc_writes: List[Dict[str, Any]] = []
    reads_mem = writes_mem = indexed_mem = has_calls = False
    widths: Set[int] = set()
    cross_block_vecs: Set[str] = set()

    for ins in insns:
        if ins.get("gc_pointer_writes"):
            op = _normalized_opcode(ins)
            gc_writes.append({"line": ins.get("line"), "op": op, "fields": ins["gc_pointer_writes"]})
        for mem in ins.get("memory", []):
            acc = mem.get("access", "")
            if acc == "prefetch":
                continue
            if frame and (
                plan9_regions._frame_slot(frame, "params", mem.get("address") or {})
                or plan9_regions._frame_slot(frame, "results", mem.get("address") or {})
            ):
                continue
            if "read" in acc:
                reads_mem = True
            if "write" in acc:
                writes_mem = True
            if mem.get("width_bits"):
                widths.add(int(mem["width_bits"]))
            addr = mem.get("address") or {}
            if data_index(addr) or not addr.get("index") and addr.get("scale", 1) > 1:
                indexed_mem = True
        if ins.get("flow", "") == "call":
            has_calls = True

    if gc_writes:
        mem_pattern = "pointer-writeback"
    elif reads_mem and writes_mem:
        mem_pattern = "read-write-indexed" if indexed_mem else "read-write"
    elif reads_mem:
        mem_pattern = "read-only-indexed" if indexed_mem else "read-only"
    elif writes_mem:
        mem_pattern = "write-only"
    else:
        mem_pattern = "register-only"

    regions = fn.get("regions", [])
    loop_regions = [r for r in regions if r.get("kind") == "loop"]
    edges = fn.get("edges", [])
    has_indirect_jump = any(e.get("target_kind") == "indirect" for e in edges)
    for r in regions:
        if r.get("kind") == "block":
            for v in r.get("live_in", []):
                if re.match(r"^[XYZ]\d+", str(v)):
                    cross_block_vecs.add(str(v))
    # 非回边块上的条件/直落出口意味着循环存在提前退出。
    has_early_exit = any(
        not path.get("at_latch") and path.get("kind") in {"taken", "fallthrough"}
        for r in loop_regions
        for path in (r.get("loop_domain") or {}).get("exit_paths", [])
    )
    loop_block_ids = {b for r in loop_regions for b in r.get("blocks", [])}
    total_insns, vec_insns, amd64_idioms, isa_tags, opcodes = _function_signals(blocks, loop_block_ids)
    if not isa_tags:
        isa_tags.add("SCALAR")

    return {
        "blocks": blocks,
        "insns": insns,
        "isa_tags": sorted(isa_tags),
        "opcodes": sorted(opcodes),
        "gc_writes": gc_writes,
        "mem_pattern": mem_pattern,
        "memory_widths": sorted(widths),
        "indexed_memory": indexed_mem,
        "loop_count": len(loop_regions),
        "has_indirect_jump": has_indirect_jump,
        "external_jump_targets": external_jump_targets(fn),
        "has_calls": has_calls,
        "cross_block_vecs": sorted(cross_block_vecs),
        "has_early_exit": has_early_exit,
        "immediates": extract_immediates(insns),
        "total_insns": total_insns,
        "vec_insns": vec_insns,
        "amd64_idioms": amd64_idioms,
    }


def _snippet(project_root: Optional[Path], reference: Dict[str, Any]) -> str:
    """读取 Go 参考实现的源码片段，最多 SNIPPET_LINES 行；文件不可读时返回空串。"""
    if not project_root:
        return ""
    try:
        lines = (project_root / reference["file"]).read_text(encoding="utf-8", errors="ignore").splitlines()
    except OSError:
        return ""
    start, end = reference["lines"]
    return "\n".join(lines[start - 1 : min(end, start - 1 + SNIPPET_LINES)])


def _caller_guards(call: Dict[str, Any]) -> List[Dict[str, Any]]:
    return [
        {"condition": guard["condition"], "branch": guard["branch"], "line": guard["line"]}
        for guard in call.get("lexical_guards") or []
    ]


def _index_host_uses(
    hosts, package_value_uses, active, *, details=True,
    cross_calls=(), cross_dispatches=(), cross_value_uses=(),
):
    """每个活动入口按调用类别记录引用。纯摘要只需要类别是否存在。"""
    index = {}

    def add(target, kind, host, record):
        if target in active:
            records = index.setdefault(target, {}).setdefault(kind, [])
            if details:
                records.append((host, record))

    for host in hosts:
        calls = host.get("calls") or ()
        forwarded = host.get("wrapper_for")
        if forwarded:
            # 薄包装对入口的调用不带守卫，入口的执行条件只取决于薄包装的调用方：薄包装调用方的调用点
            # 代替薄包装自己的调用点。薄包装没有调用方时保留它自己的调用，入口的调用状态不变。
            if host.get("wrapper_callers"):
                calls = ()
                for use in host["wrapper_callers"]:
                    caller = {"name": use["function"], "receiver": use.get("receiver", ""), "file": use["file"],
                              "baseline_counterpart": use.get("baseline_counterpart")}
                    add(forwarded, "callers", caller, dict(use["call"], via=host["name"]))
            if details and forwarded in active and host.get("wrapper_value_uses"):
                # 薄包装被当作函数值使用时，入口可能从定位不到的调用点到达。
                add(forwarded, "unknown_calls", host, [
                    {"callee": host["name"], "line": gap["line"]} for gap in host["wrapper_value_uses"]
                ])
        for call in calls:
            add(call.get("target"), "callers", host, call)
        for call in host.get("function_value_dispatches") or ():
            for target in dispatch_targets(call):
                add(target, "dispatch", host, call)
        unresolved = host.get("unresolved_calls") if details else None
        seen = set()
        for use in host.get("function_value_uses") or ():
            target = use.get("target")
            add(target, "value_uses", host, use)
            if unresolved and target in active and target not in seen:
                # 一个宿主多次取同一函数值，其未知调用只追加一次。
                add(target, "unknown_calls", host, unresolved)
                seen.add(target)
    for use in package_value_uses:
        add(use.get("target"), "value_uses", None, use)
    for call in cross_calls:
        add(call.get("target"), "cross_callers", None, call)
    for call in cross_dispatches:
        add(call.get("target"), "cross_dispatch", None, call)
    for use in cross_value_uses:
        add(use.get("target"), "cross_value_uses", None, use)
    return index


def _host_uses(found):
    """按宿主顺序构造调用与函数值使用记录，跨包记录与包级使用附后。经薄包装到达入口的调用点带 via。"""
    out: Dict[str, List[Dict[str, Any]]] = {"callers": [], "dispatch": [], "value_uses": [], "unknown_calls": []}
    for host, call in found.get("callers") or ():
        baseline = host.get("baseline_counterpart") or {}
        record = {
            "function": host["name"], "receiver": host.get("receiver", ""), "file": host["file"], "line": call["line"],
            "guards": _caller_guards(call),
            "arguments": call.get("arguments") or [],
            "results": call.get("results") or [],
            "returned": bool(call.get("returned")),
            "closure_variable": call.get("variable") or "",
            "alternate_calls": call.get("alternate_calls") or [],
            "continuation": [
                {"kind": step["kind"], "line": step["line"], "text": step["text"][:160]}
                for step in (call.get("continuation") or [])[:5]
            ],
            "continuation_calls": call.get("continuation_calls") or [],
            "baseline_file": baseline.get("file", ""),
        }
        if call.get("via"):
            record["via"] = call["via"]
        out["callers"].append(record)
    for _, call in found.get("cross_callers") or ():
        out["callers"].append({
            "cross_package": True,
            "package": call.get("caller_package", ""),
            "function": call.get("caller_function", ""),
            "receiver": call.get("caller_receiver", ""),
            "file": call.get("file", ""),
            "line": call.get("line", 0),
            "guards": _caller_guards(call),
            "arguments": [],
            "results": [],
            "returned": False,
            "closure_variable": "",
            "alternate_calls": [],
            "continuation": [],
            "continuation_calls": [],
            "baseline_file": "",
            **({"via": call["via"]} if call.get("via") else {}),
        })
    for host, call in found.get("dispatch") or ():
        baseline = host.get("baseline_counterpart") or {}
        out["dispatch"].append({
            "function": host["name"], "file": host["file"], "line": call["line"], "variable": call["variable"],
            "guards": _caller_guards(call), "continuation_calls": call.get("continuation_calls") or [],
            "baseline_file": baseline.get("file", ""),
        })
    for _, call in found.get("cross_dispatch") or ():
        out["dispatch"].append({
            "cross_package": True,
            "package": call.get("caller_package", ""),
            "function": call.get("caller_function", ""),
            "file": call.get("file", ""),
            "line": call.get("line", 0),
            "variable": call.get("variable", ""),
            "guards": _caller_guards(call),
            "continuation_calls": [],
            "baseline_file": "",
        })
    for host, use in found.get("value_uses") or ():
        out["value_uses"].append({
            "file": use.get("file", "") if host is None else host["file"],
            "function": "" if host is None else host["name"], "line": use["line"], "use": use["use"],
            "variable": use.get("variable", ""), "text": use["text"][:120],
        })
    for _, use in found.get("cross_value_uses") or ():
        out["value_uses"].append({
            "cross_package": True,
            "package": use.get("caller_package", ""),
            "file": use.get("file", ""),
            "function": use.get("caller_function", ""),
            "line": use.get("line", 0),
            "use": use.get("use", "value"),
            "variable": use.get("variable", ""),
            "text": (use.get("text") or "")[:120],
        })
    for host, unresolved in found.get("unknown_calls") or ():
        out["unknown_calls"].extend(
            {"file": host["file"], "function": host["name"], "callee": call["callee"], "line": call["line"]}
            for call in unresolved
        )
    return out


def _call_status(
    found: Dict[str, List[Any]],
    init_calls: List[Dict[str, Any]], init_candidates: List[Dict[str, Any]],
) -> str:
    """按摘要的调用状态优先级归纳调用路径：同包直调、跨包直调、init 调用、函数值分发与纯函数值使用依次判定。"""
    if "callers" in found:
        return "direct"
    if "cross_callers" in found:
        return "cross-package-direct"
    if init_calls:
        return "package-init-call"
    if init_candidates:
        return "package-init-call-candidate"
    if "dispatch" in found:
        return "function-value-dispatch"
    if "cross_dispatch" in found:
        return "cross-package-dispatch"
    if "value_uses" in found or "cross_value_uses" in found:
        return "function-value-only"
    # 当前构建配置下找不到调用方，不等于入口无用：可能受更高 GOAMD64 档位或其他构建标签保护。
    return "no-caller-in-build-context"


def _key_regions(regions: List[Dict[str, Any]], function_id: str) -> Tuple[List[Dict[str, Any]], int]:
    """整理循环区域供摘要展示与脚本核对：直接成员、嵌套循环、指令数、出口条件与区域内的事实站点。

    JSON 保留全部区域，显示裁剪只作用于 Markdown。
    """
    out = []
    for region in regions:
        out.append({
            # id 是可直接用于查询的短 ID；function_id 与 region_id 标明它属于哪个函数。
            "id": region["id"].rsplit("/", 1)[-1],
            "function_id": function_id,
            "region_id": region["id"].rsplit("/", 1)[-1],
            "kind": region["kind"],
            "header": region["header"],
            "blocks": region["blocks"],
            "block_count": region["block_count"],
            "all_blocks": region["all_blocks"],
            "nested": [name.rsplit("/", 1)[-1] for name in region["nested"]],
            "nested_blocks": region["nested_blocks"],
            "entries": region["entries"][:6],
            "exit_conditions": region["exit_conditions"][:8],
            "exits": [{"from": item["from"], "kind": item["kind"]} for item in region["exits"]][:8],
            "loop_carried": [value for value in region["loop_carried"] if value != "@memory"][:12],
            "memory_carried": "@memory" in region["loop_carried"],
            "instruction_count": region["instruction_count"],
            "operations": sorted(set(region["operations"])),
            "abi_returns": len(region["sinks"]["abi_returns"]),
            "state_writes": len(region["sinks"]["state_writes"]),
            "write_params": sorted({p for item in region["sinks"]["state_writes"]
                                    for p in plan9_regions.store_params(item)}),
            "gaps": len(region["gaps"]),
            "source": region["source"],
        })
    out.sort(key=lambda region: (-len(set(region["operations"])), -region["state_writes"], region["block_count"]))
    return out, len(regions)


def _gap_summary(gaps):
    return {"count": len(gaps), "items": [
        {"at": gap.get("instruction", gap.get("block")), "reason": gap.get("reason")} for gap in gaps[:6]
    ]}


def _queryable(regions: List[Dict[str, Any]], facts: List[Dict[str, Any]], instruction_count: int = 0) -> List[Dict[str, Any]]:
    """列出摘要给出的每个可查询项：全部循环与全部事实站点。"""
    loops = sorted(
        ({"id": region["id"], "kind": "loop", "instruction_count": region["instruction_count"]} for region in regions),
        key=lambda item: item["id"],
    )
    sites = sorted(
        ({"id": f"slice-{fact['site_id']}", "kind": "slice", "operation": fact["operation"], "site_id": fact["site_id"]} for fact in facts),
        key=lambda item: item["id"],
    )
    # 函数体本身总是可查：没有循环也没有站点的短函数同样要能看到指令、写入归属和出口。
    body = [{"id": "body", "kind": "function", "instruction_count": instruction_count}]
    return loops + sites + body


# 参考关系对应的阅读角色，顺序即摘要里的阅读顺序。只有入口基线能充当 pure_go_fallback；
# 其余是调用点前后、分发变量其他取值或其他构建下的 Go 代码，只供阅读。
_REFERENCE_ROLES = {
    "baseline-implementation": "entry-baseline",
    "baseline-counterpart": "caller-baseline",
    "wrapper-baseline-counterpart": "wrapper-baseline",
    "alternate-value": "alternative-implementation",
    "other-build-implementation": "other-build-implementation",
    "alternate-branch": "alternate-branch-logic",
    "continuation": "post-call-logic",
    "assembly-jump-target": "jump-target",
}
_ROLE_ORDER = [
    "entry-baseline", "jump-target", "caller-baseline", "wrapper-baseline", "alternative-implementation",
    "other-build-implementation", "alternate-branch-logic", "post-call-logic", "unclassified",
]
# 提取器给出的 baseline_state 到留空原因的映射；located 以外的状态都不能充当入口基线。
_BASELINE_REASONS = {
    "absent": "no-baseline-implementation",
    "ambiguous": "ambiguous-baseline",
    "entry-active-in-baseline": "entry-active-in-baseline",
    "forwards-to-assembly": "forwards-to-assembly",
    "disabled": "baseline-disabled",
}
BASELINE_NOTE = (
    "A located baseline only shows that a Go counterpart can be built for a differential. Independence from the "
    "assembly and output equivalence still need tests."
)


def reference_roles(relations: List[str]) -> List[str]:
    """把一组参考关系映射成去重并按阅读顺序排列的角色。"""
    roles = {_REFERENCE_ROLES.get(relation, "unclassified") for relation in relations}
    return sorted(roles, key=_ROLE_ORDER.index)


def _same_line_implementations(hosts: List[Dict[str, Any]]) -> Set[Tuple[str, int]]:
    """找出整个 CPG 里被不同实现共享的 `file:line`，供参考键区分同一行的多个声明。"""
    locations: Dict[Tuple[str, int], Set[Tuple[str, str]]] = {}
    for host in hosts:
        refs = (host.get("go_references") or []) + (host.get("other_build_implementations") or [])
        if host.get("jump_body"):
            refs.append(host["jump_body"])
        for reference in refs:
            names = locations.setdefault((reference["file"], reference["line"]), set())
            names.add((reference.get("receiver", ""), reference["function"]))
    return {location for location, names in locations.items() if len(names) > 1}


def _go_references(
    host: Dict[str, Any], references: Dict[str, Dict[str, Any]], project_root: Optional[Path], source_checked: bool = False,
    same_line: Set[Tuple[str, int]] = frozenset(),
) -> Tuple[List[Dict[str, Any]], Optional[Dict[str, Any]], Dict[str, Any], List[Dict[str, Any]]]:
    """整理该汇编入口可达的 Go 参考，按来源去重并保留每个站点，再判定入口基线。

    参考列表按角色、函数名和位置排序，与声明顺序无关；同一行有多个声明时，键带上接收者与函数名，
    与提取器的合并口径一致，不丢掉同行的不同实现。`pure_go_fallback` 只取入口基线，并要求候选唯一、
    解析出的实现与宿主记录的基线位置一致、基线构建排除原入口、实现不转发到汇编、签名与入口声明兼容；
    任一条件不满足就留空并列出原因。续写和互补分支里的函数是调用点前后的逻辑，不是入口的纯 Go 对照。
    """
    def record(reference: Dict[str, Any]) -> str:
        file, line = reference["file"], reference["line"]
        key = f"{file}:{line}"
        if (file, line) in same_line:
            receiver = reference.get("receiver", "")
            key = f"{key}:{receiver}.{reference['function']}" if receiver else f"{key}:{reference['function']}"
        if key not in references:
            references[key] = {
                "file": file, "func": reference["function"], "receiver": reference.get("receiver", ""),
                "lines": [line, reference["end_line"]], "signature": reference["signature"],
                "snippet": _snippet(project_root, {"file": file, "lines": [line, reference["end_line"]]}),
            }
        return key

    out: List[Dict[str, Any]] = []
    for reference in host.get("go_references") or []:
        out.append({
            "ref": record(reference), "function": reference["function"], "receiver": reference.get("receiver", ""),
            "signature": reference["signature"], "relation": sorted(set(reference["relation"])),
            "roles": reference_roles(reference["relation"]), "via": sorted(set(reference["via"])),
            "sites": reference.get("sites") or [], "chain": reference.get("chain") or [],
        })
    out.sort(key=lambda item: (_ROLE_ORDER.index(item["roles"][0]), item["function"], item["receiver"], item["ref"]))

    other_build: List[Dict[str, Any]] = []
    for reference in host.get("other_build_implementations") or []:
        other_build.append({
            "ref": record(reference), "function": reference["function"], "receiver": reference.get("receiver", ""),
            "file": reference["file"], "lines": [reference["line"], reference["end_line"]],
            "signature": reference["signature"], "conditions": reference.get("conditions") or [],
            "signature_verdict": compare_go_signatures(reference["signature"], host.get("signature"))["verdict"],
        })
    other_build.sort(key=lambda item: (item["signature_verdict"] != "compatible", item["ref"]))

    reasons: List[str] = []
    if not host:
        # 没有宿主记录：入口没有包级 Go 声明，或一条声明对应不止一个汇编入口。
        reasons.append("no-unique-go-declaration")
    elif host.get("baseline_state") is None:
        # 新图里带唯一汇编入口的声明一定有基线状态；没有状态说明是旧图，无法证明基线构建排除了原入口。
        reasons.append("legacy-graph")
    elif host["baseline_state"] != "located":
        reasons.append(_BASELINE_REASONS.get(host["baseline_state"], f"baseline-{host['baseline_state']}"))
    candidates = [item for item in out if "entry-baseline" in item["roles"]]
    if not reasons and len(candidates) > 1:
        # 多条入口基线候选无法唯一择一，谁都不能充当回退。
        reasons.append("ambiguous-entry-baseline")
    if not reasons and not candidates:
        reasons.append("no-baseline-implementation")
    fallback: Optional[Dict[str, Any]] = None
    if not reasons:
        verdict = compare_go_signatures(candidates[0]["signature"], host.get("signature"))["verdict"]
        if verdict == "compatible":
            # located 只说明提取时实现唯一；这里另核对参考解析出的实现与宿主记录的基线位置一致，
            # 防止旧图、手改图或同行折叠把另一个函数当作入口基线。
            entry = references[candidates[0]["ref"]]
            counterpart = host.get("baseline_counterpart") or {}
            located = (
                (entry["func"], entry["receiver"]) == (host.get("name"), host.get("receiver", ""))
                and (entry["file"], tuple(entry["lines"])) == (
                    counterpart.get("file"), (counterpart.get("line"), counterpart.get("end_line")))
            )
            if located:
                fallback = {
                    "file": entry["file"], "func": entry["func"], "lines": list(entry["lines"]),
                    "relation": candidates[0]["relation"], "signature_verdict": verdict,
                }
            else:
                reasons.append("entry-baseline-unresolved")
        else:
            reasons.append("signature-incompatible" if verdict == "incompatible" else "signature-unknown")
    status = {
        "verdict": "located" if fallback else "none", "reasons": reasons,
        "source_checked": bool(source_checked), "note": BASELINE_NOTE,
    }
    return out, fallback, status, other_build


def build_single_brief(
    fn: Dict[str, Any],
    host: Dict[str, Any],
    project_root: Optional[Path],
    flow: ValueFlow,
    found_uses: Dict[str, List[Any]],
    references: Dict[str, Dict[str, Any]],
    report=None,
    source_checked: bool = False,
    same_line: Set[Tuple[str, int]] = frozenset(),
    *, include_slices: bool = True,
) -> Dict[str, Any]:
    """为单个 amd64 汇编函数汇总指纹、站点级操作事实、可观察写入、出口返回、关键区域与模式。

    仅输出摘要时省略宿主调用明细和展示用切片，仍提取站点、调用状态和模式证据。
    """
    fp = _fingerprint_function(fn, host.get("frame"))
    go_name = host.get("name") or fn.get("name", "").lstrip("·")
    sig = host.get("signature", "")

    analysis = plan9_regions.analyze(fn, flow, host.get("frame"), include_slices=include_slices)
    facts = analysis["facts"]
    regions, region_count = _key_regions(analysis["regions"], fn["id"])
    # 直调初值与未定调用候选按目标 ID 从本端 host 取：两个构建各自提取，另一端的记录不会混入。
    init_calls = host.get("var_init_calls") or []
    init_candidates = host.get("init_call_candidates") or []
    call_status = _call_status(found_uses, init_calls, init_candidates)
    uses = _host_uses(found_uses)
    jump = go_jump_target(fn, host)
    if jump:
        relation = "assembly-jump-target"
        site = {"relation": relation, "via": go_name, "file": fn["file"], "line": jump["jump_line"]}
        refs = list(host.get("go_references") or [])
        for i, old in enumerate(refs):
            if not old.get("receiver") and all(old[k] == jump[k] for k in ("file", "line", "function")):
                # 例如调用方的互补分支也执行同一个实现。保留两个站点，不改写原图。
                refs[i] = {**old, "relation": [*old["relation"], relation], "via": [*old["via"], go_name],
                           "sites": [*(old.get("sites") or []), site]}
                break
        else:
            refs.append({**jump, "relation": [relation], "via": [go_name], "sites": [site]})
        host = {**host, "go_references": refs}
    go_references, fallback, fallback_status, other_build = _go_references(
        host, references, project_root, source_checked, same_line)
    # 函数级缺口单列：循环之外的无法解析转移不属于任何关键区域，但仍要如实报告。
    body = next((region for region in fn.get("regions") or [] if region.get("kind") == "function"), {})
    gaps = body.get("gaps") or []
    sinks = analysis["sinks"]
    state_params = sorted({p for item in sinks["state_writes"] for p in plan9_regions.store_params(item)})

    row: Dict[str, Any] = {
        "function_id": fn["id"],
        "symbol": fn.get("name", ""),
        "file": fn.get("file", ""),
        "line": fn.get("line", 0),
        "build_active": True,
        "go_host": {
            "name": go_name,
            "package": host.get("package", ""),
            "file": host.get("file", ""),
            "signature": sig,
            "gc_pointer_slots": host.get("gc_pointer_slots", []),
            **{key: host[key] for key in ("numeric_types", "same_signature") if host.get(key)},
            **({"file_directives": host["file_directives"]} if "file_directives" in host else {}),
        },
        "go_references": go_references,
        # 入口基线只在同包同名实现唯一、基线构建排除原入口且签名兼容时填充；留空原因见 fallback_status。
        "pure_go_fallback": fallback,
        "fallback_status": fallback_status,
        "other_build_implementations": other_build,
        "reference_gaps": host.get("reference_gaps") or [],
        "callers": uses["callers"],
        "dispatch": uses["dispatch"],
        "var_init_calls": init_calls,
        "init_call_candidates": init_candidates,
        "call_status": call_status,
        "function_value_uses": uses["value_uses"],
        "unknown_calls": uses["unknown_calls"],
        "gc_pointer_writes": fp["gc_writes"],
        "simd_profile": {
            "amd64_vec_insns": fp["vec_insns"],
            "amd64_vec_ratio": round(fp["vec_insns"] / max(1, fp["total_insns"]), 3),
            "amd64_idioms": fp["amd64_idioms"],
        },
        "fingerprints": {
            "isa_tags": fp["isa_tags"],
            "opcodes": fp["opcodes"],
            "has_lock_or_barrier": "ATOMIC_LOCK" in fp["isa_tags"],
            "immediates": fp["immediates"],
            "memory_pattern": fp["mem_pattern"],
            "memory_widths": fp["memory_widths"],
            "indexed_memory": fp["indexed_memory"],
            "block_count": len(fp["blocks"]),
            "instruction_count": len(fp["insns"]),
            "natural_loop_count": fp["loop_count"],
            "has_early_exit": fp["has_early_exit"],
            "has_indirect_jump": fp["has_indirect_jump"],
            "external_jump_targets": fp["external_jump_targets"],
            "has_opaque_control_flow": any(gap.get("reason") == "opaque-control-flow" for gap in gaps),
            "has_calls": fp["has_calls"],
            "amd64_idioms": fp["amd64_idioms"],
            "cross_block_vec_regs": fp["cross_block_vecs"],
        },
        "operations": facts,
        "regions": regions,
        "region_count": region_count,
        "queryable": _queryable(regions, facts, len(fp["insns"])),
        "sinks": {
            # 保留全部写点，便于核对每条指令。
            "abi_returns": sinks["abi_returns"],
            "abi_return_count": len(sinks["abi_returns"]),
            "state_writes": sinks["state_writes"],
            "state_write_count": len(sinks["state_writes"]),
            "state_write_params": state_params,
            "unattributed_state_writes": sum(1 for item in sinks["state_writes"] if not plan9_regions.has_write_origin(item)),
            "stack_write_count": len(sinks.get("stack_writes") or []),
            "indexed_access_count": len(sinks["indexed_accesses"]),
            # 跨槽越界的写回指令逐条保留，供缺口分类和复核。
            "slot_overflows": sinks.get("slot_overflows") or [],
        },
        "observable": {
            **analysis["exits"],
            "state_write_count": len(sinks["state_writes"]),
            # 转调证明前仍检查原图是否仅有唯一调用缺口且不在循环里。
            "gap_count": len(gaps) + sum(len(region["gaps"]) for region in analysis["regions"]),
        },
    }
    if fn.get("source_file"):
        row["source_file"] = fn["source_file"]
    if report is not None:
        detail = report.analyze(fn, host, row, flow)
        row["optimization"] = plan9_loop_opt.analyze_optimization(
            fn, detail[0], list(static_ir.regions(fn)), host,
            callers=row["callers"], dispatches=row["dispatch"], sinks=sinks,
            facts=detail[2], call_status=call_status,
            unknown_calls=row["unknown_calls"], function_value_uses=row["function_value_uses"],
        )
        # 简报行与逐函数导出都带上只读表；进程内重放不经过 report.write，所以在这里单独挂到行上。
        row["data_tables"] = plan9_regions.data_tables(fn, sinks.get("data_reads"))
        if report.path is not None:
            report.write(fn, host, row, detail, sinks)
    else:
        # 旧接口接受只有指纹的输入。可显示线索，但缺边或缺 AST 时不确认操作事实。
        row["gaps"] = _gap_summary(gaps)
        row["observable"].update(gap_count=len(gaps), analysis_gap_count=1)
        for site in facts:
            site["certainty"] = "unknown"
    return row


def build_skipped_brief(
    fn: Dict[str, Any],
    host: Dict[str, Any],
    found_uses: Dict[str, List[Any]],
    scope_info: Dict[str, Any],
) -> Dict[str, Any]:
    """Build a lightweight brief row for out-of-scope or hw-probe functions without heavy L2/L3 analysis."""
    fp = _fingerprint_function(fn, host.get("frame"))
    go_name = host.get("name") or fn.get("name", "").lstrip("·")
    sig = host.get("signature", "")
    init_calls = host.get("var_init_calls") or []
    init_candidates = host.get("init_call_candidates") or []
    call_status = _call_status(found_uses, init_calls, init_candidates)
    uses = _host_uses(found_uses)
    row: Dict[str, Any] = {
        "function_id": fn["id"],
        "symbol": fn.get("name", ""),
        "file": fn.get("file", ""),
        "line": fn.get("line", 0),
        "build_active": True,
        "go_host": {
            "name": go_name,
            "package": host.get("package", ""),
            "file": host.get("file", ""),
            "signature": sig,
            "gc_pointer_slots": host.get("gc_pointer_slots", []),
            **{key: host[key] for key in ("numeric_types", "same_signature") if host.get(key)},
            **({"file_directives": host["file_directives"]} if "file_directives" in host else {}),
        },
        "go_references": [],
        "pure_go_fallback": None,
        "fallback_status": {
            "verdict": "none",
            "reasons": [scope_info["reason"]],
            "source_checked": False,
            "note": BASELINE_NOTE,
        },
        "other_build_implementations": [],
        "reference_gaps": host.get("reference_gaps") or [],
        "callers": uses["callers"],
        "dispatch": uses["dispatch"],
        "var_init_calls": init_calls,
        "init_call_candidates": init_candidates,
        "call_status": call_status,
        "function_value_uses": uses["value_uses"],
        "unknown_calls": uses["unknown_calls"],
        "gc_pointer_writes": fp["gc_writes"],
        "simd_profile": {
            "amd64_vec_insns": fp["vec_insns"],
            "amd64_vec_ratio": round(fp["vec_insns"] / max(1, fp["total_insns"]), 3),
            "amd64_idioms": fp["amd64_idioms"],
        },
        "fingerprints": {
            "isa_tags": fp["isa_tags"],
            "opcodes": fp["opcodes"],
            "has_lock_or_barrier": "ATOMIC_LOCK" in fp["isa_tags"],
            "immediates": fp["immediates"],
            "memory_pattern": fp["mem_pattern"],
            "memory_widths": fp["memory_widths"],
            "indexed_memory": fp["indexed_memory"],
            "block_count": len(fp["blocks"]),
            "instruction_count": len(fp["insns"]),
            "natural_loop_count": fp["loop_count"],
            "has_early_exit": fp["has_early_exit"],
            "has_indirect_jump": fp["has_indirect_jump"],
            "external_jump_targets": fp["external_jump_targets"],
            "has_opaque_control_flow": False,
            "has_calls": fp["has_calls"],
            "amd64_idioms": fp["amd64_idioms"],
            "cross_block_vec_regs": fp["cross_block_vecs"],
        },
        "operations": [],
        "regions": [],
        "region_count": 0,
        "queryable": [],
        "sinks": {
            "abi_returns": [], "abi_return_count": 0, "state_writes": [], "state_write_count": 0,
            "state_write_params": [], "unattributed_state_writes": 0, "stack_write_count": 0,
            "indexed_access_count": 0, "slot_overflows": [],
        },
        "observable": {
            "exits": [], "tail_exits": [], "all_exits_return": None,
            "oversized": [], "partial_writes": [], "state_write_count": 0,
            "gap_count": 0, "analysis_gap_count": 0,
        },
        "gaps": {"count": 0, "items": []},
        "scope_status": scope_info["status"],
        "scope_reason": scope_info["reason"],
        "default_scope_status": scope_info["default_status"],
        "default_scope_reason": scope_info["default_reason"],
        "skipped": True,
        "skip_reason": scope_info["reason"],
    }
    if fn.get("source_file"):
        row["source_file"] = fn["source_file"]
    return row


def _collect_forwarded_scope_context(cpg, functions, active, host_by_fn, host_uses):
    """Index single-instruction frameless same-pkg JMP forwarders before consume drops graph edges."""
    transfer_targets = {}
    for edge in cpg.get("edges") or ():
        if edge.get("kind") == "direct_transfer" and edge.get("from") and edge.get("to"):
            transfer_targets[edge["from"]] = edge["to"]
    edges = {}
    for fn in functions:
        fid = fn.get("id")
        if fid not in active:
            continue
        blocks = [b for b in fn.get("blocks") or () if b.get("reachable", True)]
        if len(blocks) != 1 or len(blocks[0].get("instructions") or ()) != 1:
            continue
        ins = blocks[0]["instructions"][0]
        if eligible_frame(fn) == 0 and ins.get("op") == "JMP" and local_transfer(fn, ins):
            callee = ins.get("callee") or transfer_targets.get(ins.get("id"))
            if callee in active:
                edges[fid] = callee
    fwd_hosts = {}
    fwd_uses = {}
    fwd_inits = {}
    for src in edges:
        src_host = host_by_fn.get(src) or {}
        src_uses = host_uses.get(src) or {}
        src_inits = list(src_host.get("var_init_calls") or ())
        src_cands = list(src_host.get("init_call_candidates") or ())
        seen = {src}
        cur = edges[src]
        while cur and cur not in seen:
            seen.add(cur)
            if src_host.get("role") == "declaration":
                existing = fwd_hosts.get(cur)
                if existing is None or (not (existing.get("frame") or {}).get("complete") and (src_host.get("frame") or {}).get("complete")):
                    fwd_hosts[cur] = src_host
            if src_uses:
                bucket = fwd_uses.setdefault(cur, {})
                for kind, items in src_uses.items():
                    bucket.setdefault(kind, []).extend(items)
            if src_inits or src_cands:
                inits, cands = fwd_inits.setdefault(cur, ([], []))
                inits.extend(src_inits)
                cands.extend(src_cands)
            cur = edges.get(cur)
    return fwd_hosts, fwd_uses, fwd_inits


def _merge_found_uses(*groups):
    merged = {}
    for group in groups:
        if not group:
            continue
        for kind, items in group.items():
            merged.setdefault(kind, []).extend(items)
    return merged


def _inactive_entry(fn: Dict[str, Any], cpg: Dict[str, Any]) -> Dict[str, Any]:
    """构建条件下不生效的汇编：单独列出构建条件，换配置后重新分析。"""
    return {
        "function_id": fn["id"],
        "symbol": fn.get("name", ""),
        "file": fn.get("file", ""),
        "line": fn.get("line", 0),
        "build_active": False,
        "reason": fn.get("inactive_reason") or "the assembly file is excluded by the build constraints of this analysis",
        "build_conditions": cpg.get("build_context") or {},
    }


def checked_brief_builder(cpg, project_root, *, extractor=None, build_go=None, work_dir=None):
    """在选择输出函数前统一核验全部源码，校验结果只用于同一张图和同一项目。"""
    tool_keys = {"extractor", "build_go", "project_go", "go_launcher"}
    if tool_keys.intersection(cpg) or tool_keys.intersection(cpg.get("build_context") or {}):
        raise ValueError("CPG cannot supply extractor or Go launcher options")
    source_checked = False
    if project_root is not None:
        source_checked = run.verify_replay_sources(project_root, cpg, extractor=extractor, build_go=build_go,
                                                   work_dir=work_dir)

    def build(graph, project, **kwargs):
        if graph is not cpg or project != project_root:
            raise ValueError("source verification belongs to a different CPG or project")
        return _build_briefs(graph, project, source_checked=source_checked, **kwargs)

    return build


def build_briefs(cpg: Dict[str, Any], project_root: Optional[Path], *, report=None, consume=False,
                 summary_only=False, extractor=None, build_go=None, scope: str = "all") -> Dict[str, Any]:
    """遍历 CPG 中所有生效的 amd64 函数生成包级与函数级分析摘要，未生效的汇编单列。"""
    builder = checked_brief_builder(cpg, project_root, extractor=extractor, build_go=build_go)
    return builder(cpg, project_root, report=report, consume=consume, summary_only=summary_only, scope=scope)


def _build_briefs(cpg, project_root, *, source_checked, report=None, consume=False, summary_only=False, scope="all"):
    if scope not in SCOPE_MODES:
        raise ValueError(f"unsupported scope mode: {scope!r}")
    if report is None:
        current = graph_for_analysis(cpg, consume=consume, syntax_nodes=not consume)
        if current is not None:
            from analysis_report import Report
            cpg = current
            report = Report(None, cpg, per_function=consume)
    hosts: List[Dict[str, Any]] = cpg.get("go_hosts", [])
    host_by_fn: Dict[str, Dict[str, Any]] = {}
    for host in hosts:
        for fid in host.get("assembly", []):
            host_by_fn[fid] = host
    # 仅有指纹、没有图边的输入仍可生成摘要。
    local_indexes = consume and report is not None and report.pending is not None
    flow = None
    if not local_indexes:
        flow = ValueFlow(cpg) if cpg.get("edges") is not None else ValueFlow({"edges": []})
    functions = cpg.get("functions", [])
    if summary_only and (report is None or not consume):
        raise ValueError("summary requires a report and an exclusive graph")
    active = {fn["id"] for fn in functions if fn.get("goarch") == "amd64" and fn.get("build_active") is not False}
    details = not summary_only or (report is not None and report.path is not None)
    host_uses = _index_host_uses(
        hosts, cpg.get("package_function_value_uses") or (), active, details=details,
        cross_calls=cpg.get("cross_package_calls") or (),
        cross_dispatches=cpg.get("cross_package_dispatches") or (),
        cross_value_uses=cpg.get("cross_package_value_uses") or (),
    )
    fwd_hosts, fwd_uses, fwd_inits = _collect_forwarded_scope_context(cpg, functions, active, host_by_fn, host_uses)
    if consume:
        # 原始边已分组或已进入索引，后续不再遍历包级边表。
        cpg.pop("nodes", None)
        cpg.pop("edges", None)
    references: Dict[str, Dict[str, Any]] = {}
    # 先按全部宿主找出同行多声明，再逐函数建摘要：参考键与输入处理顺序无关。
    same_line = _same_line_implementations(hosts)
    briefs: List[Dict[str, Any]] = []
    out_of_scope: List[Dict[str, Any]] = []
    hw_probes: List[Dict[str, Any]] = []
    inactive: List[Dict[str, Any]] = []
    if local_indexes:
        # 处理顺序保持不变，完成一项即可释放函数体。宿主调用关系已由包级图计算。
        pending = cpg.pop("functions")
        pending.reverse()
        functions = (pending.pop() for _ in range(len(pending)))
    for fn in functions:
        if fn.get("goarch") != "amd64":
            continue
        if fn.get("build_active") is False:
            inactive.append(_inactive_entry(fn, cpg))
            continue
        fid = fn["id"]
        host = host_by_fn.get(fid, {})
        found = host_uses.pop(fid, {})
        extra_inits, extra_cands = fwd_inits.get(fid, ([], []))
        direct_inits = host.get("var_init_calls") or []
        direct_cands = host.get("init_call_candidates") or []
        scope_call_status = _call_status(
            _merge_found_uses(found, fwd_uses.get(fid)),
            [*direct_inits, *extra_inits],
            [*direct_cands, *extra_cands],
        )
        scope_info = classify_function_scope(
            fn, host, scope_call_status, scope=scope, forwarded_host=fwd_hosts.get(fid),
        )
        if not scope_info["admitted"]:
            if report is not None:
                report.drop_function(fn)
            call_status = _call_status(found, direct_inits, direct_cands)
            skip_entry = {
                "function_id": fid,
                "symbol": fn.get("name", ""),
                "file": fn.get("file", ""),
                "line": fn.get("line", 0),
                "call_status": call_status,
                "scope_status": scope_info["status"],
                "reason": scope_info["reason"],
                "default_scope_status": scope_info["default_status"],
                "default_scope_reason": scope_info["default_reason"],
            }
            if scope_info["status"] == "hw-probe":
                hw_probes.append(skip_entry)
            else:
                out_of_scope.append(skip_entry)
            if not summary_only:
                briefs.append(build_skipped_brief(fn, host, found, scope_info))
            continue
        row = build_single_brief(
            fn, host, project_root,
            report.take_flow(fn) if local_indexes else flow, found, references,
            report, source_checked, same_line, include_slices=details,
        )
        row.update(
            scope_status=scope_info["status"],
            scope_reason=scope_info["reason"],
            default_scope_status=scope_info["default_status"],
            default_scope_reason=scope_info["default_reason"],
            skipped=False,
        )
        briefs.append(report.summary_entry(row) if summary_only else row)
        del row
    if summary_only:
        return report.summary(briefs, len(inactive), scope=scope, out_of_scope=out_of_scope, hw_probes=hw_probes)

    return {
        "schema_version": 7,
        "scope": scope,
        "function_count": len(briefs),
        "references": references,
        "inactive": inactive,
        "out_of_scope": out_of_scope,
        "hw_probes": hw_probes,
        "analysis": {
            "cpg_status": cpg.get("cpg_status"),
            "diagnostics": cpg.get("diagnostics") or [],
            "host_diagnostics": cpg.get("host_diagnostics") or [],
            "build_context": cpg.get("build_context") or {},
        },
        "briefs": briefs,
    }


_FACT_LABELS = (
    ("hash", "hash"), ("key_bits", "key"), ("accumulator_init", "init"), ("table_elem_bits", "table"), ("masks", "mask"),
    ("first_access", "first"), ("element_bits", "element"), ("compare", "compare"), ("result_use", "result"),
    ("lane_bits", "lane-bits"), ("width", "width"), ("length_shifts", "length-shift"), ("write_back", "write"), ("targets", "targets"), ("scan", "scan"), ("hit", "hit"),
    ("selection", "selection"), ("returned", "returned"), ("miss_return", "miss"), ("stream", "stream"), ("seed", "seed"),
    ("final", "final"), ("combine", "combine"), ("dispatch", "dispatch"), ("branch", "branch"),
)


def _describe_operation(operation: str, sites: List[Dict[str, Any]]) -> str:
    """把同一操作的全部站点渲染成一行：站点数、一致属性与差异属性，并给出可查询的站点 ID。"""
    def show(value: Any) -> str:
        if isinstance(value, list):
            return "[" + ", ".join(show(item) for item in value) + "]"
        if value is None:
            return "unknown"
        if value is True:
            return "true"
        if value is False:
            return "false"
        return str(value)

    def value(key: str) -> str:
        found = sorted({show(site[key]) for site in sites if key in site})
        return found[0] if len(found) == 1 else "[" + ", ".join(found) + "]"

    details = [f"{label}={value(key)}" for key, label in _FACT_LABELS if any(key in site for site in sites)]
    extra = sorted({f"{key} unknown" for site in sites for key in ("bit_order", "residual_bits", "bound") if site.get(key) == "unknown"})
    site_list = ", ".join(f"`{site['site_id']}`" for site in sites[:4])
    more = f" (+{len(sites) - 4} more)" if len(sites) > 4 else ""
    return "- **Operation** `{0}` sites={1}: {2}{3} | sites: {4}{5}".format(
        operation, len(sites), ", ".join(details) or "-", f" | unchecked: {', '.join(extra)}" if extra else "", site_list, more,
    )


def render_context(doc: Dict[str, Any]) -> List[str]:
    """列出构建状态、来源诊断、未生效的汇编和 Go 引用范围。"""
    analysis = doc.get("analysis") or {}
    lines = [f"- Analysis status: `{analysis.get('cpg_status')}`"
             + (f", scope: `{doc['scope']}`" if doc.get("scope") else "")]
    for key in ("diagnostics", "host_diagnostics"):
        entries = analysis.get(key) or []
        if entries:
            lines.append(f"- {key} ({len(entries)})")
            lines.extend("  - " + json.dumps(item, ensure_ascii=False)[:240] for item in entries[:4])
    lines.append("")
    inactive = doc.get("inactive") or []
    if inactive:
        lines.append(f"- **Inactive assembly** ({len(inactive)}): excluded from this build; re-analyze under other build conditions")
        for item in inactive[:8]:
            lines.append(f"  - `{item['function_id']}` ({item['file']}) {item['reason']}")
        lines.append("")
    for key, title in (("hw_probes", "HW probes"), ("out_of_scope", "Out of scope")):
        entries = doc.get(key) or []
        if entries:
            lines.append(f"- **{title}** ({len(entries)})")
            for item in entries[:8]:
                lines.append(f"  - `{item['function_id']}` (`{item.get('reason', '')}`, call={item.get('call_status', '')})")
            lines.append("")
    if doc.get("references"):
        lines.append("## Go References (read the file range only when a region needs it)")
        for key, reference in sorted(doc["references"].items()):
            receiver = f"{reference['receiver']}. " if reference.get("receiver") else ""
            lines.append(f"- `{reference['file']}:{reference['lines'][0]}-{reference['lines'][1]}` `{receiver}{reference['func']}`")
        lines.append("")
    return lines


def render_evidence(b: Dict[str, Any], additional_sites=()) -> List[str]:
    """列出可观察的写入、操作证据、未决指令和可查询区域。"""
    lines = []
    sinks = b["sinks"]
    for store in sinks.get("abi_returns", []):
        if origin := store.get("symbol_address"):
            symbol = origin["symbol"]
            lines.append(f"- **Symbol address**: `{symbol['name']}` ({symbol.get('linkage', '?')}, "
                         f"package={symbol.get('package') or '?'}, SB offset={origin['offset']}) "
                         f"`{origin['instruction']}` to `{store['instruction']}`. Verify target and ABI.")
    observable = b["observable"]
    lines.append(
        f"- **Observable writes**: ABI returns={sinks['abi_return_count']} state writes={sinks['state_write_count']} "
        f"through params {sinks['state_write_params']} unattributed={sinks['unattributed_state_writes']} | "
        f"exits returning all results={observable['all_exits_return']}"
    )
    grouped: Dict[str, List[Dict[str, Any]]] = {}
    for fact in (*b["operations"], *additional_sites):
        grouped.setdefault(fact["operation"], []).append(fact)
    for operation in sorted(grouped):
        lines.append(_describe_operation(operation, grouped[operation]))
    if b["gaps"]["count"]:
        where = ", ".join(f"{item['at']} {item['reason']}" for item in b["gaps"]["items"][:3])
        lines.append(f"- **Analysis gaps** ({b['gaps']['count']}): {where}. Conclusions that depend on these instructions are unverified")
    shown = [region for region in b["regions"] if region["operations"] or region["state_writes"] or region["abi_returns"] or region["gaps"]]
    if shown:
        lines.append(f"- **Key regions** ({len(shown[:KEY_REGION_LIMIT])} of {b['region_count']} loops; {len(b['queryable'])} queryable items):")
        for region in shown[:KEY_REGION_LIMIT]:
            lines.append(
                f"  - `{region['region_id']}` blocks={region['block_count']} insns={region['instruction_count']} nested={region['nested']} "
                f"exits={[(e['from'], e['kind']) for e in region['exits']][:4]} carried={region['loop_carried'][:8]} "
                f"ops={region['operations']} state-writes={region['state_writes']} abi-returns={region['abi_returns']} gaps={region['gaps']}"
            )
    return lines


def render_baseline(b: Dict[str, Any]) -> str:
    """标明参考实现的定位依据，避免把旧图当成已复核的当前源码。"""
    fallback = b.get("pure_go_fallback")
    status = b.get("fallback_status") or {}
    if not fallback:
        return f"- **Entry baseline** (`pure_go_fallback`): none ({', '.join(status.get('reasons') or ['unknown'])})"
    origin = "source checked" if status.get("source_checked") else "graph evidence only, source not rechecked"
    return (f"- **Entry baseline** (`pure_go_fallback`): `{fallback['func']}` "
            f"`{fallback['file']}:{fallback['lines'][0]}-{fallback['lines'][1]}` "
            f"signature={fallback.get('signature_verdict', 'unverified')}, {origin}. Locating it only shows that a Go "
            "counterpart can be built for a differential; independence and output equivalence still need tests")


def render_markdown(doc: Dict[str, Any]) -> str:
    """输出源端分析摘要。完整指纹、宿主关系和逐条诊断保留在 JSON。"""
    lines = [f"# Plan 9 Function Briefs ({doc['function_count']} amd64 function(s))", *render_context(doc)]
    for b in doc["briefs"]:
        fp, host = b["fingerprints"], b["go_host"]
        lines.append(f"## `{b['symbol']}` ({b['file']}:{b['line']})")
        lines.append(f"- Function ID `{b['function_id']}`")
        lines.append(f"- Go signature `{host['signature'] or 'undeclared'}`, call status `{b['call_status']}`"
                     + (f", scope `{b['scope_status']}` (`{b.get('scope_reason', '')}`)" if b.get("scope_status") else ""))
        lines.append(f"- ISA `{', '.join(fp['isa_tags'])}`, {fp['instruction_count']} instructions, "
                     f"{fp['natural_loop_count']} loops, memory `{fp['memory_pattern']}`")
        if b.get("skipped"):
            lines.append(f"- Skipped heavy analysis (`{b.get('skip_reason', '')}`)")
            lines.append("")
            continue
        lines.append(render_baseline(b))
        if any(c.get("cross_package") for c in b.get("callers") or ()) or any(d.get("cross_package") for d in b.get("dispatch") or ()):
            cross = [f"{c.get('package', '')}.{c.get('function', '')} ({c.get('file', '')}:{c.get('line', 0)})"
                     for c in (*b.get("callers", ()), *b.get("dispatch", ())) if c.get("cross_package")]
            lines.append("- Cross-package callers: " + ", ".join(cross[:6]))
        if b.get("pattern_kinds"):
            lines.append("- Patterns " + ", ".join(b["pattern_kinds"]))
        if b.get("static_analysis"):
            info = b["static_analysis"]
            lines.append(f"- Details `{info['directory']}/summary.json` ({info['status']}, gaps={info['gaps']})")
            if info.get("lifted"):
                lines.append(f"- Behavior view `{info['directory']}/{info['lifted']}`")
        if b.get("gc_pointer_writes"):
            lines.append(f"- Direct Go pointer field writes ({len(b['gc_pointer_writes'])})")
        lines.extend(render_evidence(b))
        lines.append("")
    return "\n".join(lines)


class QueryError(ValueError):
    """区域查询无法唯一解析或对象不存在；`kind` 是结构化的错误类型，其余字段给出可选项。"""

    def __init__(self, kind: str, message: str, **detail: Any) -> None:
        super().__init__(message)
        self.kind = kind
        self.detail = detail

    def document(self) -> Dict[str, Any]:
        return {"error": {"type": self.kind, "message": str(self), "next": "re-run with one of the listed ids", **self.detail}}


def _resolve_function(cpg: Dict[str, Any], name: str) -> Dict[str, Any]:
    """按完整 ID 或名称定位函数；名称重名时拒绝并列出全部完整 ID。"""
    functions = cpg.get("functions", [])
    exact = [item for item in functions if item.get("id") == name]
    if len(exact) == 1:
        return exact[0]
    matches = [item for item in functions if name in (item.get("name"), str(item.get("name")).lstrip("·"))]
    if not matches:
        raise QueryError("function-not-found", f"function not found: {name}", functions=len(functions))
    if len(matches) > 1:
        raise QueryError(
            "ambiguous-function", f"{len(matches)} functions are named `{name}`; use the full function id",
            candidates=sorted(item["id"] for item in matches),
        )
    return matches[0]


def _macro_lookup(fn: Dict[str, Any]) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """函数的宏调用与模板索引；无宏输入返回两个空表。"""
    return ({call["id"]: call for call in fn.get("macro_calls") or ()},
            {item["id"]: item for item in fn.get("macro_templates") or ()})


def _macro_origin(macro: Tuple[Dict[str, Any], Dict[str, Any]], ins: Dict[str, Any]) -> Dict[str, Any]:
    """一条指令的宏来源回查位置：所属调用、模板定义版本与调用位置。

    调用记录缺失时显式标 `origin_missing`，不把带 `macro_id` 的指令静默当作普通指令。
    """
    calls, templates = macro
    call = calls.get(ins["macro_id"])
    template = templates.get(call.get("template")) if call else None
    origin: Dict[str, Any] = {"call": ins["macro_id"], "origin_missing": call is None}
    if template:
        origin["template"] = {"name": template.get("name", ""), "file": template.get("file", ""),
                              "line": template.get("line", 0), "version": template.get("version")}
    if call:
        origin["site"] = {"file": call.get("file", ""), "line": call.get("line", 0),
                          "instance": call.get("instance", 0), "attribution": call.get("attribution", "")}
    return origin


def _slice_members(ff: plan9_regions.FunctionFlow, site: Dict[str, Any], region: str):
    """切片的完整成员与完整消费者，按摘要展示的截断核对。

    摘要里的 `slice` 只保存前 24 条指令和前 12 个消费者；这里按 `plan9_regions.slice_extent` 的同一定义从原始
    数据重算，并核对已保存的列表确实是完整集合的前缀；对不上时报告不一致，不返回残缺的集合。
    """
    extent = plan9_regions.slice_extent(ff, site)
    saved = site["slice"]["instructions"]
    ordered = [ident for ident in extent["instructions"] if ident in ff.position]
    if [ff.short(ident) for ident in ordered[:len(saved)]] != saved or extent["blocks"] != sorted(site["slice"]["blocks"]):
        raise QueryError(
            "slice-inconsistent", f"slice {site['site_id']} no longer matches the membership saved in the brief",
            region=region, saved=len(saved), recomputed=len(ordered),
        )
    truncation = {
        "instructions": len(ordered), "instructions_saved": len(saved),
        "consumers": len(extent["consumers"]), "consumers_saved": len(site["slice"]["consumers"]),
        "truncated": len(ordered) > len(saved) or len(extent["consumers"]) > len(site["slice"]["consumers"]),
    }
    return ordered, [ff.short(ident) for ident in extent["consumers"]], truncation, extent["source"]


def _rebuild_for_query(cpg: Dict[str, Any], *, consume=False) -> Tuple[Dict[str, Any], ValueFlow]:
    """整批查询共用同一次图重建和依赖索引。保留对编码和调用关系的全图核对。"""
    current = graph_for_analysis(cpg, consume=consume, syntax_nodes=False)
    if current is not None:
        cpg = current
    return cpg, ValueFlow(cpg) if cpg.get("edges") is not None else ValueFlow({"edges": []})


def region_reader(cpg: Dict[str, Any], *, consume=False):
    """多次查询不同函数时只重建一次图。"""
    current, flow = _rebuild_for_query(cpg, consume=consume)

    def read(name, region):
        return _query_regions(current, flow, name, [] if region is None else [region])[0]

    return read


def query_region_document(cpg: Dict[str, Any], name: str, region: Optional[str]) -> Dict[str, Any]:
    return region_reader(cpg)(name, region)


def _query_regions(cpg: Dict[str, Any], flow: ValueFlow, name: str, regions: List[str]) -> List[Dict[str, Any]]:
    """同一函数只解析和分析一次。未指定区域时返回查询目录。"""
    fn = _resolve_function(cpg, name)
    host = next((item for item in cpg.get("go_hosts", []) if fn["id"] in (item.get("assembly") or [])), {})
    analysis = plan9_regions.analyze(fn, flow, host.get("frame"))
    if fn.get("build_active") is False:
        raise QueryError(
            "inactive-function", f"function is excluded by the build constraints of this analysis: {fn['id']}",
            build_conditions=cpg.get("build_context") or {},
        )
    document: Dict[str, Any] = {
        "function": fn["id"],
        "host": {"file": host.get("file", ""), "line": host.get("line", 0), "signature": host.get("signature", "")},
        "loops": [region["region_id"] for region in _key_regions(analysis["regions"], fn["id"])[0]],
        "sites": [fact["site_id"] for fact in analysis["facts"]],
    }
    if not regions:
        document["next"] = "pass --region with one loop id or `slice-<site id>`"
        return [document]
    ff = plan9_regions.FunctionFlow(fn, flow)
    macro = _macro_lookup(fn)
    return [_region_document(document.copy(), analysis, ff, macro, region) for region in regions]


def _region_document(document, analysis, ff, macro, region: str) -> Dict[str, Any]:
    """列出区域指令、到达定义、消费者和出口。未知或重名的区域须报错。"""
    if region.startswith("slice-"):
        wanted = region[len("slice-"):]
        site = plan9_regions.select_site(analysis["facts"], wanted)
        if site is None:
            named = [fact for fact in analysis["facts"] if wanted in (fact["site_id"], fact["operation"])]
            if not named:
                raise QueryError("region-not-found", f"region not found: {region}", region=region, available=document["sites"])
            # 一个操作名对应多个站点时不合并各站点，列出全部精确站点 ID 供下次查询选择。
            raise QueryError(
                "ambiguous-site", f"{len(named)} slices are named `{wanted}`; pass one precise site id as the region",
                region=region, candidates=sorted(fact["site_id"] for fact in named),
            )
        sites = [site]
    elif region == "body":
        record = None
    else:
        record = next((item for item in analysis["regions"] if item["id"].rsplit("/", 1)[-1] == region), None)
        if record is None:
            raise QueryError("region-not-found", f"region not found: {region}", region=region, available=document["loops"] + ["body"])
    if not ff.code:
        raise QueryError("empty-region", f"region has no reachable instructions: {region}", region=region)
    document["region"] = region
    sections = []
    for site in sites if region.startswith("slice-") else [None]:
        if site:
            inside, consumers, truncation, slice_source = _slice_members(ff, site, region)
            members = set(site["slice"]["blocks"])
        elif record is not None:
            inside = {ident for ident in record["instruction_ids"] if ident in ff.position}
            members = set(record["blocks"])
        else:
            inside, members = set(ff.order), set(ff.reachable)
        outside = {}
        rows = []
        complete = []
        for ident in sorted(inside, key=ff.position.get):
            ins = ff.code[ident]
            defined = ", ".join(
                f"{value}<={'/'.join(ff.short(d) for d in ff.defs(ident, value)[:3]) or 'entry'}"
                for value in ins["reads"] if ff.is_register(value)
            )
            used = ", ".join(f"{value}=>{'/'.join(ff.short(u) for u in ff.uses(ident, value)[:3])}" for value in ins["writes"] if ff.is_register(value))
            for value in ins["reads"]:
                if not ff.is_register(value):
                    continue
                for definition in ff.defs(ident, value):
                    if definition not in inside:
                        outside.setdefault(definition, set()).add(ff.short(ident))
            gap = f"  ! {', '.join(ins['gaps'])} [CPG]" if ins["gaps"] else ""
            rows.append(f"{ff.short(ident):10s} L{ins['line']:<5d} {ins['text'][:44]:44s} {defined[:90]:90s} {used[:70]}{gap}")
            # 上面的行只是局部证据：每个值最多列 3 个定义和使用，文本截到 44 字符。切片的完整集合在 `flow`。
            if site:
                complete.append({
                    "instruction": ff.short(ident), "line": ins["line"], "column": ins.get("column", 0), "text": ins["text"],
                    **({"source_file": ins["source_file"]} if ins.get("source_file") else {}),
                    **({"macro": _macro_origin(macro, ins)} if ins.get("macro_id") else {}),
                    "reads": {value: [ff.short(d) for d in ff.defs(ident, value)] for value in ins["reads"]},
                    "writes": {value: [ff.short(u) for u in ff.uses(ident, value)] for value in ins["writes"]},
                })
        evidence = site["evidence"] if site else sorted({
            evidence for fact in analysis["facts"] for evidence in fact["evidence"]
            if ff.block_of.get(ff.long(fact["anchor"])) in members
        })
        section = {"site": site["site_id"] if site else None, "members": sorted(members), "evidence": evidence, "rows": rows,
                   "outside": {ff.short(d): sorted(uses) for d, uses in outside.items()}}
        if site:
            # 切片查询返回完整集合：全部成员与消费者、行级来源回查，以及摘要截断的核对结果。
            section.update(consumers=consumers, truncation=truncation, source=slice_source, flow=complete)
        elif record is not None:
            section.update(exits=[f"{item['from']}:{item['kind']}" for item in record["exits"]],
                           exit_conditions=record["exit_conditions"], loop_carried=record["loop_carried"], header=record["header"])
        else:
            section.update(exits=[exit_["instruction"] for exit_ in analysis["exits"]["exits"]], exit_conditions=[], loop_carried=[], header="body")
        sections.append(section)
    document["sections"] = sections
    return document


def render_query(document: Dict[str, Any]) -> str:
    """把一次区域查询结果渲染成文本。"""
    lines = [f"function {document['function']}",
             f"host {document['host']['file']}:{document['host']['line']} signature {document['host']['signature']}"]
    if "region" not in document:
        lines.append("loops: " + ", ".join(document["loops"] + ["body"]))
        lines.append("slices: " + ", ".join(f"slice-{site}" for site in document["sites"]))
        lines.append(document["next"])
        return "\n".join(lines)
    for section in document["sections"]:
        if section["site"]:
            lines.append(f"region {document['region']} site={section['site']} blocks={section['members']}")
        else:
            lines.append(
                f"region {document['region']} header={section['header']} direct-blocks={len(section['members'])} "
                f"exits={section['exits']} exit-conditions={section['exit_conditions']}"
            )
            lines.append(f"loop-carried={section['loop_carried']}")
        lines.append("evidence " + " ".join(section["evidence"]))
        if "consumers" in section:
            # 完整的消费者；摘要里保存的切片只保留前 12 个。
            lines.append("consumers " + " ".join(section["consumers"]))
            cut = section["truncation"]
            if cut["truncated"]:
                lines.append(f"slice was cut for display: {cut['instructions_saved']} of {cut['instructions']} instructions, "
                             f"{cut['consumers_saved']} of {cut['consumers']} consumers; this query lists the complete sets")
        lines.append(f"{'instruction':10s} {'line':6s} {'text':44s} {'definitions of reads':44s} {'uses of writes'}")
        lines.extend(section["rows"])
        # 区域外的定义指令：可顺着前驱追到区外，标明它所在的块与被本区哪些指令读取。
        for definition, uses in sorted(section["outside"].items(), key=lambda item: [int(part[1:]) for part in item[0].split("/")]):
            block = definition.split("/")[0]
            lines.append(f"outside {definition} in {block} read by {','.join(uses)}")
        if "flow" in section:
            lines.append("rows are local evidence: at most 3 definitions and uses per value, text cut to 44 characters; "
                         "the JSON `flow` holds the complete sets with source line, raw text and macro origin per instruction")
    return "\n".join(lines)


def query_region(cpg: Dict[str, Any], name: str, region: Optional[str]) -> str:
    """按函数名或 ID（加可选区域 ID）列出指令、每条指令的前驱定义与后继使用，以及区域出口和宿主位置。"""
    return render_query(query_region_document(cpg, name, region))


def main() -> int:
    """命令行入口：读取 cpg.json 并写出函数摘要 JSON 或 Markdown，或按函数与区域查询指令明细。"""
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--cpg", required=True, type=Path, help="Path to plan9-cfg cpg.json")
    ap.add_argument("--project-root", type=Path, help="Project root (used to read Go reference snippets)")
    ap.add_argument("--output-json", type=Path, help="Write compact JSON briefs here")
    ap.add_argument("--output-md", type=Path, help="Write concise Markdown briefs here")
    ap.add_argument("--analysis-dir", type=Path, help="输出逐函数计算语义、模式证据和缺口")
    ap.add_argument("--function", help="Query one function by name or ID instead of building briefs")
    ap.add_argument("--region", action="append", help="A loop id, `body` or `slice-<site id>` to list instructions, complete consumers and "
                        "source look-back (an operation name with several sites is refused with the candidate ids; requires --function; "
                        "repeat the flag to query several regions of the same function, returned in input order)")
    ap.add_argument("--json", action="store_true", help="Print a query result or diagnostic as JSON. Multiple regions return an ordered array on success.")
    ap.add_argument("--scope", choices=SCOPE_MODES, default="all", help="Function admission scope mode")
    args = ap.parse_args()

    cpg = json.loads(args.cpg.read_text(encoding="utf-8"))
    if args.analysis_dir and args.function:
        ap.error("--analysis-dir requires a package summary; use analyze.py for single-function export")
    if args.function:
        try:
            current, flow = _rebuild_for_query(cpg, consume=True)
            documents = _query_regions(current, flow, args.function, args.region or [])
        except QueryError as exc:
            if args.json:
                sys.stdout.write(json.dumps(exc.document(), ensure_ascii=False, indent=2) + "\n")
            else:
                sys.stderr.write(f"{ap.prog}: {exc}\n" + "".join(
                    f"  {key}: {value}\n" for key, value in exc.detail.items()
                ))
            return 1
        if args.json:
            if len(documents) == 1:
                output = json.dumps(documents[0], ensure_ascii=False, indent=2)
            else:
                output = json.dumps(documents, ensure_ascii=False, separators=(",", ":"))
            sys.stdout.write(output + "\n")
        else:
            sys.stdout.write("\n\n".join(render_query(document) for document in documents) + "\n")
        return 0
    if args.region:
        ap.error("--region requires --function")
    project = args.project_root.resolve() if args.project_root else None
    try:
        if args.analysis_dir:
            from analysis_report import export
            current = graph_for_analysis(cpg, consume=True, syntax_nodes=False)
            if current is None:
                raise ValueError("expected a plan9-cfg cpg.json with typed instructions and graph edges")
            doc, _ = export(current, project, args.analysis_dir, build_briefs, consume=True, scope=args.scope)
        else:
            doc = build_briefs(cpg, project, consume=True, scope=args.scope)
    except (ValueError, KeyError, OSError, TypeError) as exc:
        ap.exit(1, f"{ap.prog}: {exc}\n")

    json_text = json.dumps(doc, ensure_ascii=False, indent=2) + "\n"
    if args.output_json:
        args.output_json.parent.mkdir(parents=True, exist_ok=True)
        args.output_json.write_text(json_text, encoding="utf-8")
    elif not args.output_md:
        sys.stdout.write(json_text)

    if args.output_md:
        args.output_md.parent.mkdir(parents=True, exist_ok=True)
        args.output_md.write_text(render_markdown(doc), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
