#!/usr/bin/env python3
"""Plan 9 ARM64 三库资产（原子库 / 算子库 / 优化库）的数据驱动注册、校验与匹配器。"""

import argparse
import csv
import json
from pathlib import Path
import re
import sys
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

BANNED_REPO_TOKENS = ("klauspost", "cespare", "bytedance", "minio")
REQUIRED_SCHEMA_VERSION = 1


def default_assets_dir() -> Path:
    """返回相对于本脚本定位的默认 `assets/plan9-arm64` 资产根目录。"""
    return Path(__file__).resolve().parent.parent / "assets" / "plan9-arm64"


def _load_json(path: Path) -> Any:
    """严格读取并解析单个 UTF-8 JSON 文件。"""
    return json.loads(path.read_text(encoding="utf-8"))


def _parse_int_literal(raw: Any) -> Optional[int]:
    """将整型或十六进制/十进制整数字符串（可带 u/l 后缀）解析为 int，排除 bool。"""
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw
    if not isinstance(raw, str):
        return None
    s = raw.strip().rstrip("uUlL")
    try:
        return int(s, 0)
    except ValueError:
        return None


def _count_csv_rows(csv_path: Path) -> int:
    """统计 CSV 除表头外的数据行数；文件不存在时返回 0。"""
    if not csv_path.is_file():
        return 0
    with csv_path.open("r", encoding="utf-8", errors="ignore", newline="") as f:
        rows = list(csv.reader(f))
    return max(0, len(rows) - 1)


def _load_json_entries(
    directory: Path,
    base: Path,
    *,
    subdir_meta: bool = False,
    path_key: str = "_path",
    tolerate_errors: bool = False,
) -> Dict[str, Dict[str, Any]]:
    """按目录扫描 `*.json` 或 `<subdir>/meta.json` 并按 `id` 建索引，消除重复目录遍历。"""
    entries: Dict[str, Dict[str, Any]] = {}
    if not directory.is_dir():
        return entries
    if subdir_meta:
        targets = [
            (sub / "meta.json", sub if path_key == "_dir" else sub / "meta.json")
            for sub in sorted(directory.iterdir())
            if sub.is_dir() and (sub / "meta.json").is_file()
        ]
    else:
        targets = [(jf, jf) for jf in sorted(directory.glob("*.json"))]
    for json_file, rel_target in targets:
        try:
            doc = _load_json(json_file)
        except (OSError, ValueError):
            if tolerate_errors:
                continue
            raise
        if isinstance(doc, dict) and doc.get("id"):
            doc[path_key] = str(rel_target.relative_to(base))
            entries[doc["id"]] = doc
    return entries


def load_registry(assets_dir: Optional[Path] = None, tolerate_errors: bool = False) -> Dict[str, Any]:
    """加载三库全部元数据（原子、算子与优化项）；`tolerate_errors=True` 时跳过损坏 JSON。"""
    base = Path(assets_dir).resolve() if assets_dir else default_assets_dir()
    atoms_dir = base / "atoms"
    ops_dir = base / "operators"
    opt_dir = base / "optimizations"

    isa_csv = atoms_dir / "isa-mapping.csv"
    primitives = _load_json_entries(atoms_dir / "primitives", base, tolerate_errors=tolerate_errors)
    abi_patterns = _load_json_entries(
        atoms_dir / "abi-patterns", base, subdir_meta=True, path_key="_path", tolerate_errors=tolerate_errors
    )
    kernels = _load_json_entries(
        opt_dir / "kernels", base, subdir_meta=True, path_key="_dir", tolerate_errors=tolerate_errors
    )
    skeletons = _load_json_entries(
        opt_dir / "skeletons", base, subdir_meta=True, path_key="_dir", tolerate_errors=tolerate_errors
    )

    playbooks: Dict[str, Dict[str, Any]] = {}
    pb_idx = opt_dir / "playbooks" / "index.json"
    if pb_idx.is_file():
        try:
            pb_doc = _load_json(pb_idx)
        except (OSError, ValueError):
            if not tolerate_errors:
                raise
            pb_doc = {}
        if isinstance(pb_doc, dict):
            for pb in pb_doc.get("playbooks", []):
                if isinstance(pb, dict) and pb.get("id"):
                    pb["_path"] = f"optimizations/playbooks/{pb.get('file', '')}"
                    playbooks[pb["id"]] = pb

    operators = _load_json_entries(ops_dir, base, tolerate_errors=tolerate_errors)

    return {
        "base_dir": str(base),
        "atoms": {
            "isa_mapping_csv": str(isa_csv.relative_to(base)) if isa_csv.is_file() else None,
            "isa_mapping_rows": _count_csv_rows(isa_csv),
            "primitives": primitives,
            "abi_patterns": abi_patterns,
        },
        "operators": operators,
        "optimizations": {
            "kernels": kernels,
            "skeletons": skeletons,
            "playbooks": playbooks,
            "backlog_md": "optimizations/BACKLOG.md" if (opt_dir / "BACKLOG.md").is_file() else None,
        },
    }


