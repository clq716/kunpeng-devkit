#!/usr/bin/env python3
"""Dual-architecture (amd64 vs arm64) pairing, four-bucket classification,
cross-repo semantic clustering, and 10% variant triage engine.

Python 3.9+ stdlib only.
"""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import hashlib
import json
from pathlib import Path
import re
import sys
from typing import Any, Dict, List, Optional, Set, Tuple

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))

import batch_queue  # noqa: E402
import target_bridge  # noqa: E402

ARCH_SUFFIX_RE = re.compile(
    r"(?:_?)(?:amd64|x86_64|x86|sse2|sse3|ssse3|sse41|sse42|sse4|sse|avx512(?:vl|bw|dq|vbmi|vnni)?|avx2|avx|bmi2|bmi1|bmi|"
    r"arm64|aarch64|asimd|neon|sve2|sve|dotprod|crypto|pmull|sha3|crc32|hw|asm|"
    r"generic|purego|pure|noasm|fallback|scalar|ref|go)$",
    re.IGNORECASE,
)

AMD64_ISA_RULES: List[Tuple[str, re.Pattern[str]]] = [
    ("AVX512", re.compile(r"^(?:VP.*|V.*)(?:Z)?$|K(?:AND|OR|XOR|MOV|NOT|SHIFTL|SHIFTR)")),
    ("CRC32", re.compile(r"^CRC32[BWLQ]$")),
    ("AES_CRYPTO", re.compile(r"^(?:AES(?:ENC|DEC|IMC|KEYGEN).*|PCLMULQDQ|VPCLMULQDQ|SHA1.*|SHA256.*)$")),
    ("BMI", re.compile(r"^(?:TZCNT|LZCNT|POPCNT|SHRX|SHLX|SARX|BZHI|PEXT|PDEP|RORX|MULX|ADCX|ADOX)[LQ]?$")),
    ("ATOMIC_LOCK", re.compile(r"^(?:LOCK|MFENCE|SFENCE|LFENCE|XCHG[BWLQ]|CMPXCHG.*)$")),
    ("AVX2", re.compile(r"^V[A-Z0-9]+$")),
    ("SSE", re.compile(r"^(?:MOVO[UA]|MOVDQ[UA]|MOV[UA]P[SD]|PXOR|PANDN?|POR|PSHUF[BDW]|PMOVMSKB|PCMPEQ[BWDQ]|PCMPGT[BWDQ]|PADD[BWDQ]|PSUB[BWDQ]|PMUL.*|PMADD.*|PMAX.*|PMIN.*|PSRL.*|PSLL.*|PSRA.*)$")),
]

AMD64_IDIOM_RULES: List[Tuple[str, re.Pattern[str]]] = [
    ("mask_extract", re.compile(r"^(?:V?PMOVMSKB|KMOV[BWDQ]?)$")),
    ("byte_shuffle_lut", re.compile(r"^(?:V?PSHUFB|VPERM[BW])$")),
    ("bit_compress_pext", re.compile(r"^(?:(?:PEXT|PDEP)[LQ]?|VPCOMPRESS[BWDQ])$")),
    ("byte_compare_scan", re.compile(r"^(?:V?PCMPEQ[BWDQ]|V?PCMPGT[BWDQ]|VPCMPU?[BWDQ]|V?PCMP[EI]STR[IM])$")),
    ("carryless_mul", re.compile(r"^V?PCLMULQDQ$")),
    ("wide_mul_acc", re.compile(r"^(?:V?PMADD(?:WD|UBSW)|VPDP(?:BUSD|WSSD)S?|V?FMADD.*)$")),
    ("endian_bswap", re.compile(r"^(?:BSWAP[LQ]?|MOVBE[WLQ]?)$")),
    ("fp_vec_arith", re.compile(r"^(?:V?(?:ADD|SUB|MUL|DIV|MIN|MAX|SQRT)[SP][SD])$")),
    ("bitwise_vec_logic", re.compile(r"^(?:V?P(?:ANDN?|OR|XOR|TERNLOG)[BWDQ]?)$")),
    ("aes_sha_crypto", re.compile(r"^(?:V?AES.*|SHA(?:1|256|512).*)$")),
]

