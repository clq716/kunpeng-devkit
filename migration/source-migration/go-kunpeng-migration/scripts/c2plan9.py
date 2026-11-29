#!/usr/bin/env python3
"""Compile freestanding ARM64 C Intrinsics (NEON/SVE/CRC/Crypto) via Clang into Go Plan 9 .s.

Design (Clang-only, Go 1.16+ compatible):
  1. Compiles C source with Clang using Go-runtime-safe flags:
       -O3 -ffreestanding -fno-builtin -fno-stack-protector
       -ffixed-x28 -ffixed-x18 -ffixed-x30 -mno-outline-atomics
       -fno-asynchronous-unwind-tables -fno-unwind-tables
       -fomit-frame-pointer -fno-jump-tables -march=armv8-a[+ext] -S
  2. Parses Clang assembly output:
       - Hard-rejects BL/BLR/SVC/BRK, external relocations, and any touch of
         reserved registers (x28/g, x18/platform, x30/lr).
       - Allows x29/fp ONLY when saved and restored in paired stack prologue/epilogue;
         rejects unpaired x29 modifications.
       - Translates stack adjustments (sub/add sp, pre/post-indexed [sp, #-N]! / [sp], #N)
         to native Go Plan 9 `SUB/ADD $N, RSP` (preserving exact Go runtime `pcsp` tables)
         within the 512B NOSPLIT budget.
       - Extracts local .rodata constant pools into Go Plan 9 DATA/GLOBL RODATA symbols.
       - Keeps control-flow labels & translates all ARM64 branch instructions to native
         Go Plan 9 branches (B, BEQ, BNE, ..., CBZ/CBNZ/CBZW/CBNZW, TBZ/TBNZ).
       - Rewrites every internal `ret` to `B <epilogue>` (handles multi-return safely).
       - Batch-assembles all remaining data/NEON/SVE/CRC/Crypto instructions via
         `clang -c` + `objdump -d` to emit verified `WORD $0x<hex> // <asm>` lines.
  3. Supports single-file mode OR `--batch <manifest.json>` to compile multiple C/macro
     variants into a single combined `*_arm64.s` + `*_arm64.go` (compatible with Go 1.16+).
  4. Optional `--go` verification runs `go tool asm` on the generated `.s`.

Python 3.9+ compatible, stdlib only.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import sys
import tempfile
from typing import Any, Dict, List, Optional, Tuple

sys.dont_write_bytecode = True

DEFAULT_CLANG_CANDIDATES = (
    "/opt/kunpeng-migration/llvm-19/bin/clang",
    "clang",
)
DEFAULT_OBJDUMP_CANDIDATES = (
    "/opt/kunpeng-migration/llvm-19/bin/llvm-objdump",
    "llvm-objdump",
    "objdump",
)

FORBIDDEN_ALWAYS_RE = re.compile(r"\b(?:x28|w28|x18|w18|x30|w30|lr)\b", re.I)
FP_REG_RE = re.compile(r"\b(?:x29|w29|fp)\b", re.I)
FORBIDDEN_OPS = frozenset({"bl", "blr", "blraa", "blrab", "blraaz", "blrabz", "svc", "hvc", "smc", "brk"})

# ARM64 condition code aliases -> Go Plan 9 B<cc>
COND_TO_PLAN9 = {
    "eq": "BEQ", "none": "BEQ",
    "ne": "BNE", "any": "BNE",
    "cs": "BHS", "hs": "BHS", "nlast": "BHS",
    "cc": "BLO", "lo": "BLO", "ul": "BLO", "last": "BLO",
    "mi": "BMI", "first": "BMI",
    "pl": "BPL", "nfrst": "BPL",
    "vs": "BVS",
    "vc": "BVC",
    "hi": "BHI", "pmore": "BHI",
    "ls": "BLS", "plast": "BLS",
    "ge": "BGE", "tcont": "BGE",
    "lt": "BLT", "tstop": "BLT",
    "gt": "BGT",
    "le": "BLE",
    "al": "B",
}

# Go ABI0 scalar/composite type specs: (size, align, kind, load_op, store_op)
GO_SCALAR_TYPES = {
    "bool":       (1, 1, "gpr", "MOVBU", "MOVB"),
    "int8":       (1, 1, "gpr", "MOVB",  "MOVB"),
    "uint8":      (1, 1, "gpr", "MOVBU", "MOVB"),
    "byte":       (1, 1, "gpr", "MOVBU", "MOVB"),
    "int16":      (2, 2, "gpr", "MOVH",  "MOVH"),
    "uint16":     (2, 2, "gpr", "MOVHU", "MOVH"),
    "int32":      (4, 4, "gpr", "MOVW",  "MOVW"),
    "uint32":     (4, 4, "gpr", "MOVWU", "MOVW"),
    "rune":       (4, 4, "gpr", "MOVW",  "MOVW"),
    "int":        (8, 8, "gpr", "MOVD",  "MOVD"),
    "uint":       (8, 8, "gpr", "MOVD",  "MOVD"),
    "int64":      (8, 8, "gpr", "MOVD",  "MOVD"),
    "uint64":     (8, 8, "gpr", "MOVD",  "MOVD"),
    "uintptr":    (8, 8, "gpr", "MOVD",  "MOVD"),
    "float32":    (4, 4, "fpr", "FMOVS", "FMOVS"),
    "float64":    (8, 8, "fpr", "FMOVD", "FMOVD"),
}


class TranspileError(RuntimeError):
    pass


def to_legacy_build_tags(build_tags: str) -> str:
    """Convert Go 1.17+ `//go:build` expression into Go 1.16 `// +build` line."""
    s = " ".join(build_tags.strip().split())
    if "||" not in s and "(" not in s:
        return s.replace(" && ", ",")
    return s.replace(" && ", ",").replace(" || ", " ")


def find_executable(explicit: Optional[str], candidates: Tuple[str, ...], manifest_keys: Tuple[str, ...]) -> str:
    if explicit:
        if os.access(explicit, os.X_OK):
            return explicit
        found = shutil.which(explicit)
        if found:
            return found
        raise TranspileError(f"Executable not found: {explicit}")

    manifest_path = Path("/opt/kunpeng-migration/manifest.json")
    if manifest_path.is_file():
        try:
            m = json.loads(manifest_path.read_text(encoding="utf-8"))
            for k in manifest_keys:
                v = m.get(k)
                if isinstance(v, str) and v and os.access(v, os.X_OK):
                    return v
        except (OSError, ValueError):
            pass

    for c in candidates:
        if "/" in c:
            if os.access(c, os.X_OK):
                return c
        else:
            found = shutil.which(c)
            if found:
                return found
    raise TranspileError(f"Could not locate required tool among {candidates}")


def align_up(offset: int, align: int) -> int:
    return (offset + align - 1) & ~(align - 1)


def split_top_level(text: str, sep: str = ",") -> List[str]:
    parts: List[str] = []
    depth = 0
    cur: List[str] = []
    for ch in text:
        if ch in "([":
            depth += 1
        elif ch in ")]":
            depth -= 1
        elif ch == sep and depth == 0:
            parts.append("".join(cur).strip())
            cur = []
            continue
        cur.append(ch)
    tail = "".join(cur).strip()
    if tail:
        parts.append(tail)
    return parts


def parse_param_list(text: str, prefix: str) -> List[Tuple[str, str]]:
    """Parse Go parameter/result list into [(name, type_str), ...]."""
    text = text.strip()
    if not text:
        return []
    raw_items = split_top_level(text)
    pending_names: List[str] = []
    out: List[Tuple[str, str]] = []
    unnamed_idx = 0

    def next_unnamed() -> str:
        nonlocal unnamed_idx
        if prefix == "ret" and unnamed_idx == 0:
            name = "ret"
        else:
            name = f"{prefix}{unnamed_idx}"
        unnamed_idx += 1
        return name

    for item in raw_items:
        tokens = item.split(None, 1)
        if len(tokens) == 2:
            name, typ = tokens[0].strip(), tokens[1].strip()
            for pn in pending_names:
                out.append((pn, typ))
            pending_names.clear()
            out.append((name, typ))
        else:
            tok = tokens[0].strip()
            is_type = (
                tok.startswith("*")
                or tok.startswith("[]")
                or tok == "string"
                or tok == "unsafe.Pointer"
                or tok in GO_SCALAR_TYPES
                or "." in tok
            )
            if is_type and not pending_names:
                out.append((next_unnamed(), tok))
            elif is_type and pending_names:
                for pn in pending_names:
                    out.append((pn, tok))
                pending_names.clear()
                out.append((next_unnamed(), tok))
            else:
                pending_names.append(tok)

    if pending_names:
        for pn in pending_names:
            out.append((next_unnamed(), pn))
    return out


def parse_go_signature(sig: str, slice_mode: str = "ptr-len") -> Dict[str, Any]:
    """Parse Go function signature and compute exact ABI0 FP offsets & register loads/stores."""
    m = re.fullmatch(
        r"\s*func\s+([A-Za-z_][A-Za-z0-9_]*)\s*\(([^)]*)\)\s*(?:\(([^)]*)\)|([^\s(]+))?\s*",
        sig.strip(),
    )
    if not m:
        raise TranspileError(f"Unsupported Go signature syntax: {sig!r}")

    go_name = m.group(1)
    params = parse_param_list(m.group(2) or "", "arg")
    res_str = m.group(3) if m.group(3) is not None else (m.group(4) or "")
    results = parse_param_list(res_str, "ret")

    offset = 0
    gpr_idx = 0
    fpr_idx = 0
    prologue: List[str] = []
    c_params_desc: List[str] = []

    def next_gpr() -> str:
        nonlocal gpr_idx
        if gpr_idx >= 8:
            raise TranspileError(
                f"Go signature {sig!r} needs >8 GPR arguments; pack parameters into a flat struct pointer"
            )
        reg = f"R{gpr_idx}"
        gpr_idx += 1
        return reg

    def next_fpr() -> str:
        nonlocal fpr_idx
        if fpr_idx >= 8:
            raise TranspileError(f"Go signature {sig!r} needs >8 FPR arguments")
        reg = f"F{fpr_idx}"
        fpr_idx += 1
        return reg

    for name, typ in params:
        if typ.startswith("[]"):
            offset = align_up(offset, 8)
            r_ptr = next_gpr()
            r_len = next_gpr()
            prologue.append(f"\tMOVD {name}_base+{offset}(FP), {r_ptr}")
            prologue.append(f"\tMOVD {name}_len+{offset + 8}(FP), {r_len}")
            c_params_desc.append(f"{r_ptr}={name}.ptr, {r_len}={name}.len")
            if slice_mode == "ptr-len-cap":
                r_cap = next_gpr()
                prologue.append(f"\tMOVD {name}_cap+{offset + 16}(FP), {r_cap}")
                c_params_desc.append(f"{r_cap}={name}.cap")
            offset += 24
        elif typ == "string":
            offset = align_up(offset, 8)
            r_ptr = next_gpr()
            r_len = next_gpr()
            prologue.append(f"\tMOVD {name}_base+{offset}(FP), {r_ptr}")
            prologue.append(f"\tMOVD {name}_len+{offset + 8}(FP), {r_len}")
            c_params_desc.append(f"{r_ptr}={name}.ptr, {r_len}={name}.len")
            offset += 16
        elif typ.startswith("*") or typ == "unsafe.Pointer":
            offset = align_up(offset, 8)
            r_ptr = next_gpr()
            prologue.append(f"\tMOVD {name}+{offset}(FP), {r_ptr}")
            c_params_desc.append(f"{r_ptr}={name}")
            offset += 8
        elif typ in GO_SCALAR_TYPES:
            size, align, kind, load_op, _ = GO_SCALAR_TYPES[typ]
            offset = align_up(offset, align)
            reg = next_gpr() if kind == "gpr" else next_fpr()
            prologue.append(f"\t{load_op} {name}+{offset}(FP), {reg}")
            c_params_desc.append(f"{reg}={name}")
            offset += size
        else:
            raise TranspileError(
                f"Unsupported Go parameter type {typ!r} in {sig!r}; pass pointer (*{typ}) or scalar/slice"
            )

    if results:
        offset = align_up(offset, 8)

    epilogue: List[str] = []
    ret_gpr = 0
    ret_fpr = 0
    for name, typ in results:
        if typ.startswith("*") or typ == "unsafe.Pointer":
            offset = align_up(offset, 8)
            if ret_gpr >= 2:
                raise TranspileError("At most 2 GPR scalar return values are supported directly; use out-pointer")
            epilogue.append(f"\tMOVD R{ret_gpr}, {name}+{offset}(FP)")
            ret_gpr += 1
            offset += 8
        elif typ in GO_SCALAR_TYPES:
            size, align, kind, _, store_op = GO_SCALAR_TYPES[typ]
            offset = align_up(offset, align)
            if kind == "gpr":
                if ret_gpr >= 2:
                    raise TranspileError("At most 2 GPR scalar return values are supported directly; use out-pointer")
                epilogue.append(f"\t{store_op} R{ret_gpr}, {name}+{offset}(FP)")
                ret_gpr += 1
            else:
                if ret_fpr >= 2:
                    raise TranspileError("At most 2 FPR scalar return values are supported directly")
                epilogue.append(f"\t{store_op} F{ret_fpr}, {name}+{offset}(FP)")
                ret_fpr += 1
            offset += size
        else:
            raise TranspileError(
                f"Unsupported Go return type {typ!r}; return scalar/pointer or write via out-pointer"
            )

    argsize = offset
    return {
        "go_name": go_name,
        "signature": sig.strip(),
        "argsize": argsize,
        "prologue": prologue,
        "epilogue": epilogue,
        "c_params_desc": c_params_desc,
    }


def sanitize_label(lbl: str, prefix: str = "") -> str:
    s = re.sub(r"[^A-Za-z0-9_]", "_", lbl.lstrip("."))
    if not s or (not prefix and s[0].isdigit()):
        s = "L_" + s
    return f"{prefix}{s}"


def decode_gas_string(lit: str) -> bytes:
    """Decode a GAS .ascii/.asciz quoted string literal (supports octal & hex escapes)."""
    out = bytearray()
    i = 0
    n = len(lit)
    simple = {"n": 10, "t": 9, "r": 13, "b": 8, "f": 12, "\\": 92, '"': 34, "'": 39}
    while i < n:
        ch = lit[i]
        if ch != "\\":
            out.append(ord(ch) & 0xFF)
            i += 1
            continue
        i += 1
        if i >= n:
            break
        esc = lit[i]
        if esc in simple:
            out.append(simple[esc])
            i += 1
        elif esc in "xX" and i + 1 < n:
            j = i + 1
            while j < n and j < i + 3 and lit[j] in "0123456789abcdefABCDEF":
                j += 1
            out.append(int(lit[i + 1 : j], 16) & 0xFF)
            i = j
        elif "0" <= esc <= "7":
            j = i
            while j < n and j < i + 3 and "0" <= lit[j] <= "7":
                j += 1
            out.append(int(lit[i:j], 8) & 0xFF)
            i = j
        else:
            out.append(ord(esc) & 0xFF)
            i += 1
    return bytes(out)


def parse_rodata_and_func(asm_text: str, target_func: Optional[str]) -> Tuple[str, List[Tuple[str, str]], Dict[str, bytes]]:
    """Parse Clang -S ARM64 assembly into (func_name, body_items, rodata_blobs)."""
    lines = asm_text.splitlines()
    section = ".text"
    rodata: Dict[str, bytearray] = {}
    cur_ro_label: Optional[str] = None

    functions: Dict[str, List[Tuple[str, str]]] = {}
    cur_func: Optional[str] = None

    for raw in lines:
        line = re.sub(r"//.*$", "", raw).strip()
        if not line:
            continue

        m_sec = re.match(r"^\.section\s+([^,\s]+)", line)
        if m_sec:
            section = m_sec.group(1)
            cur_ro_label = None
            if not section.startswith(".text"):
                cur_func = None
            continue
        if line in (".text", ".rodata", ".data", ".bss"):
            section = line
            cur_ro_label = None
            if section != ".text":
                cur_func = None
            continue

        if section.startswith(".rodata"):
            m_lbl = re.match(r"^([A-Za-z0-9_.$]+):$", line)
            if m_lbl:
                cur_ro_label = m_lbl.group(1)
                rodata.setdefault(cur_ro_label, bytearray())
                continue
            if cur_ro_label is None:
                continue
            buf = rodata[cur_ro_label]
            m_dir = re.match(r"^\.(\w+)\s+(.+)$", line)
            if not m_dir:
                continue
            dname, dval = m_dir.group(1), m_dir.group(2).strip()
            if dname == "byte":
                for tok in dval.split(","):
                    buf.append(int(tok.strip(), 0) & 0xFF)
            elif dname in ("hword", "short", "2byte"):
                for tok in dval.split(","):
                    buf.extend(struct.pack("<H", int(tok.strip(), 0) & 0xFFFF))
            elif dname in ("word", "long", "4byte"):
                for tok in dval.split(","):
                    buf.extend(struct.pack("<I", int(tok.strip(), 0) & 0xFFFFFFFF))
            elif dname in ("xword", "quad", "8byte"):
                for tok in dval.split(","):
                    buf.extend(struct.pack("<Q", int(tok.strip(), 0) & 0xFFFFFFFFFFFFFFFF))
            elif dname in ("zero", "space"):
                buf.extend(b"\x00" * int(dval.split(",")[0].strip(), 0))
            elif dname in ("ascii", "asciz"):
                s = dval
                if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
                    buf.extend(decode_gas_string(s[1:-1]))
                    if dname == "asciz":
                        buf.append(0)
            continue

        if not section.startswith(".text"):
            continue

        if line.startswith("."):
            m_local = re.match(r"^(\.[A-Za-z0-9_.$]+):$", line)
            if m_local and cur_func is not None:
                functions[cur_func].append(("label", m_local.group(1)))
            elif line.startswith(".Lfunc_end"):
                cur_func = None
            continue

        m_flbl = re.match(r"^([A-Za-z_][A-Za-z0-9_.$]*):$", line)
        if m_flbl:
            lbl = m_flbl.group(1)
            if lbl.startswith(".L"):
                if cur_func is not None:
                    functions[cur_func].append(("label", lbl))
            else:
                cur_func = lbl
                functions.setdefault(cur_func, [])
            continue

        if cur_func is not None:
            functions[cur_func].append(("insn", line))

    if not functions:
        raise TranspileError("No .text functions found in Clang assembly output")

    if target_func:
        if target_func not in functions:
            raise TranspileError(
                f"Function {target_func!r} not found in Clang output; available: {sorted(functions)}"
            )
        chosen = target_func
    else:
        if len(functions) != 1:
            raise TranspileError(
                f"Multiple functions found ({sorted(functions)}); specify --c-func explicitly"
            )
        chosen = next(iter(functions))

    return chosen, functions[chosen], {k: bytes(v) for k, v in rodata.items() if v}


def has_paired_fp_spill_restore(body_items: List[Tuple[str, str]]) -> bool:
    """Return True iff Clang emits both a stack spill and a stack reload for fp/x29."""
    saves = 0
    restores = 0
    for kind, val in body_items:
        if kind != "insn":
            continue
        s = val.strip()
        m_st = re.match(r"^(?:str|stp)\s+([^[]+),\s*\[\s*sp\b", s, re.I)
        if m_st and FP_REG_RE.search(m_st.group(1)):
            saves += 1
        m_ld = re.match(r"^(?:ldr|ldp)\s+([^[]+),\s*\[\s*sp\b", s, re.I)
        if m_ld and FP_REG_RE.search(m_ld.group(1)):
            restores += 1
    return saves >= 1 and restores >= 1


def map_gpr(reg: str) -> str:
    r = reg.lower().strip()
    if r in ("xzr", "wzr"):
        return "ZR"
    if r in ("sp", "wsp"):
        return "RSP"
    if r == "fp":
        return "R29"
    m = re.fullmatch(r"[xw](\d+)", r)
    if m:
        return f"R{m.group(1)}"
    raise TranspileError(f"Unsupported GPR name in branch/address rewrite: {reg!r}")


def try_translate_branch(insn: str, local_labels: Dict[str, str], epilogue_label: str) -> Optional[str]:
    """Translate ARM64 control-flow instructions to native Go Plan 9 mnemonics."""
    s = insn.strip()
    parts = s.split(None, 1)
    op = parts[0].lower()
    args = parts[1].strip() if len(parts) > 1 else ""

    if op == "ret":
        return f"\tB {epilogue_label}"

    if op == "b":
        target = args.strip()
        if target not in local_labels:
            raise TranspileError(f"External/tail-call branch forbidden: {insn!r}")
        return f"\tB {local_labels[target]}"

    if op.startswith("b."):
        cc = op[2:]
        if cc not in COND_TO_PLAN9:
            raise TranspileError(f"Unknown ARM64 branch condition: {insn!r}")
        target = args.strip()
        if target not in local_labels:
            raise TranspileError(f"Branch target not local: {insn!r}")
        return f"\t{COND_TO_PLAN9[cc]} {local_labels[target]}"

    if op in ("cbz", "cbnz"):
        toks = [t.strip() for t in args.split(",")]
        if len(toks) != 2 or toks[1] not in local_labels:
            raise TranspileError(f"Unsupported {op} form: {insn!r}")
        is32 = toks[0].lower().startswith("w")
        p9_op = (op.upper() + "W") if is32 else op.upper()
        return f"\t{p9_op} {map_gpr(toks[0])}, {local_labels[toks[1]]}"

    if op in ("tbz", "tbnz"):
        toks = [t.strip() for t in args.split(",")]
        if len(toks) != 3 or toks[2] not in local_labels:
            raise TranspileError(f"Unsupported {op} form: {insn!r}")
        bit = toks[1].lstrip("#").strip()
        return f"\t{op.upper()} ${bit}, {map_gpr(toks[0])}, {local_labels[toks[2]]}"

    return None


def batch_encode_words(
    insns: List[str], clang_path: str, objdump_path: str, march: str
) -> List[Tuple[str, str]]:
    """Batch-assemble non-branch instructions via Clang and extract (hex_word, disasm)."""
    if not insns:
        return []
    with tempfile.TemporaryDirectory(prefix="c2plan9-enc-") as td:
        s_path = Path(td) / "batch.s"
        o_path = Path(td) / "batch.o"
        lines = [".text", ".global _c2p9_batch", "_c2p9_batch:"] + [f"\t{ins}" for ins in insns]
        s_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

        cmd = [clang_path, "-march=" + march, "-c", str(s_path), "-o", str(o_path)]
        proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        if proc.returncode != 0:
            raise TranspileError(f"Clang batch encoding failed:\n{proc.stdout}")

        readelf = shutil.which("readelf") or shutil.which("llvm-readelf")
        if readelf:
            rp = subprocess.run([readelf, "-r", str(o_path)], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            if rp.returncode == 0 and "R_AARCH64_" in rp.stdout:
                raise TranspileError(f"Unexpected relocation in encoded instructions:\n{rp.stdout}")

        dp = subprocess.run([objdump_path, "-d", str(o_path)], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        if dp.returncode != 0:
            raise TranspileError(f"objdump failed:\n{dp.stdout}")

        encoded: List[Tuple[str, str]] = []
        for line in dp.stdout.splitlines():
            m = re.match(r"^\s*[0-9a-f]+:\s+([0-9a-f]{8})\s+(.*)$", line, re.I)
            if m:
                encoded.append((m.group(1).lower(), " ".join(m.group(2).split())))

        if len(encoded) != len(insns):
            raise TranspileError(
                f"Instruction count mismatch during batch encoding: input={len(insns)}, encoded={len(encoded)}"
            )
        return encoded


def emit_rodata_plan9(rodata_map: Dict[str, Tuple[str, bytes]]) -> List[str]:
    """Emit Go Plan 9 RODATA DATA/GLOBL declarations for constant pools."""
    out: List[str] = []
    for _, (sym_name, blob) in rodata_map.items():
        n = len(blob)
        off = 0
        while off < n:
            rem = n - off
            if rem >= 8:
                val = struct.unpack_from("<Q", blob, off)[0]
                out.append(f"DATA {sym_name}<>+{off}(SB)/8, $0x{val:016x}")
                off += 8
            elif rem >= 4:
                val = struct.unpack_from("<I", blob, off)[0]
                out.append(f"DATA {sym_name}<>+{off}(SB)/4, $0x{val:08x}")
                off += 4
            elif rem >= 2:
                val = struct.unpack_from("<H", blob, off)[0]
                out.append(f"DATA {sym_name}<>+{off}(SB)/2, $0x{val:04x}")
                off += 2
            else:
                val = blob[off]
                out.append(f"DATA {sym_name}<>+{off}(SB)/1, $0x{val:02x}")
                off += 1
        out.append(f"GLOBL {sym_name}<>(SB), RODATA|NOPTR, ${n}")
        out.append("")
    return out


def verify_go_asm(asm_output: str, go_bin: str) -> None:
    """Verify generated Plan 9 .s cleanly passes `go tool asm` (down to Go 1.16)."""
    with tempfile.TemporaryDirectory(prefix="c2plan9-goasm-") as td:
        test_s = Path(td) / "verify_arm64.s"
        test_o = Path(td) / "verify.o"
        test_s.write_text(asm_output, encoding="utf-8")
        env = dict(os.environ)
        env.pop("GOROOT", None)
        env["GOOS"] = "linux"
        env["GOARCH"] = "arm64"
        rc_goroot = subprocess.run(
            [go_bin, "env", "GOROOT"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env,
        )
        inc_dir = Path(rc_goroot.stdout.strip()) / "pkg" / "include"
        vp = subprocess.run(
            [go_bin, "tool", "asm", "-I", str(inc_dir), "-o", str(test_o), str(test_s)],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, env=env,
        )
        if vp.returncode != 0:
            raise TranspileError(f"Go assembler ({go_bin}) rejected generated .s:\n{vp.stdout}")


def lower_clang_assembly(
    asm_text: str,
    go_sig: str,
    march: str,
    clang_path: str,
    objdump_path: str,
    c_func: Optional[str] = None,
    slice_mode: str = "ptr-len",
    label_prefix: str = "",
) -> Dict[str, Any]:
    """Lower Clang -S output into isolated Plan 9 rodata + TEXT blocks (callable in unit tests)."""
    sig_info = parse_go_signature(go_sig, slice_mode=slice_mode)
    func_name, body_items, rodata_blobs = parse_rodata_and_func(asm_text, c_func)

    go_name = sig_info["go_name"]
    local_labels: Dict[str, str] = {}
    for kind, val in body_items:
        if kind == "label":
            local_labels[val] = sanitize_label(val, prefix=label_prefix)

    epilogue_label = f"_{label_prefix}c2p9_epilogue" if label_prefix else "_c2p9_epilogue"
    sym_prefix = f"__c2p9_{go_name}_"
    rodata_syms: Dict[str, Tuple[str, bytes]] = {
        raw_lbl: (f"{sym_prefix}ro{idx}", blob)
        for idx, (raw_lbl, blob) in enumerate(sorted(rodata_blobs.items()))
    }

    fp_paired = has_paired_fp_spill_restore(body_items)

    plan9_ops: List[Tuple[str, Any]] = []
    raw_insns_to_encode: List[str] = []
    used_rodata: Dict[str, Tuple[str, bytes]] = {}
    stack_delta_max = 0
    sp_depth = 0
    sp_allocs = 0
    sp_frees = 0
    spill_ops = 0

    i = 0
    n_items = len(body_items)
    while i < n_items:
        kind, val = body_items[i]
        if kind == "label":
            plan9_ops.append(("raw", f"{local_labels[val]}:"))
            i += 1
            continue

        insn = val.strip()
        op = insn.split(None, 1)[0].lower()

        # Hard safety gates
        if op in FORBIDDEN_OPS:
            raise TranspileError(
                f"Forbidden instruction {op!r} in {func_name}: {insn!r} "
                "(no BL/BLR/calls allowed in leaf Go Plan 9 / SVE kernels)"
            )
        if FORBIDDEN_ALWAYS_RE.search(insn):
            raise TranspileError(
                f"Forbidden reserved Go register (x28/g, x18, x30/lr) touched: {insn!r}"
            )
        if FP_REG_RE.search(insn) and not fp_paired:
            raise TranspileError(
                f"Frame pointer (x29/fp) modified without paired stack spill/restore in {func_name}: {insn!r}"
            )

        # Native Go Plan 9 stack adjustments (keeps Go runtime `pcsp` tables exact)
        m_sub_sp = re.match(r"^sub\s+sp,\s*sp,\s*#(\d+|0x[0-9a-f]+)$", insn, re.I)
        if m_sub_sp:
            imm = int(m_sub_sp.group(1), 0)
            sp_depth += imm
            sp_allocs += 1
            stack_delta_max = max(stack_delta_max, sp_depth)
            if stack_delta_max > 512:
                raise TranspileError(f"Stack allocation {stack_delta_max}B exceeds safe NOSPLIT budget (512B)")
            plan9_ops.append(("raw", f"\tSUB ${imm}, RSP"))
            i += 1
            continue

        m_add_sp = re.match(r"^add\s+sp,\s*sp,\s*#(\d+|0x[0-9a-f]+)$", insn, re.I)
        if m_add_sp:
            imm = int(m_add_sp.group(1), 0)
            sp_depth = max(0, sp_depth - imm)
            sp_frees += 1
            plan9_ops.append(("raw", f"\tADD ${imm}, RSP"))
            i += 1
            continue

        m_pre_sp = re.match(r"^(str|stp)\s+(.+?),\s*\[\s*sp\s*,\s*#-(\d+|0x[0-9a-f]+)\s*\]!$", insn, re.I)
        if m_pre_sp:
            st_op, st_regs, imm_s = m_pre_sp.group(1), m_pre_sp.group(2), m_pre_sp.group(3)
            imm = int(imm_s, 0)
            sp_depth += imm
            sp_allocs += 1
            stack_delta_max = max(stack_delta_max, sp_depth)
            if stack_delta_max > 512:
                raise TranspileError(f"Stack allocation {stack_delta_max}B exceeds safe NOSPLIT budget (512B)")
            plan9_ops.append(("raw", f"\tSUB ${imm}, RSP"))
            idx = len(raw_insns_to_encode)
            raw_insns_to_encode.append(f"{st_op} {st_regs}, [sp]")
            plan9_ops.append(("word", idx))
            i += 1
            continue

        m_post_sp = re.match(r"^(ldr|ldp)\s+(.+?),\s*\[\s*sp\s*\]\s*,\s*#(\d+|0x[0-9a-f]+)$", insn, re.I)
        if m_post_sp:
            ld_op, ld_regs, imm_s = m_post_sp.group(1), m_post_sp.group(2), m_post_sp.group(3)
            imm = int(imm_s, 0)
            sp_depth = max(0, sp_depth - imm)
            sp_frees += 1
            idx = len(raw_insns_to_encode)
            raw_insns_to_encode.append(f"{ld_op} {ld_regs}, [sp]")
            plan9_ops.append(("word", idx))
            plan9_ops.append(("raw", f"\tADD ${imm}, RSP"))
            i += 1
            continue

        # Defer .rodata `adrp` until its `:lo12:` consumer
        m_adrp = re.match(r"^adrp\s+(x\d+|fp),\s*([A-Za-z0-9_.$]+)$", insn, re.I)
        if m_adrp:
            ro_lbl = m_adrp.group(2)
            if ro_lbl not in rodata_syms:
                raise TranspileError(f"Unsupported external symbol in adrp: {insn!r}")
            i += 1
            continue

        if ":lo12:" in insn:
            m_add = re.match(r"^add\s+(x\d+|fp),\s*(x\d+|fp),\s*:lo12:([A-Za-z0-9_.$]+)$", insn, re.I)
            m_ldr = re.match(
                r"^(ldr|ldrb|ldrh|ldrsw|ldrsh|ldrsb)\s+([qdsxw]\d+|fp),\s*\[\s*(x\d+|fp),\s*:lo12:([A-Za-z0-9_.$]+)\s*\]$",
                insn, re.I,
            )
            if m_add:
                dst_x, _, ro_lbl = m_add.group(1), m_add.group(2), m_add.group(3)
                if ro_lbl not in rodata_syms:
                    raise TranspileError(f"External rodata symbol in :lo12: add: {insn!r}")
                sym_name, blob = rodata_syms[ro_lbl]
                used_rodata[ro_lbl] = (sym_name, blob)
                plan9_ops.append(("raw", f"\tMOVD ${sym_name}<>(SB), {map_gpr(dst_x)}"))
                i += 1
                continue
            if m_ldr:
                ld_op, dst, base_x, ro_lbl = (
                    m_ldr.group(1).lower(), m_ldr.group(2).lower(), m_ldr.group(3).lower(), m_ldr.group(4)
                )
                if ro_lbl not in rodata_syms:
                    raise TranspileError(f"External rodata symbol in :lo12: ldr: {insn!r}")
                sym_name, blob = rodata_syms[ro_lbl]
                used_rodata[ro_lbl] = (sym_name, blob)
                p9_base = map_gpr(base_x)
                plan9_ops.append(("raw", f"\tMOVD ${sym_name}<>(SB), {p9_base}"))
                dst_reg = "R29" if dst == "fp" else (f"R{dst[1:]}" if dst[0] in ("x", "w") else dst[1:])
                if ld_op == "ldr" and dst.startswith("q"):
                    plan9_ops.append(("raw", f"\tVLD1 ({p9_base}), [V{dst[1:]}.B16]"))
                elif ld_op == "ldr" and dst.startswith("d"):
                    plan9_ops.append(("raw", f"\tFMOVD ({p9_base}), F{dst[1:]}"))
                elif ld_op == "ldr" and dst.startswith("s"):
                    plan9_ops.append(("raw", f"\tFMOVS ({p9_base}), F{dst[1:]}"))
                elif ld_op == "ldr" and (dst.startswith("x") or dst == "fp"):
                    plan9_ops.append(("raw", f"\tMOVD ({p9_base}), {dst_reg}"))
                elif ld_op == "ldr" and dst.startswith("w"):
                    plan9_ops.append(("raw", f"\tMOVWU ({p9_base}), {dst_reg}"))
                elif ld_op == "ldrb":
                    plan9_ops.append(("raw", f"\tMOVBU ({p9_base}), {dst_reg}"))
                elif ld_op == "ldrh":
                    plan9_ops.append(("raw", f"\tMOVHU ({p9_base}), {dst_reg}"))
                elif ld_op == "ldrsw":
                    plan9_ops.append(("raw", f"\tMOVW ({p9_base}), {dst_reg}"))
                elif ld_op == "ldrsh":
                    plan9_ops.append(("raw", f"\tMOVH ({p9_base}), {dst_reg}"))
                elif ld_op == "ldrsb":
                    plan9_ops.append(("raw", f"\tMOVB ({p9_base}), {dst_reg}"))
                else:
                    raise TranspileError(f"Unsupported :lo12: load form: {insn!r}")
                i += 1
                continue
            raise TranspileError(f"Unsupported :lo12: relocation expression: {insn!r}")

        if ":got:" in insn or "@PAGE" in insn or ".LJTI" in insn:
            raise TranspileError(f"Unsupported relocation expression: {insn!r}")

        br = try_translate_branch(insn, local_labels, epilogue_label)
        if br is not None:
            if i == n_items - 1 and br.strip() == f"B {epilogue_label}":
                i += 1
                continue
            plan9_ops.append(("raw", br))
            i += 1
            continue

        if op in ("ldr", "ldp", "str", "stp") and re.search(r"\[\s*sp(?:\s*,|\s*\])", insn, re.I):
            spill_ops += 1

        idx = len(raw_insns_to_encode)
        raw_insns_to_encode.append(insn)
        plan9_ops.append(("word", idx))
        i += 1

    if sp_allocs > 0 and sp_frees == 0:
        raise TranspileError(f"Unbalanced stack allocation in {func_name}: SUB SP without matching ADD SP")

    encoded = batch_encode_words(raw_insns_to_encode, clang_path, objdump_path, march)

    rodata_lines = emit_rodata_plan9(used_rodata) if used_rodata else []
    text_lines: List[str] = [
        f"// {sig_info['signature']} (-march={march}, c_func={func_name})",
        f"TEXT ·{go_name}(SB), NOSPLIT, $0-{sig_info['argsize']}",
    ]
    if sig_info["prologue"]:
        text_lines.append("\t// ABI0 prologue (" + "; ".join(sig_info["c_params_desc"]) + ")")
        text_lines.extend(sig_info["prologue"])
        text_lines.append("")

    has_epilogue_branch = False
    for kind, val in plan9_ops:
        if kind == "raw":
            if epilogue_label in val:
                has_epilogue_branch = True
            text_lines.append(val)
        else:
            word_hex, disasm = encoded[val]
            text_lines.append(f"\tWORD $0x{word_hex} // {disasm}")

    if has_epilogue_branch:
        text_lines.append(f"{epilogue_label}:")
    if sig_info["epilogue"]:
        text_lines.extend(sig_info["epilogue"])
    text_lines.append("\tRET")
    text_lines.append("")

    return {
        "go_name": go_name,
        "c_func": func_name,
        "march": march,
        "signature": sig_info["signature"],
        "argsize": sig_info["argsize"],
        "word_count": len(encoded),
        "rodata_symbols": len(used_rodata),
        "stack_delta_max": stack_delta_max,
        "spill_ops": spill_ops,
        "fp_spilled_paired": fp_paired,
        "rodata_lines": rodata_lines,
        "text_lines": text_lines,
    }


VALID_OPT_LEVELS = ("O3", "O2", "Os", "auto")


def analyze_unit_health(unit: Dict[str, Any], c_source: str = "") -> Dict[str, Any]:
    """Check generated kernel size & stack-spill metrics to surface I-cache bloat early."""
    word_count = int(unit.get("word_count", 0))
    stack_delta_max = int(unit.get("stack_delta_max", 0))
    spill_ops = int(unit.get("spill_ops", 0))
    code_bytes = word_count * 4
    has_always_inline = "always_inline" in (c_source or "")

    warnings: List[Dict[str, Any]] = []
    if word_count > 1000:
        warnings.append({
            "code": "CODE_BLOAT",
            "detail": f"Symbol emits {word_count} WORDs ({code_bytes}B > 4000B L1 I-cache budget); consider splitting slow copy paths out of loop or trying -O2/-Os.",
        })
    if stack_delta_max > 128 or spill_ops >= 24:
        warnings.append({
            "code": "REG_SPILL",
            "detail": f"Stack frame {stack_delta_max}B with {spill_ops} SP load/store op(s) (>128B or >=24 ops); high register pressure causes stack spill reloads.",
        })
    if stack_delta_max > 384:
        warnings.append({
            "code": "NOSPLIT_PRESSURE",
            "detail": f"Stack frame {stack_delta_max}B approaches 512B NOSPLIT safety ceiling.",
        })
    if has_always_inline and word_count > 600:
        warnings.append({
            "code": "ALWAYS_INLINE_BLOAT",
            "detail": f"`always_inline` present with {word_count} WORDs; keep variable-length/fallback copy helpers out-of-line inside state-machine loops.",
        })
    return {
        "code_bytes": code_bytes,
        "spill_ops": spill_ops,
        "stack_delta_max": stack_delta_max,
        "health_warnings": warnings,
    }


def _compile_and_lower_with_opt(
    c_path: Path,
    go_sig: str,
    march: str,
    clang_path: str,
    objdump_path: str,
    c_func: Optional[str],
    slice_mode: str,
    extra_cflags: Optional[List[str]],
    opt_level: str,
    label_prefix: str = "",
) -> Tuple[str, Dict[str, Any], Dict[str, Any], Optional[Dict[str, Any]]]:
    c_src = c_path.read_text(encoding="utf-8", errors="ignore") if c_path.is_file() else ""

    def run_one(lvl: str) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        ckwargs: Dict[str, Any] = {"extra_cflags": extra_cflags}
        if lvl != "O3":
            ckwargs["opt_level"] = lvl
        asm_text = compile_c_to_asm(c_path, march, clang_path, **ckwargs)
        u = lower_clang_assembly(
            asm_text=asm_text,
            go_sig=go_sig,
            march=march,
            clang_path=clang_path,
            objdump_path=objdump_path,
            c_func=c_func,
            slice_mode=slice_mode,
            label_prefix=label_prefix,
        )
        return u, analyze_unit_health(u, c_src)

    if opt_level != "auto":
        unit, health = run_one(opt_level)
        return opt_level, unit, health, None

    o3_unit, o3_health = run_one("O3")
    o3_codes = {w["code"] for w in o3_health["health_warnings"]}
    if not (o3_codes & {"CODE_BLOAT", "REG_SPILL"}):
        return "O3", o3_unit, o3_health, {
            "mode": "auto",
            "selected": "O3",
            "reason": "O3 passed I-cache & stack-spill health gates directly",
            "tried": {"O3": {"word_count": o3_unit["word_count"], "stack_delta_max": o3_unit["stack_delta_max"]}},
        }

    candidates: Dict[str, Tuple[Dict[str, Any], Dict[str, Any]]] = {"O3": (o3_unit, o3_health)}
    o2_unit, o2_health = run_one("O2")
    candidates["O2"] = (o2_unit, o2_health)
    if any(w["code"] == "CODE_BLOAT" for w in o2_health["health_warnings"]):
        os_unit, os_health = run_one("Os")
        candidates["Os"] = (os_unit, os_health)

    best_lvl = "O3"
    qualifying: List[Tuple[str, Dict[str, Any], Dict[str, Any]]] = []
    for lvl in ("O2", "Os"):
        if lvl not in candidates:
            continue
        cu, ch = candidates[lvl]
        stack_drop = (
            (o3_unit["stack_delta_max"] - cu["stack_delta_max"]) >= max(16, int(0.25 * o3_unit["stack_delta_max"]))
            if o3_unit["stack_delta_max"] > 0
            else False
        )
        word_drop = (
            (o3_unit["word_count"] - cu["word_count"]) >= max(10, int(0.20 * o3_unit["word_count"]))
            if o3_unit["word_count"] > 0
            else False
        )
        if stack_drop or word_drop:
            qualifying.append((lvl, cu, ch))

    if qualifying:
        qualifying.sort(key=lambda item: (item[1]["stack_delta_max"], item[1]["word_count"]))
        best_lvl = qualifying[0][0]
    best_unit, best_health = candidates[best_lvl]
    return best_lvl, best_unit, best_health, {
        "mode": "auto",
        "selected": best_lvl,
        "tried": {
            lvl: {"word_count": u["word_count"], "stack_delta_max": u["stack_delta_max"], "spill_ops": u.get("spill_ops", 0)}
            for lvl, (u, _) in candidates.items()
        },
    }


def compile_c_to_asm(
    c_path: Path,
    march: str,
    clang_path: str,
    extra_cflags: Optional[List[str]] = None,
    opt_level: str = "O3",
) -> str:
    if opt_level not in VALID_OPT_LEVELS:
        raise TranspileError(f"Unsupported --opt-level {opt_level!r}; expected one of {VALID_OPT_LEVELS}")
    with tempfile.TemporaryDirectory(prefix="c2plan9-") as td:
        s_out = Path(td) / "compiled.s"
        clang_cmd = [
            clang_path,
            f"-{opt_level}",
            "-ffreestanding",
            "-fno-builtin",
            "-fno-stack-protector",
            "-ffixed-x28",
            "-ffixed-x18",
            "-ffixed-x30",
            "-mno-outline-atomics",
            "-fno-asynchronous-unwind-tables",
            "-fno-unwind-tables",
            "-fomit-frame-pointer",
            "-fno-jump-tables",
            "-march=" + march,
            *(extra_cflags or []),
            "-S",
            str(c_path),
            "-o",
            str(s_out),
        ]
        proc = subprocess.run(clang_cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        if proc.returncode != 0:
            raise TranspileError(f"Clang compilation failed:\n{proc.stdout}")
        return s_out.read_text(encoding="utf-8")


def transpile(
    c_path: Path,
    go_sig: str,
    march: str,
    clang_path: str,
    objdump_path: str,
    c_func: Optional[str] = None,
    slice_mode: str = "ptr-len",
    build_tags: str = "arm64 && !noasmtest",
    extra_cflags: Optional[List[str]] = None,
    go_bin: Optional[str] = None,
    opt_level: str = "auto",
) -> Dict[str, Any]:
    chosen_opt, unit, health, opt_cmp = _compile_and_lower_with_opt(
        c_path=c_path,
        go_sig=go_sig,
        march=march,
        clang_path=clang_path,
        objdump_path=objdump_path,
        c_func=c_func,
        slice_mode=slice_mode,
        extra_cflags=extra_cflags,
        opt_level=opt_level,
        label_prefix="",
    )

    legacy_tags = to_legacy_build_tags(build_tags)
    out_lines: List[str] = [
        f"// Code generated by c2plan9.py from {c_path.name} ({unit['c_func']}); DO NOT EDIT.",
        f"// Clang: {clang_path} | -march={march} | -{chosen_opt}",
        f"//go:build {build_tags}",
        f"// +build {legacy_tags}",
        "",
        '#include "textflag.h"',
        "",
    ]
    out_lines.extend(unit["rodata_lines"])
    out_lines.extend(unit["text_lines"])
    asm_output = "\n".join(out_lines)

    go_asm_verified = False
    if go_bin:
        verify_go_asm(asm_output, go_bin)
        go_asm_verified = True

    out: Dict[str, Any] = {
        "go_name": unit["go_name"],
        "c_func": unit["c_func"],
        "march": march,
        "opt_level": chosen_opt,
        "argsize": unit["argsize"],
        "word_count": unit["word_count"],
        "code_bytes": health["code_bytes"],
        "spill_ops": health["spill_ops"],
        "rodata_symbols": unit["rodata_symbols"],
        "stack_delta_max": unit["stack_delta_max"],
        "fp_spilled_paired": unit["fp_spilled_paired"],
        "health_warnings": health["health_warnings"],
        "go_asm_verified": go_asm_verified,
        "asm": asm_output,
    }
    if opt_cmp is not None:
        out["opt_comparison"] = opt_cmp
    return out


def transpile_batch(
    manifest_path: Path,
    clang_path: str,
    objdump_path: str,
    cli_include_dirs: Optional[List[Path]] = None,
    cli_cflags: Optional[List[str]] = None,
    cli_output: Optional[Path] = None,
    cli_emit_go: Optional[Path] = None,
    cli_package: Optional[str] = None,
    go_bin: Optional[str] = None,
    cli_opt_level: str = "auto",
) -> Dict[str, Any]:
    """Compile multiple C/macro variants into one combined *_arm64.s + *_arm64.go."""
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    base_dir = manifest_path.resolve().parent

    def res_path(p_str: str) -> Path:
        p = Path(p_str)
        return p if p.is_absolute() else (base_dir / p).resolve()

    build_tags = manifest.get("build_tags") or "arm64 && !noasmtest"
    pkg_name = cli_package or manifest.get("package")
    output_s = cli_output or (res_path(manifest["output_s"]) if manifest.get("output_s") else None)
    output_go = cli_emit_go or (res_path(manifest["output_go"]) if manifest.get("output_go") else None)
    if not output_s:
        raise TranspileError("Batch manifest must set `output_s` or pass --output")

    shared_cflags: List[str] = list(manifest.get("cflags") or []) + list(cli_cflags or [])
    for inc in manifest.get("include_dirs") or []:
        shared_cflags.append(f"-I{res_path(inc)}")
    for inc in cli_include_dirs or []:
        shared_cflags.append(f"-I{inc}")

    variants = manifest.get("variants") or []
    if not variants:
        raise TranspileError("Batch manifest `variants` must be a non-empty array")

    def _variant_cflags(v: Dict[str, Any]) -> List[str]:
        vcflags = list(shared_cflags)
        defines = v.get("defines") or {}
        if isinstance(defines, dict):
            for dk, dv in defines.items():
                vcflags.append(f"-D{dk}" if dv is True else f"-D{dk}={dv}")
        elif isinstance(defines, list):
            for d in defines:
                vcflags.append(f"-D{d}")
        vcflags.extend(v.get("cflags") or [])
        if v.get("no_vectorize"):
            vcflags.extend(["-fno-vectorize", "-fno-slp-vectorize"])
        return vcflags

    seen_fingerprints: Dict[Tuple[Any, ...], str] = {}
    for v in variants:
        c_path = res_path(v["input"])
        go_sig = v["go_sig"]
        march = v.get("march") or "armv8-a+sve"
        c_func = v.get("c_func")
        slice_mode = v.get("slice_mode") or "ptr-len"
        v_opt = v.get("opt_level") or manifest.get("opt_level") or cli_opt_level or "auto"
        vcflags = _variant_cflags(v)
        fp_key = (str(c_path), c_func or "", march, v_opt, tuple(sorted(vcflags)), slice_mode)
        if fp_key in seen_fingerprints and not v.get("allow_duplicate"):
            raise TranspileError(
                f"Duplicate identical variant in batch manifest ({go_sig} duplicates {seen_fingerprints[fp_key]}); "
                "share a single .s symbol from Go wrappers to avoid I-cache bloat, or set allow_duplicate: true"
            )
        seen_fingerprints.setdefault(fp_key, go_sig)

    rodata_all: List[str] = []
    text_all: List[str] = []
    go_decls: List[str] = []
    summaries: List[Dict[str, Any]] = []

    for idx, v in enumerate(variants):
        c_path = res_path(v["input"])
        go_sig = v["go_sig"]
        march = v.get("march") or "armv8-a+sve"
        c_func = v.get("c_func")
        slice_mode = v.get("slice_mode") or "ptr-len"
        v_opt = v.get("opt_level") or manifest.get("opt_level") or cli_opt_level or "auto"
        vcflags = _variant_cflags(v)

        lbl_prefix = f"v{idx}_{sanitize_label(v.get('c_func') or go_sig.split('(')[0].split()[-1])}_"
        chosen_opt, unit, health, opt_cmp = _compile_and_lower_with_opt(
            c_path=c_path,
            go_sig=go_sig,
            march=march,
            clang_path=clang_path,
            objdump_path=objdump_path,
            c_func=c_func,
            slice_mode=slice_mode,
            extra_cflags=vcflags,
            opt_level=v_opt,
            label_prefix=lbl_prefix,
        )
        rodata_all.extend(unit["rodata_lines"])
        text_all.extend(unit["text_lines"])
        go_decls.append(f"//go:noescape\n{unit['signature']}")
        v_summary: Dict[str, Any] = {
            "go_name": unit["go_name"],
            "c_func": unit["c_func"],
            "march": march,
            "opt_level": chosen_opt,
            "argsize": unit["argsize"],
            "word_count": unit["word_count"],
            "code_bytes": health["code_bytes"],
            "spill_ops": health["spill_ops"],
            "rodata_symbols": unit["rodata_symbols"],
            "stack_delta_max": unit["stack_delta_max"],
            "health_warnings": health["health_warnings"],
        }
        if opt_cmp is not None:
            v_summary["opt_comparison"] = opt_cmp
        summaries.append(v_summary)

    legacy_tags = to_legacy_build_tags(build_tags)
    header: List[str] = [
        f"// Code generated by c2plan9.py (batch) from {manifest_path.name}; DO NOT EDIT.",
        f"// Clang: {clang_path} | variants={len(variants)}",
        f"//go:build {build_tags}",
        f"// +build {legacy_tags}",
        "",
        '#include "textflag.h"',
        "",
    ]
    asm_output = "\n".join(header + rodata_all + text_all)

    go_asm_verified = False
    if go_bin:
        verify_go_asm(asm_output, go_bin)
        go_asm_verified = True

    output_s.parent.mkdir(parents=True, exist_ok=True)
    output_s.write_text(asm_output, encoding="utf-8")

    if output_go:
        if not pkg_name:
            raise TranspileError("Batch manifest with `output_go` requires `package` or --package")
        go_src = (
            "// Code generated by c2plan9.py (batch); DO NOT EDIT.\n"
            f"//go:build {build_tags}\n"
            f"// +build {legacy_tags}\n\n"
            f"package {pkg_name}\n\n"
            + "\n\n".join(go_decls)
            + "\n"
        )
        output_go.parent.mkdir(parents=True, exist_ok=True)
        output_go.write_text(go_src, encoding="utf-8")

    return {
        "mode": "batch",
        "output": str(output_s),
        "output_go": str(output_go) if output_go else None,
        "variant_count": len(variants),
        "total_words": sum(s["word_count"] for s in summaries),
        "go_asm_verified": go_asm_verified,
        "variants": summaries,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--batch", type=Path, help="Batch manifest JSON to compile & merge multiple variants")
    ap.add_argument("--input", type=Path, help="Input freestanding C file (single-variant mode)")
    ap.add_argument("--output", type=Path, help="Output Go Plan 9 *_arm64.s file")
    ap.add_argument("--go-sig", help='Go function signature, e.g. "func SumU64(a []uint64) uint64"')
    ap.add_argument("--c-func", help="C function name (optional when C file defines one function)")
    ap.add_argument("--march", default="armv8-a+sve", help="Clang -march value (default: armv8-a+sve)")
    ap.add_argument("--opt-level", choices=list(VALID_OPT_LEVELS), default="auto", help="Clang optimization level (default: auto; tries O2/Os only on CODE_BLOAT/REG_SPILL)")
    ap.add_argument("--slice-mode", choices=["ptr-len", "ptr-len-cap"], default="ptr-len")
    ap.add_argument("--build-tags", default="arm64 && !noasmtest")
    ap.add_argument("--clang", help="Explicit clang executable path")
    ap.add_argument("--objdump", help="Explicit objdump/llvm-objdump path")
    ap.add_argument("--go", dest="go_bin", help="Verify generated .s with this Go binary's `go tool asm`")
    ap.add_argument("-I", "--include-dir", action="append", type=Path, help="Header include directory (repeatable)")
    ap.add_argument("--cflag", action="append", help="Extra Clang compiler flag (repeatable; use --cflag=...)")
    ap.add_argument("--no-vectorize", action="store_true", help="Disable Clang auto-vectorization (true scalar tier)")
    ap.add_argument("--emit-go-decl", type=Path, help="Optional: also emit matching *_arm64.go declaration file")
    ap.add_argument("--package", help="Go package name (required with --emit-go-decl)")
    args = ap.parse_args()

    try:
        clang_path = find_executable(args.clang, DEFAULT_CLANG_CANDIDATES, ("sonic_llvm19", "clang", "encoder"))
        objdump_path = find_executable(args.objdump, DEFAULT_OBJDUMP_CANDIDATES, ("objdump",))
        extra_cflags = list(args.cflag or [])
        for inc in args.include_dir or []:
            extra_cflags.append(f"-I{inc}")
        if args.no_vectorize:
            extra_cflags.extend(["-fno-vectorize", "-fno-slp-vectorize"])

        if args.batch:
            res = transpile_batch(
                manifest_path=args.batch,
                clang_path=clang_path,
                objdump_path=objdump_path,
                cli_include_dirs=args.include_dir,
                cli_cflags=args.cflag,
                cli_output=args.output,
                cli_emit_go=args.emit_go_decl,
                cli_package=args.package,
                go_bin=args.go_bin,
                cli_opt_level=args.opt_level,
            )
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0

        if not args.input or not args.output or not args.go_sig:
            raise TranspileError("Single-variant mode requires --input, --output, and --go-sig (or pass --batch)")

        res = transpile(
            c_path=args.input,
            go_sig=args.go_sig,
            march=args.march,
            clang_path=clang_path,
            objdump_path=objdump_path,
            c_func=args.c_func,
            slice_mode=args.slice_mode,
            build_tags=args.build_tags,
            extra_cflags=extra_cflags,
            go_bin=args.go_bin,
            opt_level=args.opt_level,
        )
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(res["asm"], encoding="utf-8")

        if args.emit_go_decl:
            if not args.package:
                raise TranspileError("--package is required with --emit-go-decl")
            legacy = to_legacy_build_tags(args.build_tags)
            decl = (
                f"// Code generated by c2plan9.py; DO NOT EDIT.\n"
                f"//go:build {args.build_tags}\n"
                f"// +build {legacy}\n\n"
                f"package {args.package}\n\n"
                f"//go:noescape\n"
                f"{args.go_sig.strip()}\n"
            )
            args.emit_go_decl.parent.mkdir(parents=True, exist_ok=True)
            args.emit_go_decl.write_text(decl, encoding="utf-8")

        summary = {k: v for k, v in res.items() if k != "asm"}
        summary["output"] = str(args.output)
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0
    except (TranspileError, OSError, ValueError) as exc:
        sys.stderr.write(f"c2plan9: ERROR: {exc}\n")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