def collect_magic_constants(registry: Dict[str, Any]) -> Dict[int, str]:
    """汇总算子库与调优手册中声明的全部魔数常量，返回 `{整数值: 语义说明}`。"""
    table: Dict[int, str] = {}
    sources: List[Dict[str, Any]] = list((registry.get("operators") or {}).values())
    sources.extend((registry.get("optimizations") or {}).get("playbooks", {}).values())
    for item in sources:
        rules = item.get("match_rules") or {}
        mc = rules.get("magic_constants") or {}
        if not isinstance(mc, dict):
            continue
        for raw_val, meaning in mc.items():
            ival = _parse_int_literal(raw_val)
            if ival is not None and isinstance(meaning, str) and meaning:
                table.setdefault(ival, meaning)
    return table


def _collect_rule_reasons(
    rules: Dict[str, Any],
    name_l: str,
    fn_l: str,
    isa_tags: Set[str],
    amd64_signals: Set[str],
    magic_names: Set[str],
    opcodes: Set[str],
    has_simd: bool,
    loop_count: int,
    allow_signal_only: bool,
) -> Optional[Tuple[List[str], List[str], bool]]:
    """按声明式规则收集正向命中原因，返回 `(原因列表, 魔数命中列表, 是否强特征命中)` 或 None。"""
    reasons: List[str] = []
    magic_hits = [
        sub for sub in (rules.get("magic_constant_substrings") or [])
        if any(sub in m for m in magic_names)
    ]
    if magic_hits:
        reasons.append(f"magic:{','.join(magic_hits)}")

    isa_hits = [t for t in (rules.get("isa_tags_any") or []) if t in isa_tags]
    if isa_hits:
        reasons.append(f"isa:{','.join(isa_hits)}")

    op_hits = [op for op in (rules.get("opcodes_any") or []) if op.upper() in opcodes]
    if op_hits:
        reasons.append(f"opcode:{','.join(op_hits[:3])}")

    regex_hit = False
    for pat in rules.get("regex_any") or []:
        try:
            if re.search(pat, name_l, re.I):
                regex_hit = True
                reasons.append(f"regex:{pat}")
                break
        except re.error:
            pass

    tok_hits = [t for t in (rules.get("name_tokens") or []) if t.lower() in name_l]
    if tok_hits:
        reasons.append(f"name:{','.join(tok_hits)}")

    soft_hits: List[str] = []
    if has_simd or loop_count > 0:
        soft_hits = [t for t in (rules.get("soft_name_tokens_with_simd_or_loop") or []) if t.lower() in name_l]
        if soft_hits:
            reasons.append(f"soft:{','.join(soft_hits)}")

    for pair in rules.get("require_all_tokens") or rules.get("also_if_all_in_name") or []:
        if pair and all(p.lower() in name_l for p in pair):
            reasons.append(f"pair:{'+'.join(pair)}")

    req_magic_or_name = rules.get("require_magic_or_name_tokens") or []
    if req_magic_or_name:
        if not (magic_hits or any(t.lower() in name_l for t in req_magic_or_name)):
            return None
        fn_gate = rules.get("fn_name_tokens_or_suffix") or {}
        if fn_gate:
            fn_tok_ok = any(t.lower() in fn_l for t in (fn_gate.get("tokens") or []))
            fn_sfx_ok = any(fn_l.endswith(s.lower()) for s in (fn_gate.get("suffixes") or []))
            if not (fn_tok_ok or fn_sfx_ok):
                return None
            reasons.append("fn-gate")

    if allow_signal_only:
        sig_hits = [s for s in (rules.get("amd64_signals_any") or []) if s in amd64_signals]
        if sig_hits:
            reasons.append(f"signal:{','.join(sig_hits)}")

    if not reasons:
        return None
    strong = bool(
        magic_hits or tok_hits or soft_hits or isa_hits or op_hits or regex_hit
        or req_magic_or_name or any(r.startswith("pair:") for r in reasons)
    )
    return reasons, magic_hits, strong


def _is_rule_excluded(
    rules: Dict[str, Any],
    name_l: str,
    fn_l: str,
    isa_tags: Set[str],
    magic_names: Set[str],
    magic_hits: List[str],
    reasons: List[str],
) -> bool:
    """检查函数特征是否命中规则中的负向排除条件（含 LZ77 仅 CRC32 标签特例）。"""
    excl_magic = any(sub in m for sub in (rules.get("exclude_magic_substrings") or []) for m in magic_names)
    excl_isa = any(t in isa_tags for t in (rules.get("exclude_isa_tags") or []))
    excl_fn = any(t.lower() in fn_l for t in (rules.get("exclude_fn_tokens") or []))
    excl_name = any(t.lower() in name_l for t in (rules.get("exclude_name_tokens") or []))

    # LZ77 类函数里仅出现 CRC32 指令标签时不误判为独立 CRC32 校验算子。
    excl_only_crc = rules.get("exclude_name_if_only_crc32_tag") or []
    if excl_only_crc and any(t.lower() in name_l for t in excl_only_crc):
        if not [r for r in reasons if r != "isa:CRC32"]:
            return True

    if excl_magic or excl_isa or excl_fn:
        return True
    if excl_name and not (magic_hits and rules.get("magic_bypasses_exclude")):
        return True
    return False