ARM64_ISA_RULES: List[Tuple[str, re.Pattern[str]]] = [
    ("SVE", re.compile(r"^(?:WHILE(?:LT|LE|LO|LS)|LD1[BHWD]|ST1[BHWD]|PTRUE|CNTB|CNTH|CNTW|CNTD|BRK[AB]|COMPACT|SPLICE|SV.*)$")),
    ("CRC32", re.compile(r"^CRC32C?[BHWX]$")),
    ("PMULL", re.compile(r"^V?PMULL2?$")),
    ("AES_CRYPTO", re.compile(r"^(?:AES[ED]|AESI?MC|SHA1.*|SHA256.*|SHA512.*)$")),
    ("SHA3", re.compile(r"^(?:EOR3|BCAX|XAR|RAX1)$")),
    ("DOTPROD", re.compile(r"^[US]DOT$")),
    ("ASIMD", re.compile(r"^(?:VLD[1-4]|VST[1-4]|V(?:ADD|SUB|MUL|AND|ORR|EOR|BIC|TBL|TBX|SHRN|UZP|ZIP|TRN|CNT|CMEQ|CMGT|CMHI|MAX|MIN|DUP|MOV|EXT|REV).*|FM[LA][SA])$")),
]

ARM64_IDIOM_RULES: List[Tuple[str, re.Pattern[str]]] = [
    ("shrn_mask_extract", re.compile(r"^(?:V?SHRN2?|RBIT)$")),
    ("tbl_lut", re.compile(r"^(?:V?TBL|V?TBX)$")),
    ("pmull_clmul", re.compile(r"^V?PMULL2?$")),
    ("crc32_hw", re.compile(r"^CRC32C?[BHWX]$")),
    ("dot_acc", re.compile(r"^[US]DOT$")),
    ("interleaved_ldst", re.compile(r"^V?(?:LD|ST)[234]$")),
    ("eor3_sha3", re.compile(r"^(?:EOR3|BCAX)$")),
    ("sve_predicated_loop", re.compile(r"^(?:WHILE(?:LT|LE|LO|LS)|PTRUE|CNTB)$")),
    ("rev_endian", re.compile(r"^(?:REV|REV16|REV32|REVW)$")),
    ("cnt_popcount", re.compile(r"^V?CNT$")),
]

GO_DISPATCH_ASSIGN_RE = re.compile(
    r"\b([a-zA-Z_][a-zA-Z0-9_]*)\s*=\s*([a-zA-Z_][a-zA-Z0-9_]*)\b"
)
GO_FUNC_DECL_RE = re.compile(
    r"^func\s+(?:\([^)]+\)\s+)?([a-zA-Z_][a-zA-Z0-9_]*)\s*\(([^)]*)\)\s*([^{/\n]*)",
    re.MULTILINE,
)
HEX_IMM_RE = re.compile(r"0x[0-9a-fA-F]{4,16}")


def normalize_symbol_family(name: str) -> str:
    clean = name.strip().lstrip("·").split(".")[-1]
    prev = None
    cur = clean
    while cur != prev and len(cur) > 2:
        prev = cur
        stripped = ARCH_SUFFIX_RE.sub("", cur).rstrip("_")
        if len(stripped) >= 2:
            cur = stripped
    return cur.lower() or clean.lower()


def normalize_go_sig_skeleton(go_sig: str) -> str:
    if not go_sig:
        return ""
    m = re.search(r"\(([^)]*)\)\s*(.*)$", go_sig.strip())
    if not m:
        return ""
    params_raw = m.group(1)
    ret_raw = m.group(2).strip()
    param_types: List[str] = []
    for part in params_raw.split(","):
        toks = part.strip().split()
        if not toks:
            continue
        t = toks[-1]
        if t.startswith("*") and t not in ("*byte", "*uint8", "*uint32", "*uint64", "*int64", "*float32", "*float64"):
            t = "*STRUCT"
        param_types.append(t)
    return f"({','.join(param_types)})->{ret_raw}"


def _extract_package_go_facts(repo_dir: Path, pkg_rel: str) -> Dict[str, Any]:
    pkg_dir = repo_dir if pkg_rel in ("", ".") else repo_dir / pkg_rel
    dispatch_map: Dict[str, Set[str]] = defaultdict(set)
    func_sigs: Dict[str, str] = {}
    fallbacks: Dict[str, Dict[str, Any]] = {}

    if not pkg_dir.is_dir():
        return {"dispatch_map": {}, "func_sigs": {}, "fallbacks": {}}

    for gf in sorted(pkg_dir.glob("*.go")):
        if gf.name.endswith("_test.go"):
            continue
        try:
            text = gf.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        is_fallback_file = bool(
            re.search(r"(?:generic|noasm|purego|ref|fallback)\.go$", gf.name, re.IGNORECASE)
        )
        for m in GO_FUNC_DECL_RE.finditer(text):
            fname = m.group(1)
            sig = f"func {fname}({m.group(2).strip()}) {m.group(3).strip()}".strip()
            func_sigs.setdefault(fname, sig)
            has_body = "{" in text[m.end() : m.end() + 40]
            if has_body and (is_fallback_file or re.search(r"(?:generic|purego|ref|fallback|scalar)$", fname, re.IGNORECASE)):
                fallbacks[normalize_symbol_family(fname)] = {
                    "name": fname,
                    "file": gf.relative_to(repo_dir).as_posix(),
                    "signature": sig,
                }
        for m in GO_DISPATCH_ASSIGN_RE.finditer(text):
            lhs, rhs = m.group(1), m.group(2)
            if lhs != rhs and not rhs[0].isdigit() and rhs not in ("true", "false", "nil"):
                dispatch_map[rhs].add(lhs)

    return {
        "dispatch_map": {k: sorted(v) for k, v in dispatch_map.items()},
        "func_sigs": func_sigs,
        "fallbacks": fallbacks,
    }


