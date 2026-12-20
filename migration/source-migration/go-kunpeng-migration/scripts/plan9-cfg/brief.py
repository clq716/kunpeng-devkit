#!/usr/bin/env python3
"""从 plan9-cfg 的 CPG 输出生成紧凑高信号的函数摘要（Function Briefs）。

为每个 amd64 Plan 9 汇编函数汇总宿主声明、纯 Go 回退实现、GC 指针写告警、
指令/循环/魔数指纹，并调用三库注册表 `asset_registry.py` 给出迁移路线与候选档位。
纯标准库，Python 3.9+。
"""

from __future__ import annotations

import argparse
from functools import lru_cache
import json
from pathlib import Path
import re
import sys
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

try:
    from upstream_c_sniff import UpstreamScan
except ImportError:
    UpstreamScan = None

from asset_registry import (  # noqa: E402
    ADDRESS_REVIEW, PLATFORM_REVIEW, REVIEW_ROUTES,
    annotate_variant_families, collect_magic_constants, compare_go_signatures, finalize_variant_routes,
    fn_info_from_brief_row, load_registry, match_function, weak_hint, weak_hint_kind,
)
from cpg import dispatch_targets, graph_for_analysis  # noqa: E402
import run  # noqa: E402
from plan9_calls import external_jump_targets, go_jump_target  # noqa: E402
from plan9_flow import ValueFlow  # noqa: E402
import plan9_regions  # noqa: E402
from plan9_isa import integer_immediate, literal_immediate  # noqa: E402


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


_SIGNALS_PATH = Path(__file__).resolve().parents[2] / "assets/plan9-analysis/recognition/signals.json"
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


def determine_refactor_strategy(
    total_insns: int,
    idiom_list: List[str],
    isa_tags: List[str],
    routes: List[str],
    has_indirect_jump: bool,
    natural_loop_count: int,
) -> str:
    """结合指令信号与已命中调优手册决定 ARM64 整体重构策略。"""
    idioms = set(idiom_list)
    signal_set = idioms | set(isa_tags)
    is_serial = any(p in r for r in routes for p in ("huffman-bitstream-decode", "multi-state-entropy-sequence"))
    if is_serial and not (idioms & {"mask_extract", "bit_compress_pext", "vec_var_shift"}):
        return "serial-keep-scalar"
    if idioms & {"carryless_mul", "aes_sha_crypto"} or "CRC32" in signal_set or "AES_CRYPTO" in signal_set:
        return "multi-stream-interleave"
    if idioms & {
        "mask_extract", "byte_shuffle_lut", "bit_compress_pext",
        "byte_compare_scan", "wide_mul_acc", "endian_bswap", "gather_scatter",
        "vec_var_shift", "fp_vec_arith", "bitwise_vec_logic",
    }:
        return "direct-simd-port"
    if natural_loop_count >= 1 and ("bulk_zero_copy" in idioms or has_indirect_jump or total_insns >= 80):
        return "stage-decouple"
    return "scalar-or-eval"


def _record_magic_value(val: int, magic_table: Dict[int, str], found: Dict[int, str]) -> None:
    """按 64 位和低 32 位无符号值在魔数表中检索并登记命中项。"""
    uval = val & 0xFFFFFFFFFFFFFFFF
    u32 = val & 0xFFFFFFFF
    if uval in magic_table:
        found[uval] = magic_table[uval]
    elif u32 in magic_table:
        found[u32] = magic_table[u32]


def extract_magic_constants(instructions: List[Dict[str, Any]], magic_table: Dict[int, str]) -> List[Dict[str, Any]]:
    """从指令操作数与立即数字面量中匹配资产库已知算法魔数（如 CRC/SHA/xxHash 常量）。"""
    found: Dict[int, str] = {}
    for ins in instructions:
        operands = ins.get("operands")
        values = map(integer_immediate, operands) if operands else map(literal_immediate, ins.get("args", []))
        for val in values:
            if val is not None:
                _record_magic_value(val, magic_table, found)
    return [{"value": hex(k), "meaning": v} for k, v in sorted(found.items())]


def _file_sources(project_root: Optional[Path]):
    """单轮按汇编文件记住结果，同目录多文件共享项目与目录扫描。"""
    if project_root is None or UpstreamScan is None:
        return None
    scan = UpstreamScan(project_root)

    @lru_cache(maxsize=None)
    def source(asm_rel):
        try:
            return scan.sniff(asm_rel)
        except (OSError, ValueError):
            return {"found": False}

    return source


