#!/usr/bin/env python3
"""Generate compact, high-signal Function Briefs from plan9-cfg CPG output (v8.7).

Replaces rigid CPG subgraph-isomorphism matching with a lightweight deterministic
analyzer that summarizes each amd64 Plan 9 assembly function for LLM routing and
synthesis:
  - Go host declaration, ABI0 FP slots, callers, and linked pure-Go fallback snippet
  - GC pointer-write safety alerts (gc_pointer_writes)
  - Feature fingerprints: ISA tags, magic constants (CRC/xxHash/SHA/Adler/S2),
    loop/branch/jump-table stats, memory access pattern, cross-block vector regs
  - Advisory route hints (standard-kernel / playbook / short-scalar / open-asm2arm)

Python 3.9+ compatible, stdlib only.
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

STD_KERNEL_ALIAS = {
    "crc32": "crc32c",
    "utf8-ascii": "utf8-ascii-valid",
}


def load_standard_kernel_index() -> Dict[str, Dict[str, Any]]:
    idx_path = Path(__file__).resolve().parents[2] / "assets" / "plan9-arm64" / "standard-kernels" / "index.json"
    if not idx_path.is_file():
        return {}
    try:
        doc = json.loads(idx_path.read_text(encoding="utf-8"))
        return {k["id"]: k for k in doc.get("kernels", []) if isinstance(k, dict) and k.get("id")}
    except (OSError, ValueError):
        return {}


def load_template_index() -> List[Dict[str, Any]]:
    idx_path = Path(__file__).resolve().parents[2] / "assets" / "plan9-arm64" / "templates" / "index.json"
    if not idx_path.is_file():
        return []
    try:
        doc = json.loads(idx_path.read_text(encoding="utf-8"))
        return [t for t in doc.get("templates", []) if isinstance(t, dict) and t.get("id")]
    except (OSError, ValueError):
        return []


MAGIC_CONSTANTS = {
    0xEDB88320: "CRC32-IEEE",
    0x82F63B78: "CRC32C-Castagnoli",
    0x9E3779B185EBCA87: "xxHash64-prime1",
    0xC2B2AE3D27D4EB4F: "xxHash64-prime2",
    0x165667B19E3779F9: "xxHash64-prime3",
    0x6A09E667: "SHA256-H0",
    0x428A2F98: "SHA256-K0",
    0x67452301: "MD5/SHA1-H0",
    0x1E35A7BD: "Snappy/S2-hash4",
    0xCF1BBCDCB7A56463: "S2-hash6",
    65521: "Adler32-MOD",
    0x100000001B3: "FNV-64-prime",
    0xB2D06057: "LZ77-hash4-prime",
}

ISA_OP_RULES: List[Tuple[str, re.Pattern]] = [
    ("AVX512", re.compile(r"^(?:VP.*|V.*)(?:Z)?$|K(?:AND|OR|XOR|MOV|NOT|SHIFTL|SHIFTR)")),
    ("CRC32", re.compile(r"^CRC32[BWLQ]$")),
    ("AES_CRYPTO", re.compile(r"^(?:AES(?:ENC|DEC|IMC|KEYGEN).*|PCLMULQDQ|VPCLMULQDQ|SHA1.*|SHA256.*)$")),
    ("BMI", re.compile(r"^(?:TZCNT|LZCNT|POPCNT|SHRX|SHLX|SARX|BZHI|PEXT|PDEP|RORX|MULX|ADCX|ADOX)[LQ]?$")),
    ("ATOMIC_LOCK", re.compile(r"^(?:LOCK|MFENCE|SFENCE|LFENCE|XCHG[BWLQ]|CMPXCHG.*)$")),
    ("AVX2", re.compile(r"^V[A-Z0-9]+$")),
    ("SSE", re.compile(r"^(?:MOVO[UA]|MOVDQ[UA]|MOV[UA]P[SD]|PXOR|PANDN?|POR|PSHUF[BDW]|PMOVMSKB|PCMPEQ[BWDQ]|PCMPGT[BWDQ]|PADD[BWDQ]|PSUB[BWDQ]|PMUL.*|PMADD.*|PMAX.*|PMIN.*|PSRL.*|PSLL.*|PSRA.*|PUNPCK.*|PACK.*|ADD[SP][SD]|SUB[SP][SD]|MUL[SP][SD]|DIV[SP][SD]|SQRT[SP][SD]|HADD[SP][SD]|DP[PS][SD]|MAX[SP][SD]|MIN[SP][SD])$")),
]


def classify_instruction_isa(op: str, args: List[str]) -> Set[str]:
    tags: Set[str] = set()
    op_u = op.upper()
    arg_blob = " ".join(args)
    if re.search(r"\bZ\d+\b|\bK[0-7]\b", arg_blob):
        tags.add("AVX512")
    elif re.search(r"\bY\d+\b", arg_blob):
        tags.add("AVX2")
    for tag, pat in ISA_OP_RULES:
        if tag == "AVX512":
            continue
        if pat.match(op_u):
            tags.add(tag)
    return tags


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


def analyze_simd_profile(
    blocks: List[Dict[str, Any]],
    loop_block_ids: Set[str],
    isa_tags: List[str],
    routes: List[str],
    has_indirect_jump: bool,
    natural_loop_count: int,
    template_index: List[Dict[str, Any]],
) -> Dict[str, Any]:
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

    idiom_list = sorted(idioms)
    signal_set = set(idiom_list) | set(isa_tags)
    route_set = set(routes)

    is_serial = any(p in r for r in routes for p in ("huffman-bitstream-decode", "multi-state-entropy-sequence"))
    if is_serial and not (idioms & {"mask_extract", "bit_compress_pext", "vec_var_shift"}):
        strategy = "serial-keep-scalar"
    elif idioms & {"carryless_mul", "aes_sha_crypto"} or "CRC32" in signal_set or "AES_CRYPTO" in signal_set:
        strategy = "multi-stream-interleave"
    elif idioms & {
        "mask_extract", "byte_shuffle_lut", "bit_compress_pext",
        "byte_compare_scan", "wide_mul_acc", "endian_bswap", "gather_scatter",
        "vec_var_shift", "fp_vec_arith", "bitwise_vec_logic",
    }:
        strategy = "direct-simd-port"
    elif natural_loop_count >= 1 and ("bulk_zero_copy" in idioms or has_indirect_jump or total_insns >= 80):
        strategy = "stage-decouple"
    else:
        strategy = "scalar-or-eval"

    matched_templates: List[str] = []
    matched_bbs: List[str] = []
    pure_serial_decomp = is_serial and not (idioms & {"mask_extract", "bit_compress_pext", "vec_var_shift"})
    has_explicit_lut_route = any(p in r for r in routes for p in ("codec-lut-bitpack", "simd-parser-scanner", "crypto-hash-pipeline", "gf256"))
    for tpl in template_index:
        tid = tpl["id"]
        sig_reqs = set(tpl.get("amd64_signals") or [])
        sig_hits = sig_reqs & signal_set
        if pure_serial_decomp and tid in ("simd-lut-codec", "crypto-gf256-tbl") and sig_hits <= {"byte_shuffle_lut"} and not has_explicit_lut_route:
            sig_hits = set()
        if f"template:{tid}" in route_set or sig_hits:
            matched_templates.append(tid)
            for bb in tpl.get("building_blocks") or []:
                if bb not in matched_bbs:
                    matched_bbs.append(bb)

    return {
        "amd64_vec_insns": vec_insns,
        "amd64_vec_ratio": round(vec_insns / max(1, total_insns), 3),
        "amd64_idioms": idiom_list,
        "refactor_strategy": strategy,
        "matched_templates": matched_templates,
        "matched_building_blocks": matched_bbs,
    }


def extract_magic_constants(instructions: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    found: Dict[int, str] = {}
    for ins in instructions:
        for operand in ins.get("operands", []):
            val = operand.get("value")
            if isinstance(val, int):
                uval = val & 0xFFFFFFFFFFFFFFFF
                u32 = val & 0xFFFFFFFF
                if uval in MAGIC_CONSTANTS:
                    found[uval] = MAGIC_CONSTANTS[uval]
                elif u32 in MAGIC_CONSTANTS:
                    found[u32] = MAGIC_CONSTANTS[u32]
        for a in ins.get("args", []):
            m = re.match(r"^\$(-?(?:0x[0-9a-fA-F]+|\d+))$", str(a).strip())
            if m:
                try:
                    v = int(m.group(1), 0)
                    uval = v & 0xFFFFFFFFFFFFFFFF
                    u32 = v & 0xFFFFFFFF
                    if uval in MAGIC_CONSTANTS:
                        found[uval] = MAGIC_CONSTANTS[uval]
                    elif u32 in MAGIC_CONSTANTS:
                        found[u32] = MAGIC_CONSTANTS[u32]
                except ValueError:
                    pass
    return [{"value": hex(k), "meaning": v} for k, v in sorted(found.items())]


def find_pure_go_fallback(
    project_root: Optional[Path],
    asm_file: str,
    go_name: str,
) -> Optional[Dict[str, Any]]:
    if not project_root or not go_name:
        return None
    pkg_dir = (project_root / asm_file).parent
    if not pkg_dir.is_dir():
        return None

    # Candidate names: exact same func in non-amd64 file, or <name>Go / <name>Generic / <name>PureGo
    base = re.sub(r"(?:Asm|AVX2?|SSE\d*|ArchV\d+|Amd64)$", "", go_name, flags=re.I)
    cand_names = [go_name]
    if base and base != go_name:
        cand_names.extend([base, base + "Go", base + "Generic", base + "PureGo"])
    cand_names.extend([go_name + "Go", go_name + "Generic", go_name + "PureGo"])
    seen_cands: List[str] = []
    for c in cand_names:
        if c and c not in seen_cands:
            seen_cands.append(c)

    # Search sibling .go files (skip *_test.go and *_amd64.go declarations without body)
    go_files = sorted(
        p for p in pkg_dir.glob("*.go")
        if not p.name.endswith("_test.go")
    )
    for cname in seen_cands:
        fn_re = re.compile(rf"(?m)^func\s+(?:\([^)]*\)\s*)?{re.escape(cname)}\s*\([^)]*\)[^{{]*\{{")
        for gf in go_files:
            txt = gf.read_text(encoding="utf-8", errors="ignore")
            m = fn_re.search(txt)
            if not m:
                continue
            start_line = txt[: m.start()].count("\n") + 1
            lines = txt.splitlines()
            # Grab balanced brace block up to 60 lines
            depth = 0
            end_line = start_line
            for idx in range(start_line - 1, min(len(lines), start_line + 80)):
                depth += lines[idx].count("{") - lines[idx].count("}")
                end_line = idx + 1
                if depth <= 0 and idx >= start_line - 1:
                    break
            snippet = "\n".join(lines[start_line - 1 : min(end_line, start_line + 59)])
            return {
                "file": gf.relative_to(project_root).as_posix(),
                "func": cname,
                "lines": [start_line, end_line],
                "snippet": snippet,
            }
    return None


def suggest_routes(
    go_name: str,
    pkg_name: str,
    sig: str,
    isa_tags: List[str],
    magic: List[Dict[str, Any]],
    loop_count: int,
    insn_count: int,
    has_indirect_jump: bool,
    mem_pattern: str,
    gc_writes: List[Dict[str, Any]],
) -> Tuple[List[str], List[str]]:
    routes: List[str] = []
    tiers: List[str] = ["scalar"]
    name_l = (pkg_name + "." + go_name).lower()
    magic_names = {m["meaning"] for m in magic}

    def _add_route(r: str) -> None:
        if r not in routes:
            routes.append(r)

    has_simd = any(t in ("SSE", "AVX2", "AVX512") for t in isa_tags)
    fn_l = go_name.lower()
    is_lz77_name = any(k in name_l for k in ("lz77", "matchfind", "hashmatch", "encodeblock"))
    is_crypto_or_crc = (
        any(k in m for m in magic_names for k in ("CRC32", "SHA256", "MD5/SHA1"))
        or ("CRC32" in isa_tags and not is_lz77_name)
        or "AES_CRYPTO" in isa_tags
        or any(k in name_l for k in ("crc32", "sha256", "sha1", "sha512", "aes", "gcm", "ghash", "galois", "reedsolomon", "gf2"))
    )

    if any("CRC32" in m for m in magic_names) or (("CRC32" in isa_tags or "crc32" in name_l) and not is_lz77_name):
        _add_route("standard-kernel:crc32")
    if any("xxHash" in m for m in magic_names) or "xxhash" in name_l:
        if ("sum64" in fn_l or fn_l.endswith("sum")) and "block" not in fn_l:
            _add_route("standard-kernel:xxhash64-sum64")
        else:
            _add_route("standard-kernel:xxhash64")
    if any(k in name_l for k in ("asciilower", "tolower")):
        _add_route("standard-kernel:bytes-ascii-lower")
    elif "utf8" in name_l or "ascii" in name_l:
        _add_route("standard-kernel:utf8-ascii")
    if any(k in name_l for k in ("matchlen", "commonprefix", "firstdiff")):
        _add_route("standard-kernel:bounded-first-difference")
    if any(k in name_l for k in ("findany", "indexany")):
        _add_route("standard-kernel:byte-find-any2")
    if any(k in name_l for k in ("countbyte", "indexbyte", "bytecount")):
        _add_route("standard-kernel:byte-search-count")
    if any(k in name_l for k in ("compressfilter", "filterbytes", "compactbytes")):
        _add_route("standard-kernel:bytes-compress-filter")
    if any(k in name_l for k in ("bswap", "reversebytes", "endian")):
        _add_route("standard-kernel:words-bswap")
    if any(k in name_l for k in ("popcnt", "popcount", "bitcount")):
        _add_route("standard-kernel:popcount-bitset")
    if any(k in name_l for k in ("base64", "hex", "lut", "bitpack", "varint", "delta")):
        _add_route("playbook:codec-lut-bitpack")
    if not is_crypto_or_crc and "xxhash" not in name_l and (
        any(k in name_l for k in ("xorbytes", "xorwords", "xorblock", "bytesxor"))
        or ("xor" in name_l and (has_simd or loop_count > 0))
    ):
        _add_route("standard-kernel:bytes-xor")
    if "xxhash" not in name_l and any(k in name_l for k in ("sumu64", "sum64", "addu64", "u64sum")):
        _add_route("standard-kernel:u64-sum")
    if any(k in name_l for k in ("dotf32", "dotproductf32", "f32dot")):
        _add_route("standard-kernel:vector-dot-f32")
    if any(k in name_l for k in ("l2sq", "distancesquared", "euclideansq", "l2f64")):
        _add_route("standard-kernel:vector-l2-f64")
    if any(k in name_l for k in ("dotu8", "u8dot", "dotbytes", "udot", "sdot")):
        _add_route("standard-kernel:vector-dot-u8")
    if any(k in name_l for k in ("hamming", "bitdiff")):
        _add_route("standard-kernel:bytes-hamming")
    if any(k in name_l for k in ("internetsum", "ipchecksum", "tcpchecksum", "rfc1071", "csum16")):
        _add_route("standard-kernel:bytes-internet-sum")
    if any(k in name_l for k in ("gf256", "galois", "reedsolomon", "mulxor", "erasure")):
        _add_route("standard-kernel:gf256-mul-xor")
    if not is_crypto_or_crc and "xxhash" not in name_l and any(
        k in name_l for k in ("dotf32", "dotf64", "dotu8", "doti8", "l2sq", "distancesquared", "cosine", "gemv", "bitset", "roaring", "hamming", "vecadd")
    ):
        _add_route("playbook:numeric-vector-search")

    if is_crypto_or_crc:
        _add_route("playbook:crypto-hash-pipeline")
    if any("hash4" in m.lower() or "lz77" in m.lower() for m in magic_names) or any(k in name_l for k in ("lz77", "matchfind", "hashmatch", "encodeblock")):
        _add_route("playbook:lz77-hash-matcher")
        _add_route("template:lz-hash-block-encode")
    if (any(k in name_l for k in ("huff", "inflate", "decompress")) and "encode" not in fn_l) or "decode" in fn_l and "huff" in name_l:
        _add_route("playbook:huffman-bitstream-decode")
        if "4x" in name_l:
            _add_route("template:bitstream-4x-decode")
        elif "1x" in name_l:
            _add_route("template:bitstream-1x-decode")
    if any(k in name_l for k in ("decodeblock", "decodeseq", "lzdecode", "snappydecode", "matchcopy", "execseq", "decompress")) or ("lz" in name_l and "decode" in name_l):
        _add_route("playbook:lz-decode-execution")
    if any(k in name_l for k in ("token", "encodesym", "bitstream")):
        _add_route("playbook:bitstream-token-encode")
    if any(k in name_l for k in ("fse", "sequence", "ans", "entropy")):
        _add_route("playbook:multi-state-entropy-sequence")
        _add_route("template:lz-seq-exec-dual")
    if any(k in name_l for k in ("base64", "hex", "utf8", "ascii", "escape", "quote", "delim", "whitespace", "scanbyte", "indexbyte", "countbyte", "json")) or (
        has_simd and not any(p in r for r in routes for p in ("lz77", "huffman", "lz-decode", "multi-state-entropy", "crypto-hash-pipeline", "numeric-vector-search"))
    ):
        _add_route("playbook:simd-parser-scanner")

    if not routes:
        if insn_count <= 45 and not any(t in ("SSE", "AVX2", "AVX512") for t in isa_tags):
            routes.append("short-scalar-plan9")
        else:
            routes.append("open-asm2arm")

    # Recommended ISA tiers based on kernel traits
    is_serial_bitstream = any(p in r for r in routes for p in ("huffman", "multi-state-entropy"))
    if is_serial_bitstream:
        tiers = ["scalar", "neon"]
    elif "AES_CRYPTO" in isa_tags or "CRC32" in isa_tags:
        tiers = ["scalar+hw-ext", "neon"]
    elif has_simd or (loop_count > 0 and insn_count > 25 and not has_indirect_jump):
        tiers = ["scalar", "neon", "sve"]
    elif insn_count <= 45:
        tiers = ["scalar"]

    if gc_writes:
        routes.insert(0, "WARN:move-gc-pointer-writes-to-go")

    return routes, tiers


TIER_SUFFIX_RE = re.compile(
    r"(?:_?(?:avx512\w*|avx2|avx|bmi2|bmi|sse\d*|amd64|archv\d+|v\d+))+$",
    re.I,
)
SEMANTIC_MODE_SUFFIX_RE = re.compile(
    r"(?:_?(?:safe|unsafe|exact|overrun|slack|lte56|56bits|56))$",
    re.I,
)


def annotate_variant_families(briefs: List[Dict[str, Any]]) -> None:
    """Group multi-tier x86 sibling variants while protecting distinct safe/unsafe semantic modes."""
    groups: Dict[str, List[Dict[str, Any]]] = {}
    for b in briefs:
        raw_sym = b.get("symbol", "").lstrip("·")
        fam = TIER_SUFFIX_RE.sub("", raw_sym) or raw_sym
        key = f"{b.get('file', '')}::{fam}"
        b["variant_family"] = fam
        groups.setdefault(key, []).append(b)

    def _semantic_tag(sym_name: str) -> str:
        base = TIER_SUFFIX_RE.sub("", sym_name.lstrip("·"))
        m = SEMANTIC_MODE_SUFFIX_RE.search(base)
        return m.group(0).lstrip("_").lower() if m else ""

    def tier_rank(item: Dict[str, Any]) -> Tuple[int, int, int, int, str]:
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


def annotate_c_seed_routes(briefs: List[Dict[str, Any]]) -> None:
    """Assign deterministic C-source acquisition route after variant family classification."""
    for b in briefs:
        fp = b.get("fingerprints") or {}
        isa = set(fp.get("isa_tags") or [])
        if b.get("variant_role") == "redundant-x86-tier":
            b["c_seed_route"] = "skip-redundant-x86-tier"
            b["c_seed_reason"] = b.get("skip_reason") or "Redundant x86 ISA tier; merged into primary ARM64 dispatch"
        elif b.get("fast_path"):
            b["c_seed_route"] = "standard-kernel"
            b["c_seed_reason"] = f"Matched verified asset {b.get('matched_standard_kernel', '')}; compile via asm2arm_build.py --mode SL (--preflight/--vl for SVE)"
        elif b.get("upstream_c_source"):
            ucs = b["upstream_c_source"]
            b["c_seed_route"] = "upstream-c"
            b["c_seed_reason"] = f"Found upstream {ucs.get('kind', 'C')} source at {ucs.get('file', '')}"
        elif (
            fp.get("instruction_count", 0) <= 45
            and fp.get("natural_loop_count", 0) == 0
            and not (isa & {"SSE", "AVX2", "AVX512", "CRC32", "AES_CRYPTO"})
        ):
            b["c_seed_route"] = "short-scalar-plan9"
            b["c_seed_reason"] = "Short loop-free scalar kernel (<=45 insns); write concise ARM64 Plan 9 directly"
        elif (
            b.get("pure_go_fallback")
            and b.get("variant_role") != "distinct-semantic-mode"
            and not b.get("gc_pointer_writes")
        ):
            b["c_seed_route"] = "go2c"
            b["c_seed_reason"] = (
                "Pure-Go fallback detected; run `go2c.py classify/emit` for Tier 0 scalar C "
                "(fallback to `ghidra-decompile` if disqualified)"
            )
        else:
            reasons: List[str] = []
            if not b.get("pure_go_fallback"):
                reasons.append("no pure-Go fallback")
            if b.get("variant_role") == "distinct-semantic-mode":
                reasons.append("distinct semantic mode (safe/unsafe/slack) requires verifying amd64 bounds")
            if b.get("gc_pointer_writes"):
                reasons.append("direct GC pointer writes in asm")
            b["c_seed_route"] = "ghidra-decompile"
            b["c_seed_reason"] = "; ".join(reasons) or "Complex amd64 kernel; decompile via amd64_ghidra_decompile.py"


def build_briefs(cpg: Dict[str, Any], project_root: Optional[Path]) -> Dict[str, Any]:
    std_index = load_standard_kernel_index()
    template_index = load_template_index()
    # Map asm function_id -> Go host records
    host_by_fn: Dict[str, Dict[str, Any]] = {}
    for host in cpg.get("go_hosts", []):
        for fid in host.get("assembly", []):
            host_by_fn[fid] = host

    briefs: List[Dict[str, Any]] = []
    sniff_cache: Dict[str, Dict[str, Any]] = {}
    for fn in cpg.get("functions", []):
        if fn.get("goarch") != "amd64":
            continue

        fid = fn["id"]
        blocks = [b for b in fn.get("blocks", []) if b.get("reachable", True)]
        insns = [ins for b in blocks for ins in b.get("instructions", [])]

        isa_tags: Set[str] = set()
        gc_writes: List[Dict[str, Any]] = []
        reads_mem = False
        writes_mem = False
        indexed_mem = False
        has_calls = False
        has_indirect_jump = False
        cross_block_vecs: Set[str] = set()

        for b in blocks:
            for r in b.get("live_in", []):
                if re.match(r"^[XYZ]\d+", str(r)):
                    cross_block_vecs.add(str(r))

        for ins in insns:
            op = ins.get("op", "")
            args = ins.get("args", [])
            isa_tags.update(classify_instruction_isa(op, args))
            if ins.get("gc_pointer_writes"):
                gc_writes.append({
                    "line": ins.get("line"),
                    "op": op,
                    "fields": ins["gc_pointer_writes"],
                })
            for mem in ins.get("memory", []):
                acc = mem.get("access", "")
                if "read" in acc:
                    reads_mem = True
                if "write" in acc:
                    writes_mem = True
                if mem.get("index") or mem.get("scale", 1) > 1:
                    indexed_mem = True
            flow = ins.get("flow", "")
            if flow == "call":
                has_calls = True
            if flow == "indirect" or (op.upper() == "JMP" and any("(" in str(a) for a in args)):
                has_indirect_jump = True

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
        loop_block_sets = [set(r.get("blocks", [])) for r in loop_regions]
        has_early_exit = any(
            e.get("from") in lb and e.get("to") not in lb
            for lb in loop_block_sets
            for e in edges
            if e.get("kind") == "conditional"
        )

        magic = extract_magic_constants(insns)
        host = host_by_fn.get(fid, {})
        go_name = host.get("name") or fn.get("name", "").lstrip("·")
        sig = host.get("signature", "")
        fallback = find_pure_go_fallback(project_root, fn.get("file", ""), go_name)

        routes, tiers = suggest_routes(
            go_name=go_name,
            pkg_name=host.get("package", ""),
            sig=sig,
            isa_tags=sorted(isa_tags),
            magic=magic,
            loop_count=len(loop_regions),
            insn_count=len(insns),
            has_indirect_jump=has_indirect_jump,
            mem_pattern=mem_pattern,
            gc_writes=gc_writes,
        )
        loop_block_ids = {bid for lb in loop_block_sets for bid in lb}
        simd_prof = analyze_simd_profile(
            blocks=blocks,
            loop_block_ids=loop_block_ids,
            isa_tags=sorted(isa_tags),
            routes=routes,
            has_indirect_jump=has_indirect_jump,
            natural_loop_count=len(loop_regions),
            template_index=template_index,
        )
        for tid in simd_prof["matched_templates"]:
            troute = f"template:{tid}"
            if troute not in routes:
                routes.append(troute)

        std_match = next((r for r in routes if r.startswith("standard-kernel:")), "")
        if simd_prof["refactor_strategy"] == "direct-simd-port" and not std_match:
            if "scalar" not in tiers:
                tiers = ["scalar", *tiers]
            for needed in ("neon", "sve"):
                if needed not in tiers and not any("huffman" in r or "multi-state-entropy" in r for r in routes):
                    tiers.append(needed)
        fast_path = False
        std_sources: Dict[str, Dict[str, Any]] = {}
        if std_match:
            raw_id = std_match.split(":", 1)[1]
            canon_id = STD_KERNEL_ALIAS.get(raw_id, raw_id)
            if raw_id == "crc32" and "CRC32C-Castagnoli" not in {m["meaning"] for m in magic} and "crc32c" not in (host.get("package", "") + "." + go_name).lower():
                canon_id = raw_id
            kmeta = std_index.get(canon_id)
            if kmeta and isinstance(kmeta.get("tiers"), dict) and kmeta["tiers"]:
                tiers = list(kmeta["tiers"].keys())
                fast_path = True
                std_sources = {
                    t: {
                        "src": info.get("src", ""),
                        "march": info.get("march", "armv8-a"),
                        "no_vectorize": bool(info.get("no_vectorize", False)),
                        "requires": list(info.get("requires") or []),
                    }
                    for t, info in kmeta["tiers"].items()
                }
        asm2arm_rec = bool(std_match) or len(insns) > 60 or any(
            t in ("SSE", "AVX2", "AVX512", "CRC32", "AES_CRYPTO") for t in isa_tags
        )

        upstream_c_source: Optional[Dict[str, Any]] = None
        asm_rel = fn.get("file", "")
        if project_root and asm_rel and sniff_asm_upstream_c is not None:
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
                upstream_c_source = {
                    **matched,
                    "generator_tool": sniff.get("generator_tool", ""),
                }
            elif sniff.get("found"):
                cands = sniff.get("candidates") or []
                explicit_cands = [c for c in cands if c.get("explicit_ref")]
                if len(explicit_cands) == 1:
                    c0 = explicit_cands[0]
                    upstream_c_source = {
                        "file": c0.get("file", ""),
                        "func": "",
                        "line": 1,
                        "kind": c0.get("kind", "portable-c"),
                        "confidence": "low",
                        "generator_tool": sniff.get("generator_tool", ""),
                        "evidence": sniff.get("evidence") or [],
                    }

        briefs.append({
            "function_id": fid,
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
            "pure_go_fallback": fallback,
            "upstream_c_source": upstream_c_source,
            "gc_pointer_writes": gc_writes,
            "fingerprints": {
                "isa_tags": sorted(isa_tags),
                "has_lock_or_barrier": "ATOMIC_LOCK" in isa_tags,
                "magic_constants": magic,
                "memory_pattern": mem_pattern,
                "block_count": len(blocks),
                "instruction_count": len(insns),
                "natural_loop_count": len(loop_regions),
                "has_early_exit": has_early_exit,
                "has_indirect_jump": has_indirect_jump,
                "has_calls": has_calls,
                "cross_block_vec_regs": sorted(cross_block_vecs),
            },
            "suggested_routes": routes,
            "recommended_tiers": tiers,
            "simd_profile": simd_prof,
            "matched_standard_kernel": std_match,
            "fast_path": fast_path,
            "standard_kernel_sources": std_sources,
            "asm2arm_recommended": asm2arm_rec,
        })

    annotate_variant_families(briefs)
    annotate_c_seed_routes(briefs)
    distinct_primary = []
    seen_fam = set()
    for b in briefs:
        if b.get("variant_role") != "redundant-x86-tier":
            fam = b.get("variant_family") or b.get("symbol", "").lstrip("·")
            if fam and fam not in seen_fam:
                seen_fam.add(fam)
                distinct_primary.append(fam)

    return {
        "schema_version": 3,
        "function_count": len(briefs),
        "distinct_primary_families": distinct_primary,
        "briefs": briefs,
    }


def render_markdown(doc: Dict[str, Any]) -> str:
    fams = doc.get("distinct_primary_families") or []
    lines = [
        f"# Plan 9 Function Briefs ({doc['function_count']} amd64 function(s))",
        f"- **Distinct Primary Families ({len(fams)})**: `{'`, `'.join(fams)}`" if fams else "- **Distinct Primary Families**: none",
        "",
    ]
    for b in doc["briefs"]:
        fp = b["fingerprints"]
        gh = b["go_host"]
        lines.append(f"## `{b['symbol']}` ({b['file']}:{b['line']})")
        lines.append(f"- **Go Signature**: `{gh['signature'] or 'undeclared'}` (`{gh['package']}` / `{gh['file']}`)")
        if b["pure_go_fallback"]:
            fb = b["pure_go_fallback"]
            lines.append(f"- **Pure-Go Oracle**: `{fb['file']}:{fb['lines'][0]}-{fb['lines'][1]}` (`func {fb['func']}`)")
        else:
            lines.append("- **Pure-Go Oracle**: none detected in package")
        lines.append(
            f"- **Fingerprints**: ISA=`{','.join(fp['isa_tags'])}` | "
            f"blocks={fp['block_count']} insns={fp['instruction_count']} loops={fp['natural_loop_count']} "
            f"early_exit={fp['has_early_exit']} indirect_jmp={fp['has_indirect_jump']} | mem=`{fp['memory_pattern']}`"
        )
        if fp["magic_constants"]:
            mc = ", ".join(f"{m['meaning']}({m['value']})" for m in fp["magic_constants"])
            lines.append(f"- **Magic Constants**: {mc}")
        if fp["cross_block_vec_regs"]:
            lines.append(f"- **Cross-Block Vector Regs**: `{', '.join(fp['cross_block_vec_regs'])}`")
        sp = b.get("simd_profile") or {}
        if sp.get("amd64_idioms") or sp.get("matched_templates"):
            lines.append(
                f"- **SIMD Profile**: strategy=`{sp.get('refactor_strategy', 'scalar-or-eval')}` "
                f"vec_ratio={sp.get('amd64_vec_ratio', 0.0)} idioms=`{','.join(sp.get('amd64_idioms') or [])}` "
                f"templates=`{','.join(sp.get('matched_templates') or [])}`"
            )
        if b["gc_pointer_writes"]:
            lines.append(f"- **GC SAFETY ALERT**: {len(b['gc_pointer_writes'])} direct Go pointer field write(s) — MUST move to Go host!")
        if b.get("variant_role") == "redundant-x86-tier":
            lines.append(f"- **Variant Role**: `redundant-x86-tier` — {b.get('skip_reason', '')}")
        elif b.get("variant_role") == "distinct-semantic-mode":
            lines.append(f"- **Variant Role**: `distinct-semantic-mode` — {b.get('keep_separate_reason', '')}")
        if b.get("fast_path"):
            srcs = ", ".join(f"{t}={info['src']}" for t, info in (b.get("standard_kernel_sources") or {}).items())
            lines.append(
                f"- **FAST PATH (Standard Kernel)**: LOCKED tiers=`{', '.join(b['recommended_tiers'])}` "
                f"({srcs}) — compile ONLY declared asset C file(s) via `asm2arm_build.py --mode SL` (pass `--preflight`/`--vl` for SVE); do NOT invent extra tiers!"
            )
        lines.append(
            f"- **Advisory Route**: `{', '.join(b['suggested_routes'])}` | "
            f"**Candidate Tiers**: `{', '.join(b['recommended_tiers'])}` | "
            f"**asm2arm Recommended**: `{'yes' if b.get('asm2arm_recommended') else 'no'}`"
        )
        if b.get("upstream_c_source"):
            ucs = b["upstream_c_source"]
            loc = f"{ucs.get('file')}:{ucs.get('line')}" if ucs.get("line") else str(ucs.get("file"))
            lines.append(
                f"- **Upstream C Source**: `{loc}` (`{ucs.get('func') or '-'}` | "
                f"kind=`{ucs.get('kind')}`, confidence=`{ucs.get('confidence')}`)"
            )
        lines.append(
            f"- **C Seed Route**: `{b.get('c_seed_route', 'ghidra-decompile')}` | {b.get('c_seed_reason', '')}"
        )
        lines.append("")
    return "\n".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--cpg", required=True, type=Path, help="Path to plan9-cfg cpg.json")
    ap.add_argument("--project-root", type=Path, help="Project root (used to locate pure-Go fallback snippets)")
    ap.add_argument("--output-json", type=Path, help="Write compact JSON briefs here")
    ap.add_argument("--output-md", type=Path, help="Write concise Markdown briefs here")
    args = ap.parse_args()

    cpg = json.loads(args.cpg.read_text(encoding="utf-8"))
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
