"""从 AMD64 分析摘要选择 ARM64 迁移资产、参考来源与生成路线。"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from asset_registry import (
    ADDRESS_REVIEW, PLATFORM_REVIEW, REVIEW_ROUTES,
    annotate_variant_families, collect_magic_constants, finalize_variant_routes,
    fn_info_from_brief_row, match_function, weak_hint, weak_hint_kind,
)
from plan9_api import brief
from upstream_c_sniff import UpstreamScan

CANDIDATE_LIMIT = 10


def file_sources(project_root: Optional[Path]):
    """单轮按汇编文件记住结果，同目录多文件共享项目与目录扫描。"""
    if project_root is None:
        return None
    scan = UpstreamScan(project_root)

    @lru_cache(maxsize=None)
    def source(asm_rel):
        try:
            return scan.sniff(asm_rel)
        except (OSError, ValueError):
            return {"found": False}

    return source


def _resolve_upstream_c(row, go_name, source) -> Optional[Dict[str, Any]]:
    """只用精确符号匹配或唯一显式引用。"""
    asm_rel = row.get("file")
    if not asm_rel or source is None:
        return None
    sniff = source(asm_rel)
    sym_matches = sniff.get("symbol_matches") or {}
    sym_matches_clean = {k.lstrip("·"): v for k, v in sym_matches.items()}
    raw_sym = row.get("symbol", "")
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


def extract_magic_constants(immediates: List[int], magic_table: Dict[int, str]) -> List[Dict[str, Any]]:
    """匹配资产中声明的常量。先按 64 位无符号值查找，未命中时再试低 32 位。"""
    found = {}
    for value in immediates:
        for unsigned in (value & 0xFFFFFFFFFFFFFFFF, value & 0xFFFFFFFF):
            if unsigned in magic_table:
                found[unsigned] = magic_table[unsigned]
                break
    return [{"value": hex(k), "meaning": v} for k, v in sorted(found.items())]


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


def enrich(row: Dict[str, Any], registry: Dict[str, Any], source) -> None:
    """根据当前函数的源端证据补充常量含义、C 来源、候选与实施策略。"""
    fp = row["fingerprints"]
    magic_table = registry.get("magic_constants")
    if magic_table is None:
        magic_table = collect_magic_constants(registry)
    fp["magic_constants"] = extract_magic_constants(fp["immediates"], magic_table)
    go_name = row["go_host"]["name"] or row["symbol"].lstrip("·")
    row["upstream_c_source"] = _resolve_upstream_c(row, go_name, source)
    result, tiers, strategy = _match_and_strategize(fn_info_from_brief_row(row), registry)
    row.update(result)
    row["recommended_tiers"] = tiers
    row["standard_kernel_sources"] = result["standard_kernel_sources"] or {}
    row["simd_profile"]["refactor_strategy"] = strategy


def mark_skipped(row: Dict[str, Any]) -> None:
    """Populate empty migration routing metadata for skipped out-of-scope or hw-probe functions."""
    scope_status = row.get("scope_status", "out-of-scope")
    scope_reason = row.get("scope_reason") or scope_status
    (row.get("fingerprints") or {}).setdefault("magic_constants", [])
    row.update({
        "upstream_c_source": None,
        "matched_operator": None,
        "matched_standard_kernel": None,
        "fast_path": False,
        "standard_kernel_sources": {},
        "selected_kernel": None,
        "bindable": [],
        "manual_candidates": [],
        "pending_bindings": [],
        "advisory_sites": [],
        "binding_conflicts": {},
        "binding_facts": {},
        "pattern_sites": [],
        "pattern_kinds": [],
        "matched_skeletons": [],
        "matched_playbooks": [],
        "matched_backlog": [],
        "matched_atoms": [],
        "suggested_routes": [],
        "recommended_tiers": [],
        "migration_route": scope_status,
        "migration_reason": scope_reason,
        "c_seed_route": scope_status,
        "c_seed_reason": scope_reason,
        "candidates": [],
        "variant_role": scope_status,
        "skip_reason": scope_reason,
    })
    (row.get("simd_profile") or {})["refactor_strategy"] = scope_status


def finish(doc: Dict[str, Any]) -> None:
    """在所有函数完成初步匹配后按文件归组变体，生成供迁移计划校验的摘要。"""
    briefs = doc["briefs"]
    annotate_variant_families(briefs)
    finalize_variant_routes(briefs)
    distinct_primary = []
    seen_fam = set()
    for b in briefs:
        if b.get("variant_role") not in ("redundant-x86-tier", "out-of-scope", "hw-probe"):
            fam = b.get("variant_family") or b.get("symbol", "").lstrip("·")
            key = (b.get("file", ""), fam)
            if fam and key not in seen_fam:
                seen_fam.add(key)
                distinct_primary.append(fam)
    doc["distinct_primary_families"] = distinct_primary
    doc["schema_version"] = 6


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


def render_markdown(doc: Dict[str, Any]) -> str:
    """将函数摘要 JSON 渲染为供模型按需读取的精简 Markdown 文档。"""
    fams = doc.get("distinct_primary_families") or []
    lines = [
        f"# Plan 9 Function Briefs ({doc['function_count']} amd64 function(s))",
        f"- **Distinct Primary Families ({len(fams)})**: `{'`, `'.join(fams)}`" if fams else "- **Distinct Primary Families**: none",
        *brief.render_context(doc),
    ]
    for b in doc["briefs"]:
        fp = b["fingerprints"]
        gh = b["go_host"]
        lines.append(f"## `{b['symbol']}` ({b['file']}:{b['line']})")
        info = b.get("static_analysis") or {}
        if info:
            source_dir = Path(doc.get("analysis_dir") or ".") / info["directory"]
            lines.append(f"- Static analysis `{source_dir}/summary.json` ({info['status']}, gaps={info['gaps']})")
            if "residuals" in info:
                lines.append(f"- Matching `{info['directory']}/summary.json` (residual groups={info['residuals']})")
            if info.get("lifted"):
                lines.append(f"- Behavior view `{source_dir}/{info['lifted']}` "
                             "(one line per operation; read it after this summary)")
        # 完整函数 ID 可直接复制到 plan9_analyzer.py query --function。
        lines.append(f"- **Function ID**: `{b['function_id']}`")
        lines.append(f"- **Go Signature**: `{gh['signature'] or 'undeclared'}` (`{gh['package']}` / `{gh['file']}`)")
        if b.get("scope_status") in ("out-of-scope", "hw-probe"):
            lines.append(f"- **Scope**: `{b['scope_status']}` (`{b.get('scope_reason', '')}`), call status `{b['call_status']}`")
            for caller in b["callers"][:4]:
                prefix = f"[cross-pkg: {caller['package']}] " if caller.get("cross_package") else ""
                lines.append(f"- **Caller** {prefix}`{caller['function']}` `{caller.get('file', '')}` L{caller['line']}")
            for item in b["dispatch"][:3]:
                prefix = f"[cross-pkg: {item['package']}] " if item.get("cross_package") else ""
                lines.append(f"- **Dispatch** {prefix}via `{item['variable']}` in `{item['function']}` `{item.get('file', '')}` L{item['line']}")
            lines.append(f"- **Migration Route**: `{b.get('migration_route', b['scope_status'])}` | {b.get('migration_reason', '')}")
            lines.append("")
            continue
        if b["go_references"]:
            grouped: Dict[str, List[str]] = {}
            for r in b["go_references"]:
                label = "+".join(r.get("roles") or brief.reference_roles(r["relation"]))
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
        lines.append(brief.render_baseline(b))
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
            prefix = f"[cross-pkg: {caller['package']}] " if caller.get("cross_package") else ""
            lines.append(
                f"- **Caller** {prefix}`{caller['function']}` L{caller['line']}: guards=[{guards}] results=[{results}] "
                f"alternate={caller['alternate_calls'][:3]} after=[{after}]"
            )
        for item in b["dispatch"][:3]:
            prefix = f"[cross-pkg: {item['package']}] " if item.get("cross_package") else ""
            lines.append(
                f"- **Dispatch** {prefix}via variable `{item['variable']}` in `{item['function']}` L{item['line']}; "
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
                "and other build tags before treating the entry as unused. Never drop a migration target for this reason."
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
        lines.extend(brief.render_evidence(b, b.get("pattern_sites", ())))
        if b["gc_pointer_writes"]:
            lines.append(f"- **GC SAFETY ALERT**: {len(b['gc_pointer_writes'])} direct Go pointer field write(s). MUST move to Go host!")
        if b.get("variant_role") == "redundant-x86-tier":
            lines.append(f"- **Variant Role**: `redundant-x86-tier`. {b.get('skip_reason', '')}")
        elif b.get("variant_role") == "distinct-semantic-mode":
            lines.append(f"- **Variant Role**: `distinct-semantic-mode`. {b.get('keep_separate_reason', '')}")
        if b["fast_path"]:
            srcs = ", ".join(f"{t}={info['src']}" for t, info in (b.get("standard_kernel_sources") or {}).items())
            lines.append(
                f"- **FAST PATH (Operator Kernel)**: `{b.get('matched_standard_kernel', '')}` | tiers=`{', '.join(b['recommended_tiers'])}` "
                f"({srcs}). Signature, effects, exits and declared semantic conditions verified. "
                "Compile via `c2plan9.py` and run the differential."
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
        location = f"`{info['directory']}/matches.json`" if "residuals" in info else "`migration-briefs.json`"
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