def _eval_match_rules(
    rules: Dict[str, Any],
    name_l: str,
    fn_l: str,
    isa_tags: Set[str],
    amd64_signals: Set[str],
    magic_names: Set[str],
    opcodes: Set[str],
    has_simd: bool,
    loop_count: int,
    allow_signal_only: bool = True,
) -> Tuple[bool, int, List[str]]:
    """根据声明式 `match_rules` 评估单个算子或手册是否命中，返回 `(命中, 分数, 原因)`。"""
    if not rules:
        return False, 0, []
    collected = _collect_rule_reasons(
        rules, name_l, fn_l, isa_tags, amd64_signals, magic_names, opcodes, has_simd, loop_count, allow_signal_only
    )
    if collected is None:
        return False, 0, []
    reasons, magic_hits, strong = collected
    if _is_rule_excluded(rules, name_l, fn_l, isa_tags, magic_names, magic_hits, reasons):
        return False, 0, []
    base_prio = int(rules.get("priority", 50))
    score = base_prio + (50 if magic_hits else 0) + (20 if strong else -30)
    return True, score, reasons


def _recommend_tiers(
    matched_kernel: Optional[Dict[str, Any]],
    matched_playbooks: List[str],
    isa_tags: Set[str],
    loop_count: int,
    insn_count: int,
    has_indirect_jump: bool,
) -> List[str]:
    """依据命中的内核元数据、手册与 ISA 特征推荐候选优化档位顺序。"""
    if matched_kernel:
        kmeta = matched_kernel.get("_kernel_meta") or {}
        order = list(kmeta.get("default_tier_order") or [])
        if order:
            return order
    has_simd = any(t in ("SSE", "AVX2", "AVX512") for t in isa_tags)
    if any(p in ("huffman-bitstream-decode", "multi-state-entropy-sequence") for p in matched_playbooks):
        return ["scalar", "neon"]
    if "AES_CRYPTO" in isa_tags or "CRC32" in isa_tags:
        return ["scalar+hw-ext", "neon"]
    if has_simd or (loop_count > 0 and insn_count > 25 and not has_indirect_jump):
        return ["scalar", "neon", "sve"]
    return ["scalar"]


def _collect_operator_hits(
    operators: Dict[str, Dict[str, Any]],
    name_l: str,
    fn_l: str,
    isa_tags: Set[str],
    amd64_signals: Set[str],
    magic_names: Set[str],
    opcodes: Set[str],
    has_simd: bool,
    loop_count: int,
) -> Tuple[List[Tuple[int, str, Dict[str, Any], List[str]]], List[Tuple[int, str, Dict[str, Any], List[str]]], List[Tuple[int, str, List[str]]]]:
    """遍历算子库并按 kernel / skeleton / backlog 三类归集并排序命中条目。"""
    kernel_hits: List[Tuple[int, str, Dict[str, Any], List[str]]] = []
    skeleton_hits: List[Tuple[int, str, Dict[str, Any], List[str]]] = []
    backlog_hits: List[Tuple[int, str, List[str]]] = []

    for oid, op in operators.items():
        fam = op.get("family")
        status = op.get("optimization_status")
        ok, score, reasons = _eval_match_rules(
            op.get("match_rules") or {},
            name_l, fn_l, isa_tags, amd64_signals, magic_names, opcodes, has_simd, loop_count,
            allow_signal_only=(fam == "skeleton"),
        )
        if not ok:
            continue
        if fam == "kernel" and status == "implemented":
            kernel_hits.append((score, oid, op, reasons))
        elif fam == "skeleton" and status == "implemented":
            skeleton_hits.append((score, oid, op, reasons))
        elif status == "backlog":
            backlog_hits.append((score, oid, reasons))

    kernel_hits.sort(key=lambda x: (-x[0], x[1]))
    skeleton_hits.sort(key=lambda x: (-x[0], x[1]))
    backlog_hits.sort(key=lambda x: (-x[0], x[1]))
    return kernel_hits, skeleton_hits, backlog_hits