def _resolve_upstream_c(fn, go_name, source) -> Optional[Dict[str, Any]]:
    """只用精确符号匹配或唯一显式引用。"""
    asm_rel = fn.get("file")
    if not asm_rel or source is None:
        return None
    sniff = source(asm_rel)
    sym_matches = sniff.get("symbol_matches") or {}
    sym_matches_clean = {k.lstrip("·"): v for k, v in sym_matches.items()}
    raw_sym = fn.get("name", "")
    matched = (
        sym_matches.get(raw_sym)
        or sym_matches_clean.get(raw_sym.lstrip("·"))
        or sym_matches_clean.get(go_name.lstrip("·"))
    )
    if matched:
        return {**matched, "generator_tool": sniff.get("generator_tool", "")}
    if sniff.get("found"):
        explicit_cands = [c for c in (sniff.get("candidates") or []) if c.get("explicit_ref")]
        if len(explicit_cands) == 1:
            c0 = explicit_cands[0]
            return {
                "file": c0.get("file", ""),
                "func": "",
                "line": 1,
                "kind": c0.get("kind", "portable-c"),
                "confidence": "low",
                "generator_tool": sniff.get("generator_tool", ""),
                "evidence": sniff.get("evidence") or [],
            }
    return None


SNIPPET_LINES = 60
KEY_REGION_LIMIT = 12
CANDIDATE_LIMIT = 10