def _summarize_cpg_function(fn: Dict[str, Any], magic_map: Dict[int, str]) -> Dict[str, Any]:
    goarch = (fn.get("goarch") or "").lower()
    blocks = fn.get("blocks") or []
    edges = fn.get("edges") or []
    op_counts: Counter[str] = Counter()
    isa_tags: Set[str] = set()
    idioms: Set[str] = set()
    magic_hits: List[Dict[str, str]] = []
    seen_magics: Set[str] = set()
    total_insns = 0
    vec_insns = 0
    has_calls = False
    has_indirect_jump = False

    isa_rules = AMD64_ISA_RULES if goarch == "amd64" else ARM64_ISA_RULES
    idiom_rules = AMD64_IDIOM_RULES if goarch == "amd64" else ARM64_IDIOM_RULES

    for blk in blocks:
        for ins in blk.get("instructions") or []:
            total_insns += 1
            op = (ins.get("op") or "").upper()
            args = ins.get("args") or []
            arg_blob = " ".join(str(a) for a in args)
            if op:
                op_counts[op] += 1
            if op == "CALL":
                has_calls = True
            if goarch == "amd64":
                if re.search(r"\bZ\d+\b|\bK[0-7]\b", arg_blob):
                    isa_tags.add("AVX512")
                elif re.search(r"\bY\d+\b", arg_blob):
                    isa_tags.add("AVX2")
            for tag, pat in isa_rules:
                if pat.match(op):
                    isa_tags.add(tag)
            for iname, ipat in idiom_rules:
                if ipat.match(op):
                    idioms.add(iname)
            if isa_tags & {"SSE", "AVX2", "AVX512", "ASIMD", "SVE", "DOTPROD", "PMULL", "AES_CRYPTO"}:
                if any(pat.match(op) for _, pat in isa_rules):
                    vec_insns += 1
            for hm in HEX_IMM_RE.findall(arg_blob):
                try:
                    val = int(hm, 16)
                except ValueError:
                    continue
                if val in magic_map and hm.lower() not in seen_magics:
                    seen_magics.add(hm.lower())
                    magic_hits.append({"value": hm.lower(), "meaning": magic_map[val]})

    back_edges = 0
    block_order = {b.get("id"): idx for idx, b in enumerate(blocks)}
    for e in edges:
        kind = e.get("kind") or ""
        if "indirect" in kind or e.get("unresolved_reason"):
            has_indirect_jump = True
        src_i = block_order.get(e.get("from"), -1)
        dst_i = block_order.get(e.get("to"), -1)
        if dst_i >= 0 and src_i >= dst_i:
            back_edges += 1

    sym = (fn.get("name") or "").lstrip("·")
    file_rel = fn.get("file") or ""
    pkg_rel = str(Path(file_rel).parent).replace("\\", "/") if file_rel else "."

    return {
        "function_id": fn["id"],
        "symbol": sym,
        "goarch": goarch,
        "file": file_rel,
        "pkg_rel": pkg_rel,
        "line": fn.get("line", 0),
        "frame": fn.get("frame", ""),
        "instruction_count": total_insns,
        "vec_instruction_count": vec_insns,
        "block_count": len(blocks),
        "natural_loop_count": back_edges,
        "has_calls": has_calls,
        "has_indirect_jump": has_indirect_jump,
        "isa_tags": sorted(isa_tags),
        "idioms": sorted(idioms),
        "magic_constants": magic_hits,
        "top_opcodes": [op for op, _ in op_counts.most_common(12)],
        "opcodes": sorted(op_counts.keys()),
    }