def _eval_playbooks(
    playbooks: Dict[str, Dict[str, Any]],
    name_l: str,
    fn_l: str,
    isa_tags: Set[str],
    amd64_signals: Set[str],
    magic_names: Set[str],
    opcodes: Set[str],
    has_simd: bool,
    loop_count: int,
) -> List[str]:
    """评估命中的领域调优手册，并补充 SIMD 函数的声明式兜底手册。"""
    pb_hits: List[str] = []
    for pid, pb in playbooks.items():
        ok, _, _ = _eval_match_rules(
            pb.get("match_rules") or {},
            name_l, fn_l, isa_tags, amd64_signals, magic_names, opcodes, has_simd, loop_count,
            allow_signal_only=False,
        )
        if ok:
            pb_hits.append(pid)
    if has_simd:
        for pid, pb in playbooks.items():
            if pid in pb_hits:
                continue
            excl_domains = set((pb.get("match_rules") or {}).get("fallback_when_simd_unless_domains") or [])
            if excl_domains and not any(d in pb_hits for d in excl_domains):
                pb_hits.append(pid)
    return pb_hits


def _select_migration_route(
    matched_kernel_id: Optional[str],
    skeleton_hits: List[Tuple[int, str, Dict[str, Any], List[str]]],
    short_scalar: bool,
    insn_count: int,
    fn_info: Dict[str, Any],
) -> Tuple[str, str]:
    """根据命中结果与上下文证据确定主迁移路线及可读原因。"""
    ucs = fn_info.get("upstream_c_source") or {}
    fallback = fn_info.get("pure_go_fallback")
    if matched_kernel_id:
        return "standard-kernel", f"Matched asset kernel {matched_kernel_id}; compile via c2plan9.py"
    if ucs.get("file") and ucs.get("confidence") in ("high", "medium"):
        return "upstream-c", f"Found upstream C source `{ucs['file']}` ({ucs.get('kind', 'portable-c')}); adapt for c2plan9.py"
    if short_scalar:
        return "short-scalar-plan9", f"Short scalar leaf ({insn_count} insns); direct Plan 9 ARM64 or c2plan9 scalar C"
    if skeleton_hits:
        top_skel = skeleton_hits[0][1]
        return "c2plan9-skeleton", f"Matched skeleton `{top_skel}` with atoms; parameterize C and compile via c2plan9.py"
    if fallback:
        return "go-pure-fallback", f"Translate pure-Go oracle `{fallback.get('file', '')}` to freestanding C using atoms and compile via c2plan9.py"
    return "c2plan9-isa-synthesize", "Synthesize freestanding C from amd64 CFG, atoms/isa-mapping.csv, and atoms/primitives/, then compile via c2plan9.py"


def match_function(fn_info: Dict[str, Any], registry: Dict[str, Any]) -> Dict[str, Any]:
    """将解析出的 amd64 Plan 9 函数特征字典与三库资产匹配，输出路线、档位与关联资产。"""
    go_name = str(fn_info.get("go_name") or fn_info.get("symbol") or "").lstrip("·")
    pkg_name = str(fn_info.get("pkg_name") or "")
    name_l = f"{pkg_name}.{go_name}".lower()
    fn_l = go_name.lower()
    isa_tags: Set[str] = set(fn_info.get("isa_tags") or [])
    amd64_signals: Set[str] = set(fn_info.get("amd64_signals") or [])
    magic_list = fn_info.get("magic_constants") or []
    magic_names: Set[str] = {str(m.get("meaning") or "") for m in magic_list if isinstance(m, dict) and m.get("meaning")}
    opcodes: Set[str] = {str(op).upper() for op in (fn_info.get("opcodes") or [])}
    loop_count = int(fn_info.get("natural_loop_count") or 0)
    insn_count = int(fn_info.get("instruction_count") or 0)
    has_indirect_jump = bool(fn_info.get("has_indirect_jump"))
    has_calls = bool(fn_info.get("has_calls"))
    has_simd = any(t in ("SSE", "AVX2", "AVX512") for t in isa_tags)
    gc_writes = fn_info.get("gc_pointer_writes") or []

    opts = registry.get("optimizations") or {}
    kernels = opts.get("kernels") or {}
    playbooks = opts.get("playbooks") or {}
    operators = registry.get("operators") or {}

    kernel_hits, skeleton_hits, backlog_hits = _collect_operator_hits(
        operators, name_l, fn_l, isa_tags, amd64_signals, magic_names, opcodes, has_simd, loop_count
    )

    matched_kernel_id: Optional[str] = None
    std_sources: Optional[Dict[str, Any]] = None
    best_kernel_op: Optional[Dict[str, Any]] = None
    if kernel_hits:
        _, matched_kernel_id, best_kernel_op, _ = kernel_hits[0]
        kmeta = kernels.get(matched_kernel_id) or {}
        best_kernel_op = {**best_kernel_op, "_kernel_meta": kmeta}
        kdir = kmeta.get("_dir") or f"optimizations/kernels/{matched_kernel_id}"
        std_sources = {
            tname: {
                "src": f"{kdir}/{tinfo['src']}",
                "march": tinfo["march"],
                "no_vectorize": bool(tinfo.get("no_vectorize", False)),
                "requires": list(tinfo.get("requires") or []),
            }
            for tname, tinfo in (kmeta.get("tiers") or {}).items()
        }

    pb_hits = _eval_playbooks(
        playbooks, name_l, fn_l, isa_tags, amd64_signals, magic_names, opcodes, has_simd, loop_count
    )

    matched_atoms: List[str] = []
    for _, _, op, _ in kernel_hits[:1] + skeleton_hits[:2]:
        for a in op.get("uses_atoms") or []:
            if a not in matched_atoms:
                matched_atoms.append(a)
    for pid in pb_hits:
        for a in (playbooks.get(pid) or {}).get("uses_atoms") or []:
            if a not in matched_atoms:
                matched_atoms.append(a)

    short_scalar = insn_count <= 45 and not has_simd and not has_indirect_jump and not has_calls
    routes: List[str] = (
        [f"standard-kernel:{oid}" for _, oid, _, _ in kernel_hits]
        + [f"skeleton:{oid}" for _, oid, _, _ in skeleton_hits]
        + [f"playbook:{pid}" for pid in pb_hits]
    )
    if not routes:
        routes.append("short-scalar-plan9" if short_scalar else "c2plan9-isa-synthesize")
    if gc_writes:
        routes.insert(0, "WARN:move-gc-pointer-writes-to-go")

    tiers = _recommend_tiers(best_kernel_op, pb_hits, isa_tags, loop_count, insn_count, has_indirect_jump)
    m_route, m_reason = _select_migration_route(matched_kernel_id, skeleton_hits, short_scalar, insn_count, fn_info)

    return {
        "matched_operator": matched_kernel_id or (skeleton_hits[0][1] if skeleton_hits else None),
        "matched_standard_kernel": matched_kernel_id,
        "fast_path": bool(matched_kernel_id),
        "standard_kernel_sources": std_sources,
        "matched_skeletons": [oid for _, oid, _, _ in skeleton_hits],
        "matched_playbooks": pb_hits,
        "matched_backlog": [oid for _, oid, _ in backlog_hits[:3]],
        "matched_atoms": matched_atoms,
        "suggested_routes": routes,
        "recommended_tiers": tiers,
        "migration_route": m_route,
        "migration_reason": m_reason,
        "c_seed_route": m_route,
        "c_seed_reason": m_reason,
    }


