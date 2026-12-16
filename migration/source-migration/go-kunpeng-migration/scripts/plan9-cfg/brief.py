#!/usr/bin/env python3
"""从 plan9-cfg 的 CPG 输出生成紧凑高信号的函数摘要（Function Briefs）。

为每个 amd64 Plan 9 汇编函数汇总宿主声明、纯 Go 回退实现、GC 指针写告警、
指令/循环/魔数指纹，并调用三库注册表 `asset_registry.py` 给出迁移路线与候选档位。
纯标准库，Python 3.9+。
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import sys
from typing import Any, Dict, List, Optional, Set, Tuple

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

try:
    from upstream_c_sniff import sniff_asm_upstream_c
except ImportError:
    sniff_asm_upstream_c = None

from asset_registry import collect_magic_constants, load_registry, match_function  # noqa: E402
from plan9_flow import ValueFlow  # noqa: E402
import plan9_regions  # noqa: E402

ISA_OP_RULES: List[Tuple[str, re.Pattern]] = [
    ("CRC32", re.compile(r"^CRC32[BWLQ]$")),
    ("AES_CRYPTO", re.compile(r"^(?:AES(?:ENC|DEC|IMC|KEYGEN).*|PCLMULQDQ|VPCLMULQDQ|SHA1.*|SHA256.*)$")),
    ("BMI", re.compile(r"^(?:TZCNT|LZCNT|POPCNT|SHRX|SHLX|SARX|BZHI|PEXT|PDEP|RORX|MULX|ADCX|ADOX)[LQ]?$")),
    ("ATOMIC_LOCK", re.compile(r"^(?:LOCK|MFENCE|SFENCE|LFENCE|XCHG[BWLQ]|CMPXCHG.*)$")),
    ("AVX2", re.compile(r"^V[A-Z0-9]+$")),
    ("SSE", re.compile(r"^(?:MOVO[UA]|MOVDQ[UA]|MOV[UA]P[SD]|PXOR|PANDN?|POR|PSHUF[BDW]|PMOVMSKB|PCMPEQ[BWDQ]|PCMPGT[BWDQ]|PADD[BWDQ]|PSUB[BWDQ]|PMUL.*|PMADD.*|PMAX.*|PMIN.*|PSRL.*|PSLL.*|PSRA.*|PUNPCK.*|PACK.*|ADD[SP][SD]|SUB[SP][SD]|MUL[SP][SD]|DIV[SP][SD]|SQRT[SP][SD]|HADD[SP][SD]|DP[PS][SD]|MAX[SP][SD]|MIN[SP][SD])$")),
]

AMD64_IDIOM_RULES: List[Tuple[str, re.Pattern]] = [
    ("mask_extract", re.compile(r"^(?:V?PMOVMSKB|KMOV[BWDQ]?)$")),
    ("byte_shuffle_lut", re.compile(r"^(?:V?PSHUFB|VPERM[BW])$")),
    ("bit_compress_pext", re.compile(r"^(?:(?:PEXT|PDEP)[LQ]?|VPCOMPRESS[BWDQ])$")),
    ("byte_compare_scan", re.compile(r"^(?:V?PCMPEQ[BWDQ]|V?PCMPGT[BWDQ]|VPCMPU?[BWDQ]|V?PCMP[EI]STR[IM])$")),
    ("carryless_mul", re.compile(r"^V?PCLMULQDQ$")),
    ("wide_mul_acc", re.compile(r"^(?:V?PMADD(?:WD|UBSW)|VPDP(?:BUSD|WSSD)S?|V?FMADD.*|V?FNMADD.*|V?FN?MSUB.*|V?DP[PS][SD])$")),
    ("endian_bswap", re.compile(r"^(?:BSWAP[LQ]?|MOVBE[WLQ]?)$")),
    ("gather_scatter", re.compile(r"^V?P?(?:GATHER|SCATTER)[A-Z0-9]*$")),
    ("vec_var_shift", re.compile(r"^(?:V?PS(?:LL|RL|RA)V[WDQ])$")),
    ("fp_vec_arith", re.compile(r"^(?:V?(?:ADD|SUB|MUL|DIV|MIN|MAX|SQRT|HADD)[SP][SD]|V?MOV[UA]P[SD])$")),
    ("bitwise_vec_logic", re.compile(r"^(?:V?P(?:ANDN?|OR|XOR|TERNLOG)[BWDQ]?|V?PMAX[SU][BWDQ]|V?PMIN[SU][BWDQ])$")),
    ("aes_sha_crypto", re.compile(r"^(?:V?AES(?:ENC|DEC|IMC|KEYGEN).*|SHA(?:1|256|512).*)$")),
]

BULK_MOVE_RE = re.compile(r"^(?:VMOVDQ[UA](?:8|16|32|64)?|MOVO[UA]|MOVDQ[UA]|VMOVNT[A-Z]*)$")
TIER_SUFFIX_RE = re.compile(r"(?:_?(?:avx512\w*|avx2|avx|bmi2|bmi|sse\d*|amd64|archv\d+|v\d+))+$", re.I)
SEMANTIC_MODE_SUFFIX_RE = re.compile(r"(?:_?(?:safe|unsafe|exact|overrun|slack|lte56|56bits|56))$", re.I)


def classify_instruction_isa(op: str, args: List[str]) -> Set[str]:
    """根据指令助记符与寄存器操作数识别单条汇编指令涉及的 x86 ISA 标签集合。"""
    tags: Set[str] = set()
    op_u = op.upper()
    arg_blob = " ".join(args)
    if re.search(r"\bZ\d+\b|\bK[0-7]\b", arg_blob):
        tags.add("AVX512")
    elif re.search(r"\bY\d+\b", arg_blob):
        tags.add("AVX2")
    for tag, pat in ISA_OP_RULES:
        if pat.match(op_u):
            tags.add(tag)
    return tags


def extract_amd64_signals(
    blocks: List[Dict[str, Any]],
    loop_block_ids: Set[str],
) -> Tuple[int, int, List[str]]:
    """统计总指令数、向量指令数，并提取 amd64 SIMD 与算法惯用法信号列表。"""
    total_insns = 0
    vec_insns = 0
    bulk_moves = 0
    idioms: Set[str] = set()

    for b in blocks:
        in_loop = b.get("id") in loop_block_ids
        for ins in b.get("instructions", []):
            total_insns += 1
            op = ins.get("op", "")
            args = ins.get("args", [])
            op_u = op.upper()
            ins_tags = classify_instruction_isa(op, args)
            if ins_tags & {"SSE", "AVX2", "AVX512", "AES_CRYPTO"}:
                vec_insns += 1
            matched_idiom = False
            for name, pat in AMD64_IDIOM_RULES:
                if pat.match(op_u):
                    idioms.add(name)
                    matched_idiom = True
            if BULK_MOVE_RE.match(op_u) and (in_loop or matched_idiom):
                bulk_moves += 1

    if bulk_moves >= 2:
        idioms.add("bulk_zero_copy")
    return total_insns, vec_insns, sorted(idioms)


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
        for operand in ins.get("operands", []):
            val = operand.get("value")
            if isinstance(val, int) and not isinstance(val, bool):
                _record_magic_value(val, magic_table, found)
        for a in ins.get("args", []):
            m = re.match(r"^\$(-?(?:0x[0-9a-fA-F]+|0[0-7]*|[1-9]\d*))$", str(a).strip())
            if m:
                # Go 汇编里前导 0 表示八进制，Python int(..., 0) 会拒绝，需显式按 8 进制解析。
                v = int(m.group(1), 8) if re.fullmatch(r"-?0[0-7]+", m.group(1)) else int(m.group(1), 0)
                _record_magic_value(v, magic_table, found)
    return [{"value": hex(k), "meaning": v} for k, v in sorted(found.items())]


def _resolve_upstream_c(
    project_root: Optional[Path],
    fn: Dict[str, Any],
    go_name: str,
    sniff_cache: Dict[str, Dict[str, Any]],
) -> Optional[Dict[str, Any]]:
    """带按文件缓存地嗅探汇编函数对应的上游 C 生成源，返回精确符号匹配或唯一显式引用。"""
    asm_rel = fn.get("file", "")
    if not (project_root and asm_rel and sniff_asm_upstream_c is not None):
        return None
    if asm_rel not in sniff_cache:
        try:
            sniff_cache[asm_rel] = sniff_asm_upstream_c(project_root, asm_rel)
        except (OSError, ValueError):
            sniff_cache[asm_rel] = {"found": False}
    sniff = sniff_cache[asm_rel]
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
    """提取单个 amd64 汇编函数的 ISA、访存模式、循环控制、GC 指针写、魔数与 SIMD 惯用法特征。

    ABI 参数与返回槽的读写属于调用约定流量，不计入函数的业务访存模式。
    """
    blocks = [b for b in fn.get("blocks", []) if b.get("reachable", True)]
    insns = [ins for b in blocks for ins in b.get("instructions", [])]

    isa_tags: Set[str] = set()
    opcodes: Set[str] = set()
    gc_writes: List[Dict[str, Any]] = []
    reads_mem = writes_mem = indexed_mem = has_calls = False
    widths: Set[int] = set()
    cross_block_vecs: Set[str] = set()

    for ins in insns:
        op = ins.get("op", "")
        args = ins.get("args", [])
        if op:
            opcodes.add(op.upper())
        isa_tags.update(classify_instruction_isa(op, args))
        if ins.get("gc_pointer_writes"):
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

    if not isa_tags:
        isa_tags.add("SCALAR")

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
    total_insns, vec_insns, amd64_idioms = extract_amd64_signals(blocks, loop_block_ids)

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


def _host_uses(fn_id: str, hosts: List[Dict[str, Any]]) -> Dict[str, List[Dict[str, Any]]]:
    """汇总调用该汇编入口的 Go 函数、经函数值分发的调用、把它当值使用的位置和解析不到的间接调用。"""
    out: Dict[str, List[Dict[str, Any]]] = {"callers": [], "dispatch": [], "value_uses": [], "unknown_calls": []}
    for host in hosts:
        touched = False
        for call in host.get("calls") or []:
            if call.get("target") != fn_id:
                continue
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
        for call in host.get("function_value_dispatches") or []:
            if fn_id in call.get("targets") or []:
                baseline = host.get("baseline_counterpart") or {}
                out["dispatch"].append({
                    "function": host["name"], "file": host["file"], "line": call["line"], "variable": call["variable"],
                    "guards": _caller_guards(call), "continuation_calls": call.get("continuation_calls") or [],
                    "baseline_file": baseline.get("file", ""),
                })
        for use in host.get("function_value_uses") or []:
            if use.get("target") == fn_id:
                touched = True
                out["value_uses"].append({
                    "file": host["file"], "function": host["name"], "line": use["line"], "use": use["use"],
                    "variable": use.get("variable", ""), "text": use["text"][:120],
                })
        if touched:
            out["unknown_calls"].extend(
                {"file": host["file"], "function": host["name"], "callee": call["callee"], "line": call["line"]}
                for call in host.get("unresolved_calls") or []
            )
    return out


def _key_regions(regions: List[Dict[str, Any]], limit: int = KEY_REGION_LIMIT) -> Tuple[List[Dict[str, Any]], int]:
    """挑出含写入点、操作事实或缺口的循环区域，并压缩成摘要所需字段。"""
    key = [
        region for region in regions
        if region["operations"] or region["sinks"]["state_writes"] or region["sinks"]["abi_returns"] or region["gaps"]
    ]
    key.sort(key=lambda region: (-len(set(region["operations"])), -len(region["sinks"]["state_writes"]), len(region["blocks"])))
    out = []
    for region in key[:limit]:
        out.append({
            "id": region["id"].rsplit("/", 1)[-1],
            "kind": region["kind"],
            "header": region["header"],
            "blocks": len(region["blocks"]),
            "instructions": region["instructions"],
            "nested": [name.rsplit("/", 1)[-1] for name in region["nested"]],
            "entries": region["entries"][:6],
            "exit_conditions": region["exit_conditions"][:8],
            "exits": [{"from": item["from"], "kind": item["kind"]} for item in region["exits"]][:8],
            "loop_carried": [value for value in region["loop_carried"] if value != "@memory"][:12],
            "memory_carried": "@memory" in region["loop_carried"],
            "operations": sorted(set(region["operations"])),
            "abi_returns": len(region["sinks"]["abi_returns"]),
            "state_writes": len(region["sinks"]["state_writes"]),
            "write_params": sorted({str(item["through_param"]) for item in region["sinks"]["state_writes"] if item["through_param"]}),
            "gaps": len(region["gaps"]),
            "source": region["source"],
        })
    return out, len(regions)


def _match_and_strategize(
    fn: Dict[str, Any],
    host: Dict[str, Any],
    fp: Dict[str, Any],
    go_name: str,
    fallback: Optional[Dict[str, Any]],
    upstream_c_source: Optional[Dict[str, Any]],
    facts: List[Dict[str, Any]],
    registry: Dict[str, Any],
) -> Tuple[Dict[str, Any], List[str], str]:
    """执行三库资产召回与适用性判断，并推导推荐重构策略与目标档位列表。"""
    match_res = match_function(
        {
            "symbol": fn.get("name", ""),
            "go_name": go_name,
            "pkg_name": host.get("package", ""),
            "go_sig": host.get("signature", ""),
            "isa_tags": fp["isa_tags"],
            "amd64_signals": fp["amd64_idioms"],
            "magic_constants": fp["magic"],
            "opcodes": fp["opcodes"],
            "natural_loop_count": fp["loop_count"],
            "instruction_count": len(fp["insns"]),
            "has_indirect_jump": fp["has_indirect_jump"],
            "has_calls": fp["has_calls"],
            "has_early_exit": fp["has_early_exit"],
            "mem_pattern": fp["mem_pattern"],
            "memory_widths": fp["memory_widths"],
            "indexed_memory": fp["indexed_memory"],
            "gc_pointer_writes": fp["gc_writes"],
            "upstream_c_source": upstream_c_source,
            "pure_go_fallback": fallback,
            "facts": facts,
        },
        registry,
    )
    routes = match_res["suggested_routes"]
    tiers = match_res["recommended_tiers"]
    strategy = determine_refactor_strategy(
        total_insns=fp["total_insns"],
        idiom_list=fp["amd64_idioms"],
        isa_tags=fp["isa_tags"],
        routes=routes,
        has_indirect_jump=fp["has_indirect_jump"],
        natural_loop_count=fp["loop_count"],
    )
    if strategy == "direct-simd-port" and not match_res["matched_standard_kernel"]:
        if "scalar" not in tiers:
            tiers = ["scalar", *tiers]
        for needed in ("neon", "sve"):
            if needed not in tiers and not any("huffman" in r or "multi-state-entropy" in r for r in routes):
                tiers.append(needed)
    return match_res, tiers, strategy


def annotate_variant_families(briefs: List[Dict[str, Any]]) -> None:
    """将同文件内多档位 x86 变体归组并标注主变体/冗余变体，同时保护独立安全边界语义变体。"""
    groups: Dict[str, List[Dict[str, Any]]] = {}
    for b in briefs:
        raw_sym = b.get("symbol", "").lstrip("·")
        fam = TIER_SUFFIX_RE.sub("", raw_sym) or raw_sym
        key = f"{b.get('file', '')}::{fam}"
        b["variant_family"] = fam
        groups.setdefault(key, []).append(b)

    def _semantic_tag(sym_name: str) -> str:
        """提取符号名中的安全边界/位宽语义后缀（如 safe/unsafe/exact/overrun）。"""
        base = TIER_SUFFIX_RE.sub("", sym_name.lstrip("·"))
        m = SEMANTIC_MODE_SUFFIX_RE.search(base)
        return m.group(0).lstrip("_").lower() if m else ""

    def tier_rank(item: Dict[str, Any]) -> Tuple[int, int, int, int, str]:
        """计算同族变体排序键：优先选择无语义特化且基础档位的符号作为 primary。"""
        sym = item.get("symbol", "").lower()
        tags = set(item.get("fingerprints", {}).get("isa_tags", []))
        is_sem = 1 if _semantic_tag(sym) else 0
        is_bmi2 = 1 if ("bmi2" in sym or "bmi" in sym) else 0
        is_avx512 = 1 if ("avx512" in sym or "AVX512" in tags) else 0
        is_amd64 = 0 if "amd64" in sym else 1
        return (is_sem, is_bmi2, is_avx512, is_amd64, sym)

    for _, members in groups.items():
        if len(members) <= 1:
            sym = members[0].get("symbol", "")
            if _semantic_tag(sym):
                members[0]["variant_role"] = "distinct-semantic-mode"
                members[0]["keep_separate_reason"] = (
                    "Distinct memory-slack or bit-budget semantics; MUST keep separate arm64 kernel and dispatch (do NOT merge safe/unsafe)"
                )
            else:
                members[0]["variant_role"] = "primary"
            members[0]["skip_reason"] = ""
            continue
        ranked = sorted(members, key=tier_rank)
        primary = ranked[0]
        primary_sym = primary.get("symbol", "").lstrip("·")
        primary["variant_role"] = "primary"
        primary["skip_reason"] = ""
        for dup in ranked[1:]:
            sym_l = dup.get("symbol", "").lower()
            if _semantic_tag(sym_l) != _semantic_tag(primary_sym):
                dup["variant_role"] = "distinct-semantic-mode"
                dup["skip_reason"] = ""
                dup["keep_separate_reason"] = (
                    f"Distinct memory-slack/bit-budget semantic mode from `{primary_sym}`; "
                    "MUST preserve separate overrun-fast vs bounds-exact arm64 kernel and Go dispatch"
                )
            elif "bmi2" in sym_l or "bmi" in sym_l or "avx512" in sym_l:
                dup["variant_role"] = "redundant-x86-tier"
                dup["skip_reason"] = f"Redundant x86 ISA tier of `{primary_sym}`; ARM64 merges into primary dispatch"
            else:
                dup["variant_role"] = "sibling-variant"
                dup["skip_reason"] = ""


def finalize_variant_routes(briefs: List[Dict[str, Any]]) -> None:
    """将归组后判定的 `redundant-x86-tier` 变体路线覆写为跳过，避免重复实现。"""
    for b in briefs:
        if b.get("variant_role") == "redundant-x86-tier":
            reason = b.get("skip_reason") or "Redundant x86 ISA tier; merged into primary ARM64 dispatch"
            b["migration_route"] = "skip-redundant-x86-tier"
            b["migration_reason"] = reason
            b["c_seed_route"] = "skip-redundant-x86-tier"
            b["c_seed_reason"] = reason


def _build_single_brief(
    fn: Dict[str, Any],
    host: Dict[str, Any],
    magic_table: Dict[int, str],
    registry: Dict[str, Any],
    project_root: Optional[Path],
    sniff_cache: Dict[str, Dict[str, Any]],
    flow: ValueFlow,
    hosts: List[Dict[str, Any]],
    references: Dict[str, Dict[str, Any]],
    package_value_uses: List[Dict[str, Any]],
) -> Dict[str, Any]:
    """为单个 amd64 汇编函数汇总指纹、操作事实、关键区域、三库候选适用性与推荐重构策略。"""
    fp = _fingerprint_function(fn, magic_table, host.get("frame"))
    go_name = host.get("name") or fn.get("name", "").lstrip("·")
    sig = host.get("signature", "")
    upstream_c_source = _resolve_upstream_c(project_root, fn, go_name, sniff_cache)

    analysis = plan9_regions.analyze(fn, flow, host.get("frame"))
    facts = analysis["facts"]
    regions, region_count = _key_regions(analysis["regions"])
    uses = _host_uses(fn["id"], hosts)
    uses["value_uses"].extend(
        {"file": use["file"], "function": "", "line": use["line"], "use": use["use"], "variable": use.get("variable", ""), "text": use["text"][:120]}
        for use in package_value_uses if use.get("target") == fn["id"]
    )

    go_references, fallback = [], None
    for reference in host.get("go_references") or []:
        key = f"{reference['file']}:{reference['line']}"
        if key not in references:
            references[key] = {
                "file": reference["file"], "func": reference["function"], "receiver": reference.get("receiver", ""),
                "lines": [reference["line"], reference["end_line"]], "signature": reference["signature"],
                "snippet": _snippet(project_root, {"file": reference["file"], "lines": [reference["line"], reference["end_line"]]}),
            }
        go_references.append({
            "ref": key, "function": reference["function"], "relation": reference["relation"], "via": reference["via"],
        })
        if fallback is None and "baseline-counterpart" not in reference["relation"]:
            fallback = {"file": reference["file"], "func": reference["function"], "lines": [reference["line"], reference["end_line"]]}

    match_res, tiers, strategy = _match_and_strategize(
        fn, host, fp, go_name, fallback, upstream_c_source, facts, registry
    )
    # 函数级缺口单列：循环之外的无法解析转移不属于任何关键区域，但仍要如实报告。
    body = next((region for region in fn.get("regions") or [] if region.get("kind") == "function"), {})
    gaps = body.get("gaps") or []
    sinks = analysis["sinks"]
    state_params = sorted({str(item["through_param"]) for item in sinks["state_writes"] if item["through_param"]})
    if uses["callers"]:
        call_status = "direct"
    elif uses["dispatch"]:
        call_status = "function-value-dispatch"
    elif uses["value_uses"]:
        call_status = "function-value-only"
    else:
        # 当前构建配置下找不到调用方，不等于入口无用：可能受更高 GOAMD64 档位或其他构建标签保护。
        call_status = "no-caller-in-build-context"

    return {
        "function_id": fn["id"],
        "symbol": fn.get("name", ""),
        "file": fn.get("file", ""),
        "line": fn.get("line", 0),
        "go_host": {
            "name": go_name,
            "package": host.get("package", ""),
            "file": host.get("file", ""),
            "signature": sig,
            "gc_pointer_slots": host.get("gc_pointer_slots", []),
        },
        "go_references": go_references,
        "pure_go_fallback": fallback,
        "upstream_c_source": upstream_c_source,
        "callers": uses["callers"],
        "dispatch": uses["dispatch"],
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
            "block_count": len(fp["blocks"]),
            "instruction_count": len(fp["insns"]),
            "natural_loop_count": fp["loop_count"],
            "has_early_exit": fp["has_early_exit"],
            "has_indirect_jump": fp["has_indirect_jump"],
            "has_calls": fp["has_calls"],
            "cross_block_vec_regs": fp["cross_block_vecs"],
        },
        "operations": facts,
        "regions": regions,
        "region_count": region_count,
        "gaps": {
            "count": len(gaps),
            "items": [
                {"at": gap.get("instruction", gap.get("block")), "reason": gap.get("reason")}
                for gap in gaps[:6]
            ],
        },
        "sinks": {
            "abi_returns": sinks["abi_returns"][:8],
            "abi_return_count": len(sinks["abi_returns"]),
            "state_write_count": len(sinks["state_writes"]),
            "state_write_params": state_params,
            "unattributed_state_writes": sum(1 for item in sinks["state_writes"] if item["through_param"] is None),
        },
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
        "candidates": _display_candidates(match_res["candidates"]),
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
    }


def build_briefs(cpg: Dict[str, Any], project_root: Optional[Path]) -> Dict[str, Any]:
    """遍历 CPG 中所有 amd64 函数生成摘要，完成同族变体归组与主族列表统计。"""
    registry = load_registry()
    magic_table = collect_magic_constants(registry)
    hosts: List[Dict[str, Any]] = cpg.get("go_hosts", [])
    host_by_fn: Dict[str, Dict[str, Any]] = {}
    for host in hosts:
        for fid in host.get("assembly", []):
            host_by_fn[fid] = host
    package_value_uses = cpg.get("package_function_value_uses") or []
    # 冻结或手工构造的 CPG 可能不带图边，此时只做名称与签名层面的判断，不产出数据流事实。
    flow = ValueFlow(cpg) if cpg.get("edges") is not None else ValueFlow({"edges": []})
    references: Dict[str, Dict[str, Any]] = {}
    sniff_cache: Dict[str, Dict[str, Any]] = {}
    briefs = [
        _build_single_brief(
            fn, host_by_fn.get(fn["id"], {}), magic_table, registry, project_root, sniff_cache,
            flow, hosts, references, package_value_uses,
        )
        for fn in cpg.get("functions", [])
        if fn.get("goarch") == "amd64"
    ]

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
        "schema_version": 5,
        "function_count": len(briefs),
        "distinct_primary_families": distinct_primary,
        "references": references,
        "analysis": {
            "cpg_status": cpg.get("cpg_status"),
            "host_diagnostics": cpg.get("host_diagnostics") or [],
            "build_context": cpg.get("build_context") or {},
        },
        "briefs": briefs,
    }


def _display_candidates(candidates: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """挑选默认展示的候选：有操作事实、名称或魔数依据的优先，仅凭指令信号召回的排在后面。"""
    semantic = {"operation", "name", "alias", "magic", "pair", "regex", "soft"}

    def rank(candidate: Dict[str, Any]) -> Tuple[int, int, int, str]:
        kinds = {str(reason).split(":", 1)[0] for reason in candidate.get("recall") or []}
        order = {"full": 0, "partial": 1, "insufficient": 2, "incompatible": 3, "contract-only": 4}
        return (
            0 if kinds & {"operation", "magic"} else 1 if kinds & semantic else 2,
            order[candidate["applicability"]], -candidate.get("score", 0), candidate["id"],
        )

    return sorted(candidates, key=rank)[:CANDIDATE_LIMIT]


def _describe_candidate(candidate: Dict[str, Any]) -> str:
    """把一个候选资产渲染成一行：类别、标识、适用性、召回依据，以及冲突或待补证据。"""
    verdict = candidate["applicability"]
    recall = ", ".join(str(item) for item in candidate.get("recall") or [][:4])
    parts = candidate.get("conflicts") or candidate.get("unchecked") or candidate.get("checks") or []
    detail = "; ".join(str(item) for item in parts[:3])
    return f"  - `{candidate['id']}` {candidate['kind']} [{verdict}] recall: {recall or '-'}" + (f" | {detail}" if detail else "")


def _describe_fact(fact: Dict[str, Any]) -> str:
    """把一条操作事实渲染成一行，带上可供核对的属性与证据位置。"""
    details = []
    for key, label in (
        ("hash", "hash"), ("key_bits", "key"), ("table_elem_bits", "table"), ("masks", "mask"), ("first_access", "first"),
        ("element_bits", "element"), ("compare", "compare"), ("result_use", "result"), ("length_shifts", "length-shift"),
        ("write_back", "write"), ("targets", "targets"), ("dispatch_sites", "dispatch"),
    ):
        if key in fact:
            details.append(f"{label}={fact[key]}")
    extra = []
    if fact.get("bound") == "unknown":
        extra.append("bound unknown")
    for key in ("bit_order", "residual_bits"):
        if fact.get(key) == "unknown":
            extra.append(f"{key.replace('_', ' ')} unknown")
    return "- **Operation** `{0}`: {1} (evidence {2}){3}".format(
        fact["operation"],
        ", ".join(details),
        ",".join(fact.get("evidence", [])[:6]),
        f" | unchecked: {', '.join(extra)}" if extra else "",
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
    if doc.get("references"):
        lines.append("## Go References (read the file range only when a region needs it)")
        for key, reference in sorted(doc["references"].items()):
            receiver = f"{reference['receiver']}." if reference.get("receiver") else ""
            lines.append(f"- `{reference['file']}:{reference['lines'][0]}-{reference['lines'][1]}` `{receiver}{reference['func']}`")
        lines.append("")
    for b in doc["briefs"]:
        fp = b["fingerprints"]
        gh = b["go_host"]
        lines.append(f"## `{b['symbol']}` ({b['file']}:{b['line']})")
        lines.append(f"- **Go Signature**: `{gh['signature'] or 'undeclared'}` (`{gh['package']}` / `{gh['file']}`)")
        if b["go_references"]:
            refs = "; ".join(
                f"`{r['function']}` [{','.join(r['relation'])} via {','.join(r['via'])}]" for r in b["go_references"][:6]
            )
            lines.append(f"- **Go References**: {refs}")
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
        lines.append(
            f"- **Fingerprints**: ISA=`{','.join(fp['isa_tags'])}` | "
            f"blocks={fp['block_count']} insns={fp['instruction_count']} loops={fp['natural_loop_count']} "
            f"early_exit={fp['has_early_exit']} indirect_jmp={fp['has_indirect_jump']} | mem=`{fp['memory_pattern']}`"
        )
        if fp["magic_constants"]:
            mc = ", ".join(f"{m['meaning']}({m['value']})" for m in fp["magic_constants"])
            lines.append(f"- **Magic Constants**: {mc}")
        sinks = b["sinks"]
        lines.append(
            f"- **Observable writes**: ABI returns={sinks['abi_return_count']} state writes={sinks['state_write_count']} "
            f"through params {sinks['state_write_params']} unattributed={sinks['unattributed_state_writes']}"
        )
        for fact in b["operations"]:
            lines.append(_describe_fact(fact))
        if b["gaps"]["count"]:
            where = ", ".join(f"{item['at']} {item['reason']}" for item in b["gaps"]["items"][:3])
            lines.append(f"- **Analysis gaps** ({b['gaps']['count']}): {where} — conclusions that depend on these instructions are unverified")
        if b["regions"]:
            lines.append(f"- **Key regions** ({len(b['regions'])} of {b['region_count']} loops):")
            for region in b["regions"]:
                lines.append(
                    f"  - `{region['id']}` blocks={region['blocks']} insns={region['instructions']} nested={region['nested']} "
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
                f"({srcs}) — signature and effects verified; compile via `c2plan9.py`, still run the differential"
            )
        lines.append(f"- **Candidates** ({len(b['candidates'])}):")
        lines.extend(_describe_candidate(candidate) for candidate in b["candidates"])
        sp = b.get("simd_profile") or {}
        if sp.get("amd64_idioms"):
            lines.append(f"- **SIMD Profile**: strategy=`{sp.get('refactor_strategy', 'scalar-or-eval')}` idioms=`{','.join(sp['amd64_idioms'])}`")
        if b.get("upstream_c_source"):
            ucs = b["upstream_c_source"]
            loc = f"{ucs.get('file')}:{ucs.get('line')}" if ucs.get("line") else str(ucs.get("file"))
            lines.append(f"- **Upstream C Source**: `{loc}` (`{ucs.get('func') or '-'}` | kind=`{ucs.get('kind')}`, confidence=`{ucs.get('confidence')}`)")
        lines.append(f"- **Migration Route**: `{b.get('migration_route', 'c2plan9-isa-synthesize')}` | {b.get('migration_reason', '')}")
        lines.append("")
    return "\n".join(lines)


def query_region(cpg: Dict[str, Any], name: str, region: Optional[str]) -> str:
    """按函数名或 ID（加可选区域 ID）列出指令、每条指令的前驱定义与后继使用，以及区域出口和宿主位置。"""
    functions = cpg.get("functions", [])
    fn = next(
        (item for item in functions if name in (item["id"], item.get("name"), str(item.get("name")).lstrip("·"))),
        None,
    )
    if fn is None:
        raise ValueError(f"function not found: {name}")
    flow = ValueFlow(cpg) if cpg.get("edges") is not None else ValueFlow({"edges": []})
    host = next((item for item in cpg.get("go_hosts", []) if fn["id"] in (item.get("assembly") or [])), {})
    analysis = plan9_regions.analyze(fn, flow, host.get("frame"))
    ff = plan9_regions.FunctionFlow(fn, flow)
    lines = [f"function {fn['id']}", f"host {host.get('file', '')}:{host.get('line', 0)} signature {host.get('signature', '')}"]
    available = [item["id"].rsplit("/", 1)[-1] for item in analysis["regions"]]
    if region is None:
        lines.append("loops: " + ", ".join(available))
        lines.append("slices: " + ", ".join(f"slice-{fact['operation']}" for fact in analysis["facts"]))
        return "\n".join(lines)
    wanted = f"{fn['id']}/{region}"
    if region.startswith("slice-"):
        idents = []
        for fact in analysis["facts"]:
            if region == f"slice-{fact['operation']}":
                for piece in fact.get("slices", []):
                    idents.extend(f"{fn['id']}/{short}" for short in piece["instructions"])
    else:
        record = next((item for item in analysis["regions"] if item["id"] == wanted), None)
        if record is None:
            raise ValueError(f"region not found: {region}; available: {', '.join(available)}")
        idents = [ident for ident in record.get("instructions", []) if ident in ff.position]
        lines.append(f"region {region} header={record['header']} entries={record['entries']} exits={record['exits']}")
        lines.append(f"loop-carried={record['loop_carried']} source={record.get('source')}")
    if not idents:
        raise ValueError(f"region has no reachable instructions: {region}")
    lines.append(f"{'instruction':10s} {'line':6s} {'text':44s} definitions of reads -> uses of writes")
    for ident in sorted(set(idents), key=ff.position.get):
        ins = ff.code[ident]
        defined = ", ".join(
            f"{value}<={'/'.join(ff.short(d) for d in ff.defs(ident, value)[:3]) or 'entry'}"
            for value in ins["reads"] if ff.is_register(value)
        )
        used = ", ".join(f"{value}=>{'/'.join(ff.short(u) for u in ff.uses(ident, value)[:3])}" for value in ins["writes"] if ff.is_register(value))
        gaps = f"  ! {', '.join(ins['gaps'])}" if ins["gaps"] else ""
        lines.append(f"{ff.short(ident):10s} L{ins['line']:<5d} {ins['text'][:44]:44s} {defined[:90]:90s} {used[:70]}{gaps}")
    return "\n".join(lines)


def main() -> int:
    """命令行入口：读取 cpg.json 并写出函数摘要 JSON 或 Markdown，或按函数与区域查询指令明细。"""
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--cpg", required=True, type=Path, help="Path to plan9-cfg cpg.json")
    ap.add_argument("--project-root", type=Path, help="Project root (used to read Go reference snippets)")
    ap.add_argument("--output-json", type=Path, help="Write compact JSON briefs here")
    ap.add_argument("--output-md", type=Path, help="Write concise Markdown briefs here")
    ap.add_argument("--function", help="Query one function by name or ID instead of building briefs")
    ap.add_argument("--region", help="Region or slice ID to list with predecessor definitions (requires --function)")
    args = ap.parse_args()

    cpg = json.loads(args.cpg.read_text(encoding="utf-8"))
    if args.function:
        try:
            sys.stdout.write(query_region(cpg, args.function, args.region) + "\n")
        except ValueError as exc:
            ap.exit(1, f"{ap.prog}: {exc}\n")
        return 0
    if args.region:
        ap.error("--region requires --function")
    doc = build_briefs(cpg, args.project_root.resolve() if args.project_root else None)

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