def _classify_four_bucket(
    match_res: Dict[str, Any],
    amd64_fns: List[Dict[str, Any]],
    arm64_fns: List[Dict[str, Any]],
    registry: Dict[str, Any],
) -> Tuple[str, Optional[str]]:
    matched_op = match_res.get("matched_operator")
    if matched_op:
        op_doc = (registry.get("operators") or {}).get(matched_op, {})
        if op_doc.get("optimization_status") == "backlog":
            return "missing-optimization", f"Matched backlog operator '{matched_op}'"
        kernel_meta = (registry.get("optimizations", {}).get("kernels") or {}).get(matched_op)
        if kernel_meta and arm64_fns:
            existing_tiers = set((kernel_meta.get("tiers") or {}).keys())
            arm_tags = {t for f in arm64_fns for t in f.get("isa_tags", [])}
            if ("SVE" in arm_tags and "sve" not in existing_tiers) or (
                "DOTPROD" in arm_tags and "dotprod" not in existing_tiers
            ):
                return "better-arm64-tier", f"Repo has ARM64 tier {sorted(arm_tags)} not in '{matched_op}'"
        return "covered", None

    amd_ops = {op for f in amd64_fns for op in f.get("opcodes", [])}
    known_missing_atom_ops = {"VPCOMPRESSB", "VPCOMPRESSD", "VPCOMPRESSQ", "PEXT", "PDEP", "VPDPBUSD"}
    if amd_ops & known_missing_atom_ops:
        return "missing-atom", f"Contains advanced x86 opcodes: {sorted(amd_ops & known_missing_atom_ops)}"
    return "missing-operator", "No matching operator in 3-library registry"


def _compute_family_fingerprint(family: Dict[str, Any]) -> str:
    sig_skel = normalize_go_sig_skeleton(family.get("go_sig", ""))
    idioms = sorted(set(family.get("amd64_idioms", [])) | set(family.get("arm64_idioms", [])))
    magics = sorted({m["meaning"] for m in family.get("magic_constants", []) if m.get("meaning")})
    base_key = family.get("family_name", "")
    # Coarse key merges same algorithmic domain + idiom shape across repositories
    blob = json.dumps(
        {
            "family_root": re.sub(r"\d+$", "", base_key)[:24],
            "sig_skel": sig_skel,
            "idioms": idioms[:6],
            "magics": magics,
        },
        sort_keys=True,
    )
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