def _validate_atoms(base: Path, check_json: Callable[[Path], Optional[Any]], errors: List[str]) -> None:
    """校验原子库结构：指令映射表、原语清单/头文件与 ABI 模板文件完整性。"""
    if not (base / "atoms" / "isa-mapping.csv").is_file():
        errors.append("Missing atoms/isa-mapping.csv")

    prim_dir = base / "atoms" / "primitives"
    if not prim_dir.is_dir():
        errors.append("Missing atoms/primitives/")
    else:
        for hf in sorted(prim_dir.glob("*.h")):
            if not hf.with_suffix(".json").is_file():
                errors.append(f"Missing primitive manifest for {hf.relative_to(base)}")
        for jf in sorted(prim_dir.glob("*.json")):
            doc = check_json(jf)
            if isinstance(doc, dict):
                if doc.get("id") != jf.stem:
                    errors.append(f"Primitive id `{doc.get('id')}` != filename stem `{jf.stem}`")
                hdr = doc.get("header")
                if not hdr or not (prim_dir / hdr).is_file():
                    errors.append(f"Primitive header `{hdr}` missing for {jf.name}")

    abi_dir = base / "atoms" / "abi-patterns"
    if not abi_dir.is_dir():
        errors.append("Missing atoms/abi-patterns/")
    else:
        for sub in sorted(abi_dir.iterdir()):
            if not sub.is_dir():
                continue
            meta = sub / "meta.json"
            if not meta.is_file():
                errors.append(f"Missing meta.json in {sub.relative_to(base)}")
                continue
            doc = check_json(meta)
            if isinstance(doc, dict):
                if doc.get("id") != sub.name:
                    errors.append(f"ABI pattern id `{doc.get('id')}` != dir `{sub.name}`")
                for f in doc.get("files") or []:
                    if not (sub / f).is_file():
                        errors.append(f"ABI pattern file missing: {sub.relative_to(base)}/{f}")