def _fingerprint_function(fn: Dict[str, Any], magic_table: Dict[int, str], frame: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """提取单个 amd64 汇编函数的 ISA、访存模式、循环控制、GC 指针写、魔数、SIMD 惯用法与外跳目标特征。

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
            if addr.get("index") or addr.get("scale", 1) > 1:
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
        "magic": extract_magic_constants(insns, magic_table),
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


def _index_host_uses(hosts, package_value_uses, active, *, details=True):
    """每个活动入口按调用类别记录引用。纯摘要只需要类别是否存在。"""
    index = {}

    def add(target, kind, host, record):
        if target in active:
            records = index.setdefault(target, {}).setdefault(kind, [])
            if details:
                records.append((host, record))

    for host in hosts:
        for call in host.get("calls") or ():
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
    return index


def _host_uses(found):
    """按宿主顺序构造调用与函数值使用记录，包级使用排在最后。"""
    out: Dict[str, List[Dict[str, Any]]] = {"callers": [], "dispatch": [], "value_uses": [], "unknown_calls": []}
    for host, call in found.get("callers") or ():
        baseline = host.get("baseline_counterpart") or {}
        out["callers"].append({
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
        })
    for host, call in found.get("dispatch") or ():
        baseline = host.get("baseline_counterpart") or {}
        out["dispatch"].append({
            "function": host["name"], "file": host["file"], "line": call["line"], "variable": call["variable"],
            "guards": _caller_guards(call), "continuation_calls": call.get("continuation_calls") or [],
            "baseline_file": baseline.get("file", ""),
        })
    for host, use in found.get("value_uses") or ():
        out["value_uses"].append({
            "file": use.get("file", "") if host is None else host["file"],
            "function": "" if host is None else host["name"], "line": use["line"], "use": use["use"],
            "variable": use.get("variable", ""), "text": use["text"][:120],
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
    """按摘要的调用状态优先级归纳调用路径：直调、包级 init 调用、函数值分发与纯函数值使用依次判定。"""
    if "callers" in found:
        return "direct"
    if init_calls:
        return "package-init-call"
    if init_candidates:
        return "package-init-call-candidate"
    if "dispatch" in found:
        return "function-value-dispatch"
    if "value_uses" in found:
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
            "write_params": sorted({str(item["through_param"]) for item in region["sinks"]["state_writes"] if item["through_param"]}),
            "gaps": len(region["gaps"]),
            "source": region["source"],
        })
    out.sort(key=lambda region: (-len(set(region["operations"])), -region["state_writes"], region["block_count"]))
    return out, len(regions)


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


def _match_and_strategize(fn_info: Dict[str, Any], registry: Dict[str, Any]) -> Tuple[Dict[str, Any], List[str], str]:
    """用摘要行构造的匹配输入执行三库资产召回与适用性判断，并推导推荐重构策略与目标档位列表。"""
    match_res = match_function(fn_info, registry)
    routes = match_res["suggested_routes"]
    tiers = match_res["recommended_tiers"]
    if match_res["migration_route"] in REVIEW_ROUTES:
        return match_res, tiers, match_res["migration_route"]
    strategy = determine_refactor_strategy(
        total_insns=fn_info["instruction_count"],
        idiom_list=fn_info["amd64_signals"],
        isa_tags=fn_info["isa_tags"],
        routes=routes,
        has_indirect_jump=fn_info["has_indirect_jump"],
        natural_loop_count=fn_info["natural_loop_count"],
    )
    if strategy == "direct-simd-port" and not match_res["matched_standard_kernel"]:
        if "scalar" not in tiers:
            tiers = ["scalar", *tiers]
        for needed in ("neon", "sve"):
            if needed not in tiers and not any("huffman" in r or "multi-state-entropy" in r for r in routes):
                tiers.append(needed)
    return match_res, tiers, strategy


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
    "assembly and output equivalence still need tests. Go code is reading material and a test oracle, never the "
    "ARM64 deliverable."
)


def _reference_roles(relations: List[str]) -> List[str]:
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
            "roles": _reference_roles(reference["relation"]), "via": sorted(set(reference["via"])),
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


def _build_single_brief(
    fn: Dict[str, Any],
    host: Dict[str, Any],
    magic_table: Dict[int, str],
    registry: Dict[str, Any],
    project_root: Optional[Path],
    sniff: Optional[Callable[[str], Dict[str, Any]]],
    flow: ValueFlow,
    found_uses: Dict[str, List[Any]],
    references: Dict[str, Dict[str, Any]],
    report=None,
    source_checked: bool = False,
    same_line: Set[Tuple[str, int]] = frozenset(),
    *, include_slices: bool = True,
) -> Dict[str, Any]:
    """为单个 amd64 汇编函数汇总指纹、站点级操作事实、可观察写入、出口返回、关键区域与三库候选适用性。

    仅输出摘要时省略宿主调用明细和展示用切片，仍计算所有站点、证据、调用状态和匹配结果。
    """
    fp = _fingerprint_function(fn, magic_table, host.get("frame"))
    go_name = host.get("name") or fn.get("name", "").lstrip("·")
    sig = host.get("signature", "")
    upstream_c_source = _resolve_upstream_c(fn, go_name, sniff)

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
    state_params = sorted({str(item["through_param"]) for item in sinks["state_writes"] if item["through_param"]})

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
            **({"file_directives": host["file_directives"]} if "file_directives" in host else {}),
        },
        "go_references": go_references,
        # 入口基线只在同包同名实现唯一、基线构建排除原入口且签名兼容时填充；留空原因见 fallback_status。
        "pure_go_fallback": fallback,
        "fallback_status": fallback_status,
        "other_build_implementations": other_build,
        "reference_gaps": host.get("reference_gaps") or [],
        "upstream_c_source": upstream_c_source,
        "callers": uses["callers"],
        "dispatch": uses["dispatch"],
        "var_init_calls": init_calls,
        "init_call_candidates": init_candidates,
        "call_status": call_status,
        "function_value_uses": uses["value_uses"],
        "unknown_calls": uses["unknown_calls"],
        "gc_pointer_writes": fp["gc_writes"],
        "fingerprints": {
            "isa_tags": fp["isa_tags"],
            "opcodes": fp["opcodes"],
            "has_lock_or_barrier": "ATOMIC_LOCK" in fp["isa_tags"],
            "magic_constants": fp["magic"],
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
        "gaps": {
            "count": len(gaps),
            "items": [
                {"at": gap.get("instruction", gap.get("block")), "reason": gap.get("reason")}
                for gap in gaps[:6]
            ],
        },
        "sinks": {
            # 完整列表留给计划校验逐个写点核对覆盖；Markdown 只显示数量。
            "abi_returns": sinks["abi_returns"],
            "abi_return_count": len(sinks["abi_returns"]),
            "state_writes": sinks["state_writes"],
            "state_write_count": len(sinks["state_writes"]),
            "state_write_params": state_params,
            "unattributed_state_writes": sum(1 for item in sinks["state_writes"] if not plan9_regions.has_write_origin(item)),
            "stack_write_count": len(sinks.get("stack_writes") or []),
            "indexed_access_count": len(sinks["indexed_accesses"]),
            # 跨槽越界的写回指令逐条保留，供缺口分类与计划校验核对。
            "slot_overflows": sinks.get("slot_overflows") or [],
        },
        "observable": {
            **analysis["exits"],
            "state_write_count": len(sinks["state_writes"]),
            "gap_count": len(gaps) + sum(len(region["gaps"]) for region in analysis["regions"]),
        },
    }
    if fn.get("source_file"):
        row["source_file"] = fn["source_file"]
    if report is not None:
        detail = report.analyze(fn, host, row, flow, registry)
    else:
        # 旧接口接受只有指纹的输入。可显示线索，但缺边或缺 AST 时不能绑定。
        row["observable"]["analysis_gap_count"] = 1
        for site in facts:
            site["certainty"] = "unknown"
    match_res, tiers, strategy = _match_and_strategize(fn_info_from_brief_row(row), registry)
    row.update({
        "suggested_routes": match_res["suggested_routes"],
        "recommended_tiers": tiers,
        "simd_profile": {
            "amd64_vec_insns": fp["vec_insns"],
            "amd64_vec_ratio": round(fp["vec_insns"] / max(1, fp["total_insns"]), 3),
            "amd64_idioms": fp["amd64_idioms"],
            "refactor_strategy": strategy,
        },
        "matched_operator": match_res["matched_operator"],
        "matched_standard_kernel": match_res["matched_standard_kernel"],
        # JSON 保留完整候选；显示裁剪只作用于 Markdown。
        "candidates": match_res["candidates"],
        "selected_kernel": match_res["selected_kernel"],
        "bindable": match_res["bindable"],
        "manual_candidates": match_res["manual_candidates"],
        # 函数级的挂起绑定与可选站点摘要，与可绑定、待补证的候选分开说明；逐站点记录仍在 candidates 里。
        "pending_bindings": match_res["pending_bindings"],
        "advisory_sites": match_res["advisory_sites"],
        "binding_conflicts": match_res["binding_conflicts"],
        "matched_skeletons": match_res["matched_skeletons"],
        "matched_playbooks": match_res["matched_playbooks"],
        "matched_backlog": match_res["matched_backlog"],
        "matched_atoms": match_res["matched_atoms"],
        "fast_path": match_res["fast_path"],
        "standard_kernel_sources": match_res["standard_kernel_sources"] or {},
        "migration_route": match_res["migration_route"],
        "migration_reason": match_res["migration_reason"],
        "c_seed_route": match_res["c_seed_route"],
        "c_seed_reason": match_res["c_seed_reason"],
    })
    if report is not None and report.path is not None:
        report.write(fn, host, row, registry, detail, sinks)
    return row


def _inactive_entry(fn: Dict[str, Any], cpg: Dict[str, Any]) -> Dict[str, Any]:
    """构建条件下不生效的汇编：不进入生成集合，列出构建条件，换配置后重新分析。"""
    return {
        "function_id": fn["id"],
        "symbol": fn.get("name", ""),
        "file": fn.get("file", ""),
        "line": fn.get("line", 0),
        "build_active": False,
        "reason": fn.get("inactive_reason") or "the assembly file is excluded by the build constraints of this analysis",
        "build_conditions": cpg.get("build_context") or {},
    }


def build_briefs(cpg: Dict[str, Any], project_root: Optional[Path], *, report=None, consume=False, summary_only=False) -> Dict[str, Any]:
    """遍历 CPG 中所有生效的 amd64 函数生成摘要，完成同族变体归组与主族列表统计；未生效的汇编单列。"""
    # 读取任何 Go 参考片段之前先核对源码：内容、候选文件集或构建输入已变时直接拒绝，旧图缺记录时要求重新提取。
    source_checked = run.verify_replay_sources(project_root, cpg) if project_root is not None else False
    if report is None:
        current = graph_for_analysis(cpg, consume=consume, syntax_nodes=not consume)
        if current is not None:
            from analysis_report import Report
            cpg = current
            report = Report(None, cpg, per_function=consume)
    registry = load_registry()
    magic_table = collect_magic_constants(registry)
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
    if consume:
        # 原始边已分组或已进入索引，后续不再遍历包级边表。
        cpg.pop("nodes", None)
        cpg.pop("edges", None)
    references: Dict[str, Dict[str, Any]] = {}
    sniff = _file_sources(project_root)
    # 先按全部宿主找出同行多声明，再逐函数建摘要：参考键与输入处理顺序无关。
    same_line = _same_line_implementations(hosts)
    briefs: List[Dict[str, Any]] = []
    inactive: List[Dict[str, Any]] = []
    functions = cpg.get("functions", [])
    if summary_only and (report is None or not consume):
        raise ValueError("summary requires a report and an exclusive graph")
    active = {fn["id"] for fn in functions if fn.get("goarch") == "amd64" and fn.get("build_active") is not False}
    details = not summary_only or report.path is not None
    host_uses = _index_host_uses(hosts, cpg.get("package_function_value_uses") or (), active, details=details)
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
        row = _build_single_brief(
            fn, host_by_fn.get(fn["id"], {}), magic_table, registry, project_root, sniff,
            report.take_flow(fn) if local_indexes else flow, host_uses.pop(fn["id"], {}), references,
            report, source_checked, same_line, include_slices=details,
        )
        briefs.append(report.summary_entry(row) if summary_only else row)
        del row
    if summary_only:
        return report.summary(briefs, len(inactive))

    annotate_variant_families(briefs)
    finalize_variant_routes(briefs)
    distinct_primary = []
    seen_fam = set()
    for b in briefs:
        if b.get("variant_role") != "redundant-x86-tier":
            fam = b.get("variant_family") or b.get("symbol", "").lstrip("·")
            key = (b.get("file", ""), fam)
            if fam and key not in seen_fam:
                seen_fam.add(key)
                distinct_primary.append(fam)

    return {
        "schema_version": 6,
        "function_count": len(briefs),
        "distinct_primary_families": distinct_primary,
        "references": references,
        "inactive": inactive,
        "analysis": {
            "cpg_status": cpg.get("cpg_status"),
            "host_diagnostics": cpg.get("host_diagnostics") or [],
            "build_context": cpg.get("build_context") or {},
        },
        "briefs": briefs,
    }


_APPLICABILITY_ORDER = {"full": 0, "partial": 1, "insufficient": 2, "incompatible": 3, "contract-only": 4}


def _stable(candidate: Dict[str, Any]) -> Tuple[int, int, str]:
    """同级的稳定键：适用性、分数降序、ID，与输入顺序无关。"""
    return (_APPLICABILITY_ORDER[candidate["applicability"]], -candidate.get("score", 0), candidate["id"])


def _conflict_candidates(candidates: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """默认展示的反证：不是弱提示且判为 `incompatible` 的候选，按稳定键排序。只凭通用信号召回的冲突留在明细里。"""
    conflicts = [c for c in candidates if c["applicability"] == "incompatible" and not weak_hint(c)]
    return sorted(conflicts, key=_stable)[:CANDIDATE_LIMIT]


def _display_candidates(candidates: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """默认展示的候选：可执行绑定在前，其次是可用站点与可明确补证的候选，同级按稳定键排序。

    判为 `incompatible` 的候选由 `_conflict_candidates` 单列；只凭 `replaces_x86` 或通用信号召回的弱提示
    不进入默认列表，所以列表可以少于 `CANDIDATE_LIMIT`。完整候选与反证仍保存在 JSON 里。
    """

    def executable(candidate: Dict[str, Any]) -> bool:
        return candidate["applicability"] == "full" or bool(candidate.get("bindings"))

    shown = [c for c in candidates if c["applicability"] != "incompatible" and not weak_hint(c)]
    return sorted(shown, key=lambda c: (not executable(c), _stable(c)))[:CANDIDATE_LIMIT]


def _hidden_candidates(
    candidates: List[Dict[str, Any]], shown: List[Dict[str, Any]], conflicts: List[Dict[str, Any]]
) -> Dict[str, int]:
    """统计默认列表没有展示的候选：按召回依据或超出显示上限计数，并单列其中带反证的条目。"""
    listed = {c["id"] for c in (*shown, *conflicts)}
    hidden = {"replaced-x86-instruction": 0, "generic-signal": 0, "display-limit": 0, "with-counter-evidence": 0}
    for candidate in candidates:
        if candidate["id"] in listed:
            continue
        hidden[weak_hint_kind(candidate) or "display-limit"] += 1
        hidden["with-counter-evidence"] += bool(candidate.get("conflicts"))
    return hidden


def _site_count(item: Dict[str, Any], with_sites: bool = True) -> str:
    """一条站点摘要的站点数与操作数；`with_sites` 时附前两个站点 ID。"""
    return (f": {item['sites']} site(s), {item['operations']} operation(s)"
            + (f" from {', '.join(f'`{site}`' for site in item['site_ids'][:2])}" if with_sites and item["site_ids"] else ""))


def _describe_candidate(candidate: Dict[str, Any]) -> str:
    """把一个候选资产渲染成一行：类别、标识、适用性、召回依据，以及冲突或待补证据。"""
    verdict = candidate["applicability"]
    recall = ", ".join(str(item) for item in candidate.get("recall") or [][:4])
    parts = candidate.get("conflicts") or candidate.get("unchecked") or candidate.get("checks") or []
    detail = "; ".join(str(item) for item in parts[:3])
    return f"  - `{candidate['id']}` {candidate['kind']} [{verdict}] recall: {recall or '-'}" + (f" | {detail}" if detail else "")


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


def render_markdown(doc: Dict[str, Any]) -> str:
    """将函数摘要 JSON 渲染为供模型按需读取的精简 Markdown 文档。"""
    fams = doc.get("distinct_primary_families") or []
    lines = [
        f"# Plan 9 Function Briefs ({doc['function_count']} amd64 function(s))",
        f"- **Distinct Primary Families ({len(fams)})**: `{'`, `'.join(fams)}`" if fams else "- **Distinct Primary Families**: none",
        f"- Analysis status: `{(doc.get('analysis') or {}).get('cpg_status')}`",
        "",
    ]
    inactive = doc.get("inactive") or []
    if inactive:
        lines.append(f"- **Inactive assembly** ({len(inactive)}): excluded from this build; re-analyze under other build conditions")
        for item in inactive[:8]:
            lines.append(f"  - `{item['function_id']}` ({item['file']}) {item['reason']}")
        lines.append("")
    if doc.get("references"):
        lines.append("## Go References (read the file range only when a region needs it)")
        for key, reference in sorted(doc["references"].items()):
            receiver = f"{reference['receiver']}. " if reference.get("receiver") else ""
            lines.append(f"- `{reference['file']}:{reference['lines'][0]}-{reference['lines'][1]}` `{receiver}{reference['func']}`")
        lines.append("")
    for b in doc["briefs"]:
        fp = b["fingerprints"]
        gh = b["go_host"]
        lines.append(f"## `{b['symbol']}` ({b['file']}:{b['line']})")
        if b.get("static_analysis"):
            info = b["static_analysis"]
            lines.append(f"- Static analysis `{info['directory']}/summary.json` "
                         f"({info['status']}, residual groups={info['residuals']}, gaps={info['gaps']})")
            if info.get("lifted"):
                # 行为视图与摘要在同一目录发布，每条语句以操作 ID 开头；旧导出的摘要没有这一项。
                lines.append(f"- Behavior view `{info['directory']}/{info['lifted']}` "
                             "(one line per operation; read it after this summary)")
        # 完整函数 ID 可直接复制到 brief.py --function。
        lines.append(f"- **Function ID**: `{b['function_id']}`")
        lines.append(f"- **Go Signature**: `{gh['signature'] or 'undeclared'}` (`{gh['package']}` / `{gh['file']}`)")
        if b["go_references"]:
            grouped: Dict[str, List[str]] = {}
            for r in b["go_references"]:
                label = "+".join(r.get("roles") or _reference_roles(r["relation"]))
                grouped.setdefault(label, []).append(f"`{r['function']}` [{','.join(r['relation'])} via {','.join(r['via'])}]")
            refs = "; ".join(
                f"{label}: " + ", ".join(items[:4]) + (f" (+{len(items) - 4} more)" if len(items) > 4 else "")
                for label, items in grouped.items()
            )
            purpose = "reading material and test oracle, not the deliverable"
            if b.get("migration_route") in REVIEW_ROUTES:
                purpose = ("context only, verify platform semantics" if b["migration_route"] == PLATFORM_REVIEW
                           else "context only, verify symbol identity" if b["migration_route"] == ADDRESS_REVIEW
                           else "context only, verify missing paths")
            lines.append(f"- **Go References** by role ({purpose}): {refs}")
        fallback = b["pure_go_fallback"]
        status = b.get("fallback_status") or {}
        if fallback:
            origin = "source checked" if status.get("source_checked") else "graph evidence only, source not rechecked"
            lines.append(
                f"- **Entry baseline** (`pure_go_fallback`): `{fallback['func']}` "
                f"`{fallback['file']}:{fallback['lines'][0]}-{fallback['lines'][1]}` "
                f"signature={fallback.get('signature_verdict', 'unverified')}, {origin}. Locating it only shows that a Go "
                "counterpart can be built for a differential; independence and output equivalence still need tests"
            )
        else:
            lines.append(f"- **Entry baseline** (`pure_go_fallback`): none ({', '.join(status.get('reasons') or ['unknown'])})")
        if b.get("other_build_implementations"):
            others = "; ".join(
                f"`{r['function']}` `{r['file']}:{r['lines'][0]}` "
                f"({r['signature_verdict']}, needs {', '.join(r['conditions']) or 'unknown conditions'})"
                for r in b["other_build_implementations"][:4]
            )
            lines.append(f"- **Other-build implementations** (not active in this build, reference only): {others}")
        gaps = b.get("reference_gaps") or []
        # 方法调用方在 Go 代码里很常见，逐条列出会淹没其他缺口；完整列表在 JSON 里，这里只汇总条数。
        methods = [g for g in gaps if g["reason"] == "method-caller"]
        parts = [f"{g['reason']} `{g['function']}` `{g['file']}:{g['line']}`" for g in gaps if g["reason"] != "method-caller"][:6]
        if methods:
            parts.append(f"{len(methods)} method caller(s) not traced further")
        if parts:
            lines.append(f"- **Reference gaps** ({len(gaps)}): " + "; ".join(parts))
        for caller in b["callers"][:4]:
            guards = " && ".join(
                ("" if guard["branch"] else "!") + f"({guard['condition']})" for guard in caller["guards"]
            )
            results = ", ".join(caller["results"])
            after = "; ".join(step["text"][:70] for step in caller["continuation"][:2])
            lines.append(
                f"- **Caller** `{caller['function']}` L{caller['line']}: guards=[{guards}] results=[{results}] "
                f"alternate={caller['alternate_calls'][:3]} after=[{after}]"
            )
        for item in b["dispatch"][:3]:
            lines.append(
                f"- **Dispatch** via variable `{item['variable']}` in `{item['function']}` L{item['line']}; "
                f"continuation calls={item['continuation_calls'][:3]} baseline=`{item['baseline_file']}`"
            )
        for init in b["var_init_calls"][:3]:
            lines.append(
                f"- **Package init call** `var {init['variable']} = {init['function']}()` at `{init['file']}:{init['line']}` "
                f"(declared type {init['type']}): the entry runs once at package initialization and the result "
                "is assigned as that value, not held as a function value"
            )
        if b["init_call_candidates"]:
            sites = "; ".join(
                f"`{item['file']}:{item['line']}:{item['column']}` `{item['text']}`"
                for item in b["init_call_candidates"][:4]
            )
            lines.append(
                "- **Package init call candidates** (strict eligibility not proven; execution timing not claimed): "
                + sites
            )
        if b["function_value_uses"]:
            uses = "; ".join(f"`{item['file']}` L{item['line']} {item['use']} {item['variable']}" for item in b["function_value_uses"][:4])
            lines.append(f"- **Function-value uses** (call path not fully static): {uses}")
        if b["call_status"] == "no-caller-in-build-context":
            level = ((doc.get("analysis") or {}).get("build_context") or {}).get("amd64_level", 1)
            lines.append(
                f"- **Call path**: no caller in this build context (GOAMD64=v{level}); check higher GOAMD64 levels "
                "and other build tags before treating the entry as unused — never drop a migration target for this reason"
            )
        if b["unknown_calls"]:
            lines.append(f"- **Unresolved indirect calls** in functions that hold this entry as a value: {len(b['unknown_calls'])}")
        if fp.get("has_opaque_control_flow"):
            lines.append("- **Incomplete control flow**. ISA, memory and writes below cover only the visible "
                         "instructions. Check source disassembly before choosing an implementation.")
        lines.append(
            f"- **Fingerprints**: ISA=`{','.join(fp['isa_tags'])}` | "
            f"blocks={fp['block_count']} insns={fp['instruction_count']} loops={fp['natural_loop_count']} "
            f"early_exit={fp['has_early_exit']} indirect_jmp={fp['has_indirect_jump']} | mem=`{fp['memory_pattern']}`"
        )
        if fp.get("external_jump_targets"):
            lines.append("- External jump targets: " + ", ".join(f"`{t}`" for t in fp["external_jump_targets"]))
        if fp["magic_constants"]:
            mc = ", ".join(f"{m['meaning']}({m['value']})" for m in fp["magic_constants"])
            lines.append(f"- **Magic Constants**: {mc}")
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
        for fact in (*b["operations"], *b.get("pattern_sites", ())):
            grouped.setdefault(fact["operation"], []).append(fact)
        for operation in sorted(grouped):
            lines.append(_describe_operation(operation, grouped[operation]))
        if b["gaps"]["count"]:
            where = ", ".join(f"{item['at']} {item['reason']}" for item in b["gaps"]["items"][:3])
            lines.append(f"- **Analysis gaps** ({b['gaps']['count']}): {where} — conclusions that depend on these instructions are unverified")
        shown = [region for region in b["regions"] if region["operations"] or region["state_writes"] or region["abi_returns"] or region["gaps"]]
        if shown:
            lines.append(f"- **Key regions** ({len(shown[:KEY_REGION_LIMIT])} of {b['region_count']} loops; {len(b['queryable'])} queryable items):")
            for region in shown[:KEY_REGION_LIMIT]:
                lines.append(
                    f"  - `{region['region_id']}` blocks={region['block_count']} insns={region['instruction_count']} nested={region['nested']} "
                    f"exits={[(e['from'], e['kind']) for e in region['exits']][:4]} carried={region['loop_carried'][:8]} "
                    f"ops={region['operations']} state-writes={region['state_writes']} abi-returns={region['abi_returns']} gaps={region['gaps']}"
                )
        if b["gc_pointer_writes"]:
            lines.append(f"- **GC SAFETY ALERT**: {len(b['gc_pointer_writes'])} direct Go pointer field write(s) — MUST move to Go host!")
        if b.get("variant_role") == "redundant-x86-tier":
            lines.append(f"- **Variant Role**: `redundant-x86-tier` — {b.get('skip_reason', '')}")
        elif b.get("variant_role") == "distinct-semantic-mode":
            lines.append(f"- **Variant Role**: `distinct-semantic-mode` — {b.get('keep_separate_reason', '')}")
        if b["fast_path"]:
            srcs = ", ".join(f"{t}={info['src']}" for t, info in (b.get("standard_kernel_sources") or {}).items())
            lines.append(
                f"- **FAST PATH (Operator Kernel)**: `{b.get('matched_standard_kernel', '')}` | tiers=`{', '.join(b['recommended_tiers'])}` "
                f"({srcs}) — signature, effects, exits and declared semantic conditions verified; compile via `c2plan9.py`, still run the differential"
            )
        sites_of = {c["id"]: [item["site_id"] for item in c["bindings"]] for c in b["candidates"] if c.get("bindings")}
        if b.get("bindable"):
            lines.append("- **Proven bindings** " + "; ".join(
                f"`{key}` {len(sites_of.get(key, []))} site(s) at {', '.join(f'`{site}`' for site in sites_of.get(key, [])[:3])}"
                for key in b["bindable"]
            ))
        if b.get("manual_candidates"):
            lines.append("- **Partial matches needing evidence** " + ", ".join(
                f"`{key}`" for key in b["manual_candidates"]
            ))
        if b.get("pending_bindings"):
            lines.append("- **Pending bindings** (a condition is unmet; keep these computations) " + "; ".join(
                f"`{item['id']}` {', '.join(item['reasons'])}"
                + (f" of {', '.join(item['values'])}" if item["values"] else "") + _site_count(item)
                for item in b["pending_bindings"]
            ))
        if b.get("advisory_sites"):
            lines.append("- **Advisory sites** (optional primitives; hints only, not bound) " + "; ".join(
                f"`{item['id']}`" + _site_count(item, False) for item in b["advisory_sites"]
            ))
        bound = sum(len(x["operations"]) for c in b["candidates"] if c["kind"] == "primitive" for x in c.get("bindings") or [])
        waiting = sum(item["operations"] for item in b.get("pending_bindings") or [])
        hinted = sum(item["operations"] for item in b.get("advisory_sites") or [])
        info = b.get("static_analysis") or {}
        # 只有存在局部机会、挂起或提示时才说明覆盖；没有这些行就表示全部操作都由入口自己实现。
        if bound or waiting or hinted:
            lines.append(
                f"- **Local coverage**: {bound} operation(s) bound"
                + (f", {waiting} pending" if waiting else "") + (f", {hinted} only hinted" if hinted else "")
                + "; every other operation stays with the entry"
            )
        total = len(b["candidates"])
        # 反证单列，弱提示移出默认列表：展示顺序不改变候选、选中内核、档位与覆盖。
        conflicts, shown = _conflict_candidates(b["candidates"]), _display_candidates(b["candidates"])
        if conflicts:
            lines.append(f"- **Key conflicts** ({len(conflicts)}; do not use):")
            lines.extend(_describe_candidate(candidate) for candidate in conflicts)
        hidden = _hidden_candidates(b["candidates"], shown, conflicts)
        reasons = [
            f"{hidden[key]} {wording}" for key, wording in (
                ("replaced-x86-instruction", "by replaced x86 instruction only"),
                ("generic-signal", "by generic signal only"),
                ("display-limit", f"beyond the display limit of {CANDIDATE_LIMIT}"),
                ("with-counter-evidence", "of them with counter-evidence"),
            ) if hidden[key]
        ]
        location = f"`{info['directory']}/matches.json`" if info else "`briefs.json`"
        if total:
            lines.append(
                f"- **Candidate display**: {len(shown) + len(conflicts)} of {total} shown"
                + (f", {len(conflicts)} under Key conflicts" if conflicts else "")
                + ("; hidden: " + "; ".join(reasons) if reasons else "; none hidden")
                + f"; all in {location}"
            )
        lines.append(f"- **Candidates** ({total}):")
        lines.extend(_describe_candidate(candidate) for candidate in shown)
        sp = b.get("simd_profile") or {}
        if sp.get("amd64_idioms"):
            lines.append(f"- **SIMD Profile**: strategy=`{sp.get('refactor_strategy', 'scalar-or-eval')}` idioms=`{','.join(sp['amd64_idioms'])}`")
        if b.get("upstream_c_source"):
            ucs = b["upstream_c_source"]
            loc = f"{ucs.get('file')}:{ucs.get('line')}" if ucs.get("line") else str(ucs.get("file"))
            lines.append(f"- **Upstream C Source**: `{loc}` (`{ucs.get('func') or '-'}` | kind=`{ucs.get('kind')}`, confidence=`{ucs.get('confidence')}`)")
        # 实施路线说明怎样产出 ARM64 汇编；算法参考说明编写 C 时可以参照什么，两者独立选择。
        lines.append(f"- **Migration Route**: `{b.get('migration_route', 'c2plan9-isa-synthesize')}` | {b.get('migration_reason', '')}")
        lines.append(
            f"- **C seed** (`c_seed_route`): `{b.get('c_seed_route', 'c2plan9-isa-synthesize')}` | {b.get('c_seed_reason', '')}"
        )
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
            gap = f"  ! {', '.join(ins['gaps'])}" if ins["gaps"] else ""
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
    ap.add_argument("--analysis-dir", type=Path, help="输出逐函数计算语义、匹配证据、剩余区域和缺口")
    ap.add_argument("--function", help="Query one function by name or ID instead of building briefs")
    ap.add_argument("--region", action="append", help="A loop id, `body` or `slice-<site id>` to list instructions, complete consumers and "
                        "source look-back (an operation name with several sites is refused with the candidate ids; requires --function; "
                        "repeat the flag to query several regions of the same function, returned in input order)")
    ap.add_argument("--json", action="store_true", help="Print a query result or diagnostic as JSON. Multiple regions return an ordered array on success.")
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
            doc, _ = export(current, project, args.analysis_dir, build_briefs, consume=True)
        else:
            doc = build_briefs(cpg, project, consume=True)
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