def _triage_intra_cluster_variants(members: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Classify the 10% difference across multiple repo implementations in a cluster."""
    if len(members) <= 1:
        m0 = members[0] if members else {}
        if m0.get("bucket") == "better-arm64-tier":
            return {
                "variant_triage": "perf_tier_upgrade",
                "reason": "Matches existing operator with superior ARM64 ISA tier (e.g. SVE/DotProd)",
                "recommended_action": "Upgrade or add tier in existing kernel and run 920B new-vs-old ABBA",
            }
        return {
            "variant_triage": "single_source",
            "reason": "Single repository instance in cluster",
            "recommended_action": "Abstract into generic kernel/skeleton/primitive per abstraction rules",
        }

    sigs = {normalize_go_sig_skeleton(m.get("go_sig", "")) for m in members if m.get("go_sig")}
    magic_sets = {
        tuple(sorted({x["meaning"] for x in m.get("magic_constants", [])})) for m in members
    }
    has_struct_ptr = any("*STRUCT" in s for s in sigs)
    arm_tiers = {t for m in members for t in m.get("arm64_isa_tags", [])}

    if len(magic_sets) > 1 and any(magic_sets):
        return {
            "variant_triage": "distinct_wire_format",
            "reason": f"Members use distinct magic constants/formats: {[list(s) for s in sorted(magic_sets)]}",
            "recommended_action": "Create sibling operators sharing atoms/primitives with mutually exclusive match_rules",
        }
    if has_struct_ptr or len(sigs) > 1:
        return {
            "variant_triage": "outer_codec_or_struct",
            "reason": f"Shared inner idioms with differing Go signatures/struct layouts: {sorted(sigs)}",
            "recommended_action": "Extract shared hot primitives/sub-kernels + 1 parameterized outer skeleton.h",
        }
    if len(arm_tiers) > 1 and ({"SVE", "DOTPROD", "PMULL", "SHA3"} & arm_tiers):
        return {
            "variant_triage": "perf_tier_upgrade",
            "reason": f"Equivalent signatures with multiple ARM64 optimization tiers: {sorted(arm_tiers)}",
            "recommended_action": "Keep single operator and adjudicate fastest ARM64 tier via 920B ABBA",
        }
    return {
        "variant_triage": "param_only",
        "reason": "Identical signature skeleton and core idioms; differences limited to constants/thresholds",
        "recommended_action": "Merge into 1 parameterized kernel/skeleton without creating duplicate operators",
    }


def _value_score(cluster: Dict[str, Any]) -> int:
    score = 0
    score += min(40, len(cluster["repos"]) * 12)
    if cluster["has_dual_arch"]:
        score += 30
    if cluster["has_pure_go_oracle"]:
        score += 20
    if cluster["primary_bucket"] == "missing-optimization":
        score += 25
    elif cluster["primary_bucket"] == "better-arm64-tier":
        score += 20
    elif cluster["primary_bucket"] == "missing-operator":
        score += 15
    elif cluster["primary_bucket"] == "missing-atom":
        score += 15
    elif cluster["primary_bucket"] == "covered":
        score -= 50
    if cluster.get("arm64_isa_tags"):
        if "SVE" in cluster["arm64_isa_tags"]:
            score += 10
        if "ASIMD" in cluster["arm64_isa_tags"] or "CRC32" in cluster["arm64_isa_tags"]:
            score += 5
    return score


def _score_and_classify_family(
    fam: Dict[str, Any],
    repo_fallback_pkg: str,
    registry: Dict[str, Any],
    asset_registry_mod: Any,
    match_inputs: Dict[str, Dict[str, Any]],
) -> Dict[str, Any]:
    amd_list = fam.get("amd64") or []
    arm_list = fam.get("arm64") or []
    amd_isa = sorted({t for f in amd_list for t in f.get("isa_tags", [])})
    arm_isa = sorted({t for f in arm_list for t in f.get("isa_tags", [])})
    amd_idioms = sorted({i for f in amd_list for i in f.get("idioms", [])})
    arm_idioms = sorted({i for f in arm_list for i in f.get("idioms", [])})
    amd_ops = sorted({o for f in amd_list for o in f.get("opcodes", [])})

    magics = []
    seen_m = set()
    for f in amd_list + arm_list:
        for m in f.get("magic_constants", []):
            if m["value"] not in seen_m:
                seen_m.add(m["value"])
                magics.append(m)

    rep = amd_list[0] if amd_list else (arm_list[0] if arm_list else {})
    pkg_rel = fam.get("pkg_rel") or "."
    fn_info = {
        "symbol": rep.get("symbol", fam["family_name"]),
        "go_name": fam["family_name"],
        "pkg_name": Path(pkg_rel).name if pkg_rel not in ("", ".") else repo_fallback_pkg,
        "go_sig": fam.get("go_sig", ""),
        "isa_tags": amd_isa,
        "amd64_signals": amd_idioms,
        "magic_constants": magics,
        "opcodes": amd_ops,
        "natural_loop_count": max((f.get("natural_loop_count", 0) for f in amd_list + arm_list), default=0),
        "instruction_count": max((f.get("instruction_count", 0) for f in amd_list + arm_list), default=0),
        "has_indirect_jump": any(f.get("has_indirect_jump", False) for f in amd_list + arm_list),
        "has_calls": any(f.get("has_calls", False) for f in amd_list + arm_list),
        "pure_go_fallback": fam.get("pure_go_fallback"),
    }
    # Never combine one variant's operation sites with another variant's signature or exits.
    profiles = [match_inputs.get(fn.get("function_id")) for fn in amd_list]
    if profiles and all(profiles):
        results = [asset_registry_mod.match_function(profile, registry) for profile in profiles]
        if len({item.get("matched_operator") for item in results}) == 1:
            match_res = results[0]
        else:
            match_res = {"matched_operator": None, "reason": "different AMD64 variant decisions"}
    else:
        # ARM64-only families and historical caches supply discovery hints only.
        match_res = asset_registry_mod.match_function(fn_info, registry)
    bucket, bucket_reason = _classify_four_bucket(match_res, amd_list, arm_list, registry)

    idiom_pairs = [
        {"amd64_idiom": a, "arm64_idioms": arm_idioms}
        for a in amd_idioms
        if arm_idioms
    ]
    fam_out = {
        **fam,
        "is_dual_arch": bool(amd_list and arm_list),
        "amd64_variant_count": len(amd_list),
        "arm64_variant_count": len(arm_list),
        "amd64_isa_tags": amd_isa,
        "arm64_isa_tags": arm_isa,
        "amd64_idioms": amd_idioms,
        "arm64_idioms": arm_idioms,
        "idiom_pairs": idiom_pairs,
        "magic_constants": magics,
        "match_result": match_res,
        "bucket": bucket,
        "bucket_reason": bucket_reason,
    }
    fam_out["family_key"] = _compute_family_fingerprint(fam_out)
    return fam_out


def _migration_inputs(scan_dir: Path, slug: str, asset_registry_mod: Any) -> Dict[str, Dict[str, Any]]:
    """Use the Skill's own function profile conversion, including verified sites and exits."""
    target = scan_dir / "matching" / slug
    path = target / "migration-briefs.json"
    index = json.loads((target / "index.json").read_text(encoding="utf-8"))
    raw = path.read_bytes()
    source = scan_dir / "analysis" / slug / "index.json"
    if (hashlib.sha256(raw).hexdigest() != index["briefs_sha256"]
            or hashlib.sha256(source.read_bytes()).hexdigest() != index["analysis_index_sha256"]):
        raise ValueError(f"Migration evidence changed for {slug}, rerun the scan and pair analysis")
    return {row["function_id"]: asset_registry_mod.fn_info_from_brief_row(row)
            for row in json.loads(raw)["briefs"]}


def _refresh_repo_from_cached_pair_diff(
    repo_entry: Dict[str, Any],
    work_dir: Path,
    registry: Dict[str, Any],
    asset_registry_mod: Any,
) -> Optional[Dict[str, Any]]:
    """Fast re-match using cached scans/<slug>/pair_diff.json without reloading cpg.json."""
    slug = repo_entry["slug"]
    pd_path = work_dir / "scans" / slug / "pair_diff.json"
    if not pd_path.is_file():
        return None
    cached = json.loads(pd_path.read_text(encoding="utf-8"))
    repo_name = repo_entry.get("name", slug)
    inputs = _migration_inputs(pd_path.parent, slug, asset_registry_mod) if cached.get("migration_inputs") else {}
    updated_families = [
        _score_and_classify_family(fam, repo_name, registry, asset_registry_mod, inputs)
        for fam in (cached.get("families") or [])
    ]
    cached["family_count"] = len(updated_families)
    cached["dual_arch_families"] = sum(1 for f in updated_families if f["is_dual_arch"])
    cached["covered_families"] = sum(1 for f in updated_families if f["bucket"] == "covered")
    cached["families"] = updated_families
    pd_path.write_text(json.dumps(cached, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return cached


def analyze_repo(
    repo_entry: Dict[str, Any],
    work_dir: Path,
    registry: Dict[str, Any],
    asset_registry_mod: Any,
) -> Optional[Dict[str, Any]]:
    slug = repo_entry["slug"]
    scan_dir = work_dir / "scans" / slug
    summary_file = scan_dir / "scan_summary.json"
    if not summary_file.is_file():
        return None
    summary = json.loads(summary_file.read_text(encoding="utf-8"))
    if summary.get("mode") == "no-asm":
        return None
    cfg_info = summary.get("plan9_cfg") or {}
    cpg_path_str = cfg_info.get("cpg")
    if not cpg_path_str or not Path(cpg_path_str).is_file():
        return None

    repo_dir = Path(repo_entry["path"]).resolve()
    inputs = {}
    if cfg_info.get("analysis_dir"):
        # The Skill validates the source index, CPG, input files and evidence before binding.
        matcher = target_bridge.load_python_module(
            "_kp_target_plan9_match", Path(asset_registry_mod.__file__).with_name("plan9_match.py")
        )
        matcher.match(scan_dir, Path("analysis") / slug, repo_dir)
        inputs = _migration_inputs(scan_dir, slug, asset_registry_mod)
    cpg = json.loads(Path(cpg_path_str).read_text(encoding="utf-8"))
    magic_map = asset_registry_mod.collect_magic_constants(registry)

    funcs_raw = cpg.get("functions") or []
    summarized = [_summarize_cpg_function(fn, magic_map) for fn in funcs_raw]

    pkg_facts_cache: Dict[str, Dict[str, Any]] = {}
    grouped: Dict[Tuple[str, str], Dict[str, Any]] = {}

    for fn in summarized:
        pkg_rel = fn["pkg_rel"]
        if pkg_rel not in pkg_facts_cache:
            pkg_facts_cache[pkg_rel] = _extract_package_go_facts(repo_dir, pkg_rel)
        pf = pkg_facts_cache[pkg_rel]
        dispatch_targets = pf["dispatch_map"].get(fn["symbol"], [])
        if dispatch_targets:
            fam_name = normalize_symbol_family(dispatch_targets[0])
        else:
            fam_name = normalize_symbol_family(fn["symbol"])

        key = (pkg_rel, fam_name)
        fam = grouped.setdefault(
            key,
            {
                "repo_slug": slug,
                "repo_name": repo_entry.get("name", slug),
                "go_module": repo_entry.get("go_module", ""),
                "pkg_rel": pkg_rel,
                "family_name": fam_name,
                "amd64": [],
                "arm64": [],
                "go_sig": "",
                "pure_go_fallback": pf["fallbacks"].get(fam_name),
            },
        )
        if fn["goarch"] == "amd64":
            fam["amd64"].append(fn)
        elif fn["goarch"] == "arm64":
            fam["arm64"].append(fn)
        if not fam["go_sig"] and fn["symbol"] in pf["func_sigs"]:
            fam["go_sig"] = pf["func_sigs"][fn["symbol"]]

    repo_name = repo_entry.get("name", slug)
    families = [
        _score_and_classify_family(fam, repo_name, registry, asset_registry_mod, inputs)
        for fam in grouped.values()
    ]

    pair_diff = {
        "schema_version": 1,
        "migration_inputs": bool(inputs),
        "slug": slug,
        "repo_name": repo_name,
        "go_module": repo_entry.get("go_module", ""),
        "mode": summary.get("mode"),
        "family_count": len(families),
        "dual_arch_families": sum(1 for f in families if f["is_dual_arch"]),
        "covered_families": sum(1 for f in families if f["bucket"] == "covered"),
        "families": families,
    }
    (scan_dir / "pair_diff.json").write_text(
        json.dumps(pair_diff, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    return pair_diff


def _maybe_prune_cpg_file(work_dir: Path, slug: str, min_bytes: int) -> int:
    scan_dir = work_dir / "scans" / slug
    source = json.loads((scan_dir / "scan_summary.json").read_text(encoding="utf-8"))
    directory = "cpg" if source["mode"] == "arm64-only" else "analysis"
    cpg_path = scan_dir / directory / slug / "cpg.json"
    if not cpg_path.is_file():
        return 0
    sz = cpg_path.stat().st_size
    if sz >= min_bytes:
        cpg_path.unlink()
        return sz
    return 0


def build_global_corpus(
    work_dir: Path,
    target_skill: Path,
    refresh_coverage: bool = False,
    prune_cpg: bool = False,
    prune_min_bytes: int = 5 * 1024 * 1024,
) -> Dict[str, Any]:
    asset_reg_mod = target_bridge.import_asset_registry(target_skill)
    registry = asset_reg_mod.load_registry(target_bridge.target_assets_dir(target_skill))
    manifest = batch_queue.load_manifest(work_dir)

    repo_diffs: List[Dict[str, Any]] = []
    clusters_by_key: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    used_cache_repos = 0
    pruned_cpg_files = 0
    pruned_cpg_bytes = 0

    for r in manifest["repos"]:
        if r.get("status") not in ("scanned", "distilled", "verified", "staged", "merged"):
            continue
        pd: Optional[Dict[str, Any]] = None
        if refresh_coverage:
            pd = _refresh_repo_from_cached_pair_diff(r, work_dir, registry, asset_reg_mod)
            if pd is not None:
                used_cache_repos += 1
        if pd is None:
            pd = analyze_repo(r, work_dir, registry, asset_reg_mod)
        if pd:
            repo_diffs.append(pd)
            for fam in pd["families"]:
                clusters_by_key[fam["family_key"]].append(fam)
            if prune_cpg:
                freed = _maybe_prune_cpg_file(work_dir, r["slug"], prune_min_bytes)
                if freed > 0:
                    pruned_cpg_files += 1
                    pruned_cpg_bytes += freed

    clusters: List[Dict[str, Any]] = []
    bucket_counts: Counter[str] = Counter()

    for fkey, members in clusters_by_key.items():
        repos = sorted({m["repo_slug"] for m in members})
        bucket_tally = Counter(m["bucket"] for m in members)
        primary_bucket = bucket_tally.most_common(1)[0][0]
        bucket_counts[primary_bucket] += 1

        # Select top 1-2 representative exemplar implementations (dual-arch + pure-Go oracle first)
        ranked_members = sorted(
            members,
            key=lambda m: (
                int(m["is_dual_arch"]),
                int(bool(m.get("pure_go_fallback"))),
                len(m.get("arm64_isa_tags", [])),
                len(m.get("amd64_isa_tags", [])),
            ),
            reverse=True,
        )
        triage = _triage_intra_cluster_variants(members)
        cluster_doc = {
            "cluster_id": f"{ranked_members[0]['family_name']}-{fkey[:8]}",
            "family_key": fkey,
            "representative_name": ranked_members[0]["family_name"],
            "repos": repos,
            "repo_count": len(repos),
            "member_count": len(members),
            "primary_bucket": primary_bucket,
            "matched_operator": ranked_members[0]["match_result"].get("matched_operator"),
            "has_dual_arch": any(m["is_dual_arch"] for m in members),
            "has_pure_go_oracle": any(bool(m.get("pure_go_fallback")) for m in members),
            "amd64_isa_tags": sorted({t for m in members for t in m.get("amd64_isa_tags", [])}),
            "arm64_isa_tags": sorted({t for m in members for t in m.get("arm64_isa_tags", [])}),
            "amd64_idioms": sorted({i for m in members for i in m.get("amd64_idioms", [])}),
            "arm64_idioms": sorted({i for m in members for i in m.get("arm64_idioms", [])}),
            "intra_cluster_diff": triage,
            "exemplars": [
                {
                    "repo_slug": m["repo_slug"],
                    "pkg_rel": m["pkg_rel"],
                    "family_name": m["family_name"],
                    "go_sig": m["go_sig"],
                    "is_dual_arch": m["is_dual_arch"],
                    "pure_go_fallback": m["pure_go_fallback"],
                    "amd64_symbols": [f["symbol"] for f in m["amd64"]],
                    "arm64_symbols": [f["symbol"] for f in m["arm64"]],
                    "amd64_files": [
                        {"symbol": f.get("symbol", ""), "file": f.get("file", ""), "line": f.get("line", 0)}
                        for f in m["amd64"]
                    ],
                    "arm64_files": [
                        {"symbol": f.get("symbol", ""), "file": f.get("file", ""), "line": f.get("line", 0)}
                        for f in m["arm64"]
                    ],
                    "idiom_pairs": m["idiom_pairs"],
                }
                for m in ranked_members[:2]
            ],
        }
        cluster_doc["value_score"] = _value_score(cluster_doc)
        clusters.append(cluster_doc)

    clusters.sort(key=lambda c: (-c["value_score"], -c["repo_count"], c["cluster_id"]))

    corpus_dir = work_dir / "corpus"
    corpus_dir.mkdir(parents=True, exist_ok=True)
    total_fams = sum(rd["family_count"] for rd in repo_diffs)
    covered_fams = sum(rd["covered_families"] for rd in repo_diffs)
    coverage_pct = round(100.0 * covered_fams / total_fams, 2) if total_fams else 0.0

    global_index = {
        "schema_version": 1,
        "repos_analyzed": len(repo_diffs),
        "refreshed_from_cache_repos": used_cache_repos,
        "pruned_cpg_files": pruned_cpg_files,
        "pruned_cpg_bytes": pruned_cpg_bytes,
        "total_families": total_fams,
        "covered_families": covered_fams,
        "coverage_percent": coverage_pct,
        "cluster_count": len(clusters),
        "bucket_counts": dict(bucket_counts),
        "clusters": clusters,
    }
    (corpus_dir / "global_corpus_index.json").write_text(
        json.dumps(global_index, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )

    gaps = [c for c in clusters if c["primary_bucket"] != "covered"]
    leaderboard = {
        "schema_version": 1,
        "uncovered_clusters": len(gaps),
        "coverage_percent": coverage_pct,
        "top_gaps": gaps[:50],
    }
    (corpus_dir / "gap_leaderboard.json").write_text(
        json.dumps(leaderboard, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    return global_index


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Pair amd64/arm64 functions, classify four-bucket gaps, and cluster across repos."
    )
    parser.add_argument("--work-dir", type=Path, required=True)
    parser.add_argument("--target-skill", type=Path, help="Path to go-kunpeng-migration root")
    parser.add_argument(
        "--refresh-coverage",
        action="store_true",
        help="Re-match cached pairs and verified migration briefs against the current registry without loading the CPG",
    )
    parser.add_argument(
        "--prune-cpg",
        action="store_true",
        help="Remove oversized cpg.json files once pair_diff.json cache has been generated",
    )
    parser.add_argument(
        "--prune-cpg-min-kb",
        type=int,
        default=5120,
        help="Minimum cpg.json size in KB before pruning with --prune-cpg (default: 5120)",
    )
    args = parser.parse_args()

    try:
        work_dir = args.work_dir.resolve()
        target_skill = target_bridge.resolve_target_skill(args.target_skill)
        idx = build_global_corpus(
            work_dir,
            target_skill,
            refresh_coverage=bool(args.refresh_coverage),
            prune_cpg=bool(args.prune_cpg),
            prune_min_bytes=max(0, args.prune_cpg_min_kb) * 1024,
        )
        print(
            json.dumps(
                {
                    "ok": True,
                    "repos_analyzed": idx["repos_analyzed"],
                    "refreshed_from_cache_repos": idx["refreshed_from_cache_repos"],
                    "pruned_cpg_files": idx["pruned_cpg_files"],
                    "pruned_cpg_bytes": idx["pruned_cpg_bytes"],
                    "total_families": idx["total_families"],
                    "covered_families": idx["covered_families"],
                    "coverage_percent": idx["coverage_percent"],
                    "cluster_count": idx["cluster_count"],
                    "bucket_counts": idx["bucket_counts"],
                    "top_clusters": [
                        {
                            "cluster_id": c["cluster_id"],
                            "bucket": c["primary_bucket"],
                            "variant_triage": c["intra_cluster_diff"]["variant_triage"],
                            "value_score": c["value_score"],
                            "repo_count": c["repo_count"],
                        }
                        for c in idx["clusters"][:10]
                    ],
                },
                indent=2,
                ensure_ascii=False,
            )
        )
        return 0
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