def _validate_optimizations(
    base: Path, check_json: Callable[[Path], Optional[Any]], errors: List[str]
) -> Tuple[Set[str], Set[str]]:
    """校验优化库（kernels / skeletons / playbooks）并返回已见内核与骨架算子集合。"""
    kernel_ops_seen: Set[str] = set()
    skel_ops_seen: Set[str] = set()

    for kind, parent_rel, op_bucket in (
        ("kernel", "optimizations/kernels", kernel_ops_seen),
        ("skeleton", "optimizations/skeletons", skel_ops_seen),
    ):
        pdir = base / parent_rel
        if not pdir.is_dir():
            errors.append(f"Missing {parent_rel}/")
            continue
        for sub in sorted(pdir.iterdir()):
            if not sub.is_dir():
                continue
            meta = sub / "meta.json"
            if not meta.is_file():
                errors.append(f"Missing meta.json in {sub.relative_to(base)}")
                continue
            doc = check_json(meta)
            if not isinstance(doc, dict):
                continue
            if doc.get("id") != sub.name:
                errors.append(f"{kind} id `{doc.get('id')}` != dir `{sub.name}`")
            op_bucket.add(doc.get("operator_id") or sub.name)
            for atom in doc.get("uses_atoms") or []:
                if not (base / atom).is_file():
                    errors.append(f"Missing atom `{atom}` referenced by {meta.relative_to(base)}")
            if kind == "kernel":
                for tname, tinfo in (doc.get("tiers") or {}).items():
                    src = tinfo.get("src") if isinstance(tinfo, dict) else None
                    if not src or not (sub / src).is_file():
                        errors.append(f"Missing kernel C source `{src}` for tier `{tname}` in {sub.relative_to(base)}")
                    if not (tinfo.get("march") if isinstance(tinfo, dict) else None):
                        errors.append(f"Missing kernel march for tier `{tname}` in {sub.relative_to(base)}")
            else:
                hdr = doc.get("header")
                if not hdr or not (sub / hdr).is_file():
                    errors.append(f"Missing skeleton header `{hdr}` in {sub.relative_to(base)}")

    pb_idx = base / "optimizations" / "playbooks" / "index.json"
    if not pb_idx.is_file():
        errors.append("Missing optimizations/playbooks/index.json")
    else:
        pb_doc = check_json(pb_idx)
        if isinstance(pb_doc, dict):
            for pb in pb_doc.get("playbooks") or []:
                pf = pb.get("file") if isinstance(pb, dict) else None
                if not pf or not (pb_idx.parent / pf).is_file():
                    errors.append(f"Missing playbook markdown `{pf}`")
                for atom in pb.get("uses_atoms") or []:
                    if not (base / atom).is_file():
                        errors.append(f"Playbook `{pb.get('id')}` missing atom `{atom}`")
    return kernel_ops_seen, skel_ops_seen


def _validate_operators(
    base: Path,
    check_json: Callable[[Path], Optional[Any]],
    kernel_ops_seen: Set[str],
    skel_ops_seen: Set[str],
    errors: List[str],
) -> None:
    """校验算子库 JSON 字段、别名单一性、引用可达性以及与内核/骨架目录的双向一致性。"""
    ops_dir = base / "operators"
    alias_owners: Dict[str, str] = {}
    implemented_kernels: Set[str] = set()
    implemented_skeletons: Set[str] = set()
    if not ops_dir.is_dir():
        errors.append("Missing operators/")
    else:
        for jf in sorted(ops_dir.glob("*.json")):
            doc = check_json(jf)
            if not isinstance(doc, dict):
                continue
            oid = doc.get("id")
            if oid != jf.stem:
                errors.append(f"Operator id `{oid}` != filename `{jf.stem}`")
            for key in [oid] + list(doc.get("aliases") or []):
                if key in alias_owners and alias_owners[key] != oid:
                    errors.append(f"Duplicate operator alias/id `{key}` in `{oid}` and `{alias_owners[key]}`")
                alias_owners[key] = str(oid)
            fam = doc.get("family")
            status = doc.get("optimization_status")
            ref = doc.get("optimization_ref")
            if fam not in ("kernel", "skeleton", "contract-only"):
                errors.append(f"Invalid family `{fam}` in {jf.name}")
            if status not in ("implemented", "backlog"):
                errors.append(f"Invalid optimization_status `{status}` in {jf.name}")
            if status == "implemented":
                if not ref or not (base / ref / "meta.json").is_file():
                    errors.append(f"Implemented operator `{oid}` has missing optimization_ref `{ref}`")
                elif ref.startswith("optimizations/kernels/"):
                    implemented_kernels.add(oid)
                elif ref.startswith("optimizations/skeletons/"):
                    implemented_skeletons.add(oid)
            pb_ref = doc.get("playbook_ref")
            if pb_ref and not (base / pb_ref).is_file():
                errors.append(f"Operator `{oid}` missing playbook_ref `{pb_ref}`")
            for atom in doc.get("uses_atoms") or []:
                if not (base / atom).is_file():
                    errors.append(f"Operator `{oid}` missing atom `{atom}`")
            tc = doc.get("test_contract")
            if not isinstance(tc, dict) or not tc.get("differential_oracle"):
                errors.append(f"Operator `{oid}` missing test_contract.differential_oracle")
            for pat in (doc.get("match_rules") or {}).get("regex_any") or []:
                try:
                    re.compile(pat)
                except re.error as exc:
                    errors.append(f"Invalid regex `{pat}` in {jf.name}: {exc}")
        # 孤儿目录检查只在算子目录存在时有意义；目录缺失时只报缺失，不逐个罗列孤儿。
        for k in sorted(kernel_ops_seen - implemented_kernels):
            errors.append(f"Orphan kernel directory without implemented operator: `{k}`")
        for s in sorted(skel_ops_seen - implemented_skeletons):
            errors.append(f"Orphan skeleton directory without implemented operator: `{s}`")


def _scan_banned_tokens(base: Path, errors: List[str]) -> None:
    """严格模式下扫描三库文本资产，拦截硬编码开源项目名污染。"""
    for scan_root in (base / "atoms", base / "operators", base / "optimizations"):
        if not scan_root.exists():
            continue
        for fp in scan_root.rglob("*"):
            if not fp.is_file() or fp.suffix not in (".json", ".md", ".h", ".c", ".csv"):
                continue
            txt_l = fp.read_text(encoding="utf-8", errors="ignore").lower()
            for bad in BANNED_REPO_TOKENS:
                if bad in txt_l:
                    errors.append(f"Banned project token `{bad}` found in {fp.relative_to(base)}")


def validate_registry(assets_dir: Optional[Path] = None, strict: bool = False) -> Tuple[bool, List[str], Dict[str, Any]]:
    """校验三库资产的结构完整性、ID 双向一致性与交叉引用，返回 `(是否通过, 错误列表, 统计)`。"""
    base = Path(assets_dir).resolve() if assets_dir else default_assets_dir()
    errors: List[str] = []

    def _check_json_file(p: Path) -> Optional[Any]:
        """读取并检查单个资产 JSON 文件的语法与 schema_version。"""
        try:
            doc = _load_json(p)
        except (OSError, ValueError) as exc:
            errors.append(f"Invalid JSON in {p.relative_to(base)}: {exc}")
            return None
        if isinstance(doc, dict) and doc.get("schema_version") != REQUIRED_SCHEMA_VERSION:
            errors.append(f"Expected schema_version={REQUIRED_SCHEMA_VERSION} in {p.relative_to(base)}")
        return doc

    _validate_atoms(base, _check_json_file, errors)
    kernel_ops_seen, skel_ops_seen = _validate_optimizations(base, _check_json_file, errors)
    _validate_operators(base, _check_json_file, kernel_ops_seen, skel_ops_seen, errors)
    if strict:
        _scan_banned_tokens(base, errors)

    # 容错汇总统计，避免前文已登记损坏 JSON 时此处再次抛 JSONDecodeError 中断返回。
    reg = load_registry(base, tolerate_errors=True)
    stats = {
        "primitives": len(reg["atoms"]["primitives"]),
        "abi_patterns": len(reg["atoms"]["abi_patterns"]),
        "isa_mapping_rows": reg["atoms"]["isa_mapping_rows"],
        "operators_total": len(reg["operators"]),
        "operators_implemented": sum(1 for o in reg["operators"].values() if o.get("optimization_status") == "implemented"),
        "operators_backlog": sum(1 for o in reg["operators"].values() if o.get("optimization_status") == "backlog"),
        "kernels": len(reg["optimizations"]["kernels"]),
        "skeletons": len(reg["optimizations"]["skeletons"]),
        "playbooks": len(reg["optimizations"]["playbooks"]),
    }
    return len(errors) == 0, errors, stats


def _cmd_validate(assets_dir: Path, args: argparse.Namespace) -> int:
    """执行 validate 子命令并按 `--json` 输出校验结果。"""
    ok, errors, stats = validate_registry(assets_dir, strict=args.strict)
    payload = {"ok": ok, "error_count": len(errors), "errors": errors, "stats": stats}
    if args.json:
        sys.stdout.write(json.dumps(payload, indent=2, ensure_ascii=False) + "\n")
    else:
        print(f"validate ok={ok} errors={len(errors)} stats={json.dumps(stats)}")
        for e in errors:
            print(f"  ERROR: {e}", file=sys.stderr)
    return 0 if ok else 1


def _cmd_catalog(reg: Dict[str, Any], args: argparse.Namespace) -> int:
    """执行 catalog 子命令：按领域与实现状态过滤输出三库清单 JSON。"""
    ops = []
    for oid, doc in sorted(reg["operators"].items()):
        if args.domain and doc.get("domain") != args.domain:
            continue
        if args.status and doc.get("optimization_status") != args.status:
            continue
        ops.append({
            "id": oid,
            "aliases": doc.get("aliases") or [],
            "domain": doc.get("domain"),
            "family": doc.get("family"),
            "optimization_status": doc.get("optimization_status"),
            "optimization_ref": doc.get("optimization_ref"),
            "playbook_ref": doc.get("playbook_ref"),
        })
    payload = {
        "atoms": {
            "isa_mapping_rows": reg["atoms"]["isa_mapping_rows"],
            "primitives": sorted(reg["atoms"]["primitives"].keys()),
            "abi_patterns": sorted(reg["atoms"]["abi_patterns"].keys()),
        },
        "operators": ops,
        "optimizations": {
            "kernels": sorted(reg["optimizations"]["kernels"].keys()),
            "skeletons": sorted(reg["optimizations"]["skeletons"].keys()),
            "playbooks": sorted(reg["optimizations"]["playbooks"].keys()),
        },
    }
    sys.stdout.write(json.dumps(payload, indent=2, ensure_ascii=False) + "\n")
    return 0


def _cmd_match(reg: Dict[str, Any], args: argparse.Namespace) -> int:
    """执行 match 子命令：从 briefs JSON 或命令行特征参数匹配算子与手册。"""
    if args.brief_json:
        doc = _load_json(args.brief_json)
        results = []
        for b in doc.get("briefs") or [doc]:
            fp = b.get("fingerprints") or {}
            sp = b.get("simd_profile") or {}
            fn_info = {
                "symbol": b.get("symbol", ""),
                "go_name": (b.get("go_host") or {}).get("name") or b.get("symbol", ""),
                "pkg_name": (b.get("go_host") or {}).get("package", ""),
                "go_sig": (b.get("go_host") or {}).get("signature", ""),
                "isa_tags": fp.get("isa_tags") or [],
                "amd64_signals": sp.get("amd64_idioms") or [],
                "magic_constants": fp.get("magic_constants") or [],
                "opcodes": fp.get("opcodes") or [],
                "natural_loop_count": fp.get("natural_loop_count") or 0,
                "instruction_count": fp.get("instruction_count") or 0,
                "has_indirect_jump": fp.get("has_indirect_jump") or False,
                "has_calls": fp.get("has_calls") or False,
                "gc_pointer_writes": b.get("gc_pointer_writes") or [],
                "upstream_c_source": b.get("upstream_c_source"),
                "pure_go_fallback": b.get("pure_go_fallback"),
            }
            results.append({"symbol": b.get("symbol", ""), **match_function(fn_info, reg)})
        sys.stdout.write(json.dumps({"matches": results}, indent=2, ensure_ascii=False) + "\n")
        return 0

    fn_info = {
        "symbol": args.symbol or args.go_name,
        "go_name": args.go_name or args.symbol,
        "pkg_name": args.pkg_name,
        "go_sig": args.go_sig,
        "isa_tags": [s.strip() for s in args.isa_tags.split(",") if s.strip()],
        "amd64_signals": [s.strip() for s in args.amd64_signals.split(",") if s.strip()],
        "magic_constants": [{"meaning": m.strip(), "value": ""} for m in args.magic.split(",") if m.strip()],
        "opcodes": [s.strip() for s in args.opcodes.split(",") if s.strip()],
        "natural_loop_count": args.loops,
        "instruction_count": args.insns,
    }
    sys.stdout.write(json.dumps(match_function(fn_info, reg), indent=2, ensure_ascii=False) + "\n")
    return 0


def main() -> int:
    """命令行入口：解析参数并分发到 validate / catalog / match 子命令。"""
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--assets-dir", type=Path, default=default_assets_dir(), help="Path to assets/plan9-arm64")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_val = sub.add_parser("validate", help="Validate 3-library schema, files, and cross-references")
    p_val.add_argument("--strict", action="store_true", help="Also scan for banned project-specific names")
    p_val.add_argument("--json", action="store_true", help="Emit structured JSON output")

    p_cat = sub.add_parser("catalog", help="List atoms, operators, and optimizations")
    p_cat.add_argument("--domain", help="Filter operators by domain")
    p_cat.add_argument("--status", choices=["implemented", "backlog"], help="Filter operators by optimization_status")
    p_cat.add_argument("--json", action="store_true", help="Emit JSON catalog")

    p_mat = sub.add_parser("match", help="Match a function profile or briefs/cpg JSON against operators & playbooks")
    p_mat.add_argument("--brief-json", type=Path, help="Existing briefs.json to re-match")
    p_mat.add_argument("--symbol", default="", help="Assembly symbol or function name")
    p_mat.add_argument("--go-name", default="", help="Go function name")
    p_mat.add_argument("--pkg-name", default="", help="Go package name")
    p_mat.add_argument("--go-sig", default="", help="Go signature")
    p_mat.add_argument("--isa-tags", default="", help="Comma-separated ISA tags (e.g. AVX2,CRC32)")
    p_mat.add_argument("--amd64-signals", default="", help="Comma-separated amd64_idioms / signals")
    p_mat.add_argument("--magic", default="", help="Comma-separated magic meanings (e.g. CRC32C-Castagnoli)")
    p_mat.add_argument("--opcodes", default="", help="Comma-separated opcodes")
    p_mat.add_argument("--loops", type=int, default=0, help="Natural loop count")
    p_mat.add_argument("--insns", type=int, default=30, help="Instruction count")
    p_mat.add_argument("--json", action="store_true", help="Emit JSON output")

    args = ap.parse_args()
    assets_dir = args.assets_dir.resolve()
    if args.cmd == "validate":
        return _cmd_validate(assets_dir, args)
    reg = load_registry(assets_dir)
    if args.cmd == "catalog":
        return _cmd_catalog(reg, args)
    return _cmd_match(reg, args)


if __name__ == "__main__":
    raise SystemExit(main())
