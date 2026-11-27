#!/usr/bin/env python3
"""Compile freestanding ARM64 C Intrinsics (NEON/SVE/CRC/Crypto) via Clang into Go Plan 9 .s.

Design (Clang-only, Go 1.16+ compatible):
  1. Compiles C source with Clang using Go-runtime-safe flags:
       -O3 -ffreestanding -fno-builtin -fno-stack-protector
       -ffixed-x28 -ffixed-x18 -mno-outline-atomics -fno-asynchronous-unwind-tables
       -fomit-frame-pointer -march=armv8-a[+ext] -S
  2. Parses Clang assembly output:
       - Hard-rejects BL/BLR/SVC/BRK, external relocations, and any touch of x28/w28/x18/w18.
       - Extracts local .rodata constant pools into Go Plan 9 DATA/GLOBL RODATA symbols.
       - Keeps control-flow labels & translates all ARM64 branch instructions to native
         Go Plan 9 branches (B, BEQ, BNE, ..., CBZ/CBNZ/CBZW/CBNZW, TBZ/TBNZ).
       - Rewrites every internal `ret` to `B _c2p9_epilogue` (handles multi-return safely).
       - Rewrites local .rodata `adrp + add/ldr` pairs to Plan 9 `MOVD $sym<>(SB), Rn` + load.
       - Batch-assembles all remaining data/NEON/SVE/CRC/Crypto instructions in ONE
         `clang -c` + `objdump -d` pass to emit verified `WORD $0x<hex> // <asm>` lines.
  3. Synthesizes exact Go ABI0 prologue (FP -> AAPCS64 R0..R7 / F0..F7) and epilogue
     (R0[, R1] / F0 -> ret+offset(FP); RET) directly from `--go-sig`.
  4. Optional `--go` verification runs `go tool asm` on the generated `.s` to guarantee
     the target Go toolchain (including Go 1.16) accepts every line cleanly.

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

FORBIDDEN_REGS_RE = re.compile(r"\b(?:x28|w28|x18|w18)\b", re.I)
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
        # Check if item has both name and type: e.g. "a []byte" or "dst, src []byte"
        # Single token that looks like a type (starts with * or [] or known type or pkg.Type)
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
        # All items were unnamed types (e.g., custom struct names or single return)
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

    # Go ABI0: return values start at 8-byte aligned offset after arguments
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


def sanitize_label(lbl: str) -> str:
    s = re.sub(r"[^A-Za-z0-9_]", "_", lbl.lstrip("."))
    if not s or s[0].isdigit():
        s = "L_" + s
    return s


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
    """Parse Clang -S ARM64 assembly into (func_name, body_items, rodata_blobs).

    body_items entries are ("label", raw_label) or ("insn", raw_instruction).
    """
    lines = asm_text.splitlines()
    section = ".text"
    rodata: Dict[str, bytearray] = {}
    cur_ro_label: Optional[str] = None

    functions: Dict[str, List[Tuple[str, str]]] = {}
    cur_func: Optional[str] = None

    for raw in lines:
        # Strip inline // comments (Clang ARM64 uses // comments)
        line = re.sub(r"//.*$", "", raw).strip()
        if not line:
            continue

        # Section switches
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

        # Handle .rodata constant pools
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

        # Skip metadata directives in .text
        if line.startswith("."):
            # Local labels like .LBB0_1:
            m_local = re.match(r"^(\.[A-Za-z0-9_.$]+):$", line)
            if m_local and cur_func is not None:
                functions[cur_func].append(("label", m_local.group(1)))
            elif line.startswith(".Lfunc_end"):
                cur_func = None
            continue

        # Global/function label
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


def map_gpr(reg: str) -> str:
    r = reg.lower().strip()
    if r in ("xzr", "wzr"):
        return "ZR"
    if r in ("sp", "wsp"):
        return "RSP"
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

        # Verify zero relocations in batch.o
        readelf = shutil.which("readelf") or shutil.which("llvm-readelf")
        if readelf:
            rp = subprocess.run([readelf, "-r", str(o_path)], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            if rp.returncode == 0 and "R_AARCH64_" in rp.stdout:
                raise TranspileError(f"Unexpected relocation in encoded instructions:\n{rp.stdout}")

        dp = subprocess.run([objdump_path, "-d", str(o_path)], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        if dp.returncode != 0:
            raise TranspileError(f"objdump failed:\n{dp.stdout}")

        # Parse lines like: "   0: 25d8e3e0  ptrue p0.d" or llvm-objdump "       0: 25d8e3e0  ptrue p0.d"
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
        # Pad to 8-byte boundary for clean DATA lines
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
) -> Dict[str, Any]:
    sig_info = parse_go_signature(go_sig, slice_mode=slice_mode)

    with tempfile.TemporaryDirectory(prefix="c2plan9-") as td:
        s_out = Path(td) / "compiled.s"
        clang_cmd = [
            clang_path,
            "-O3",
            "-ffreestanding",
            "-fno-builtin",
            "-fno-stack-protector",
            "-ffixed-x28",
            "-ffixed-x18",
            "-mno-outline-atomics",
            "-fno-asynchronous-unwind-tables",
            "-fno-unwind-tables",
            "-fomit-frame-pointer",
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

        asm_text = s_out.read_text(encoding="utf-8")

    func_name, body_items, rodata_blobs = parse_rodata_and_func(asm_text, c_func)

    # Collect all local labels inside function
    local_labels: Dict[str, str] = {}
    for kind, val in body_items:
        if kind == "label":
            local_labels[val] = sanitize_label(val)

    epilogue_label = "_c2p9_epilogue"

    # Build rodata symbol map for referenced constants
    rodata_syms: Dict[str, Tuple[str, bytes]] = {}
    sym_prefix = f"__c2p9_{sig_info['go_name']}_"
    for idx, (raw_lbl, blob) in enumerate(sorted(rodata_blobs.items())):
        rodata_syms[raw_lbl] = (f"{sym_prefix}ro{idx}", blob)

    # Walk body items: enforce hard safety gates, handle branches & adrp/.rodata, collect data insns
    plan9_ops: List[Tuple[str, Any]] = []  # ("raw", line) or ("word", insn_idx)
    raw_insns_to_encode: List[str] = []
    used_rodata: Dict[str, Tuple[str, bytes]] = {}
    stack_delta_max = 0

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
        if FORBIDDEN_REGS_RE.search(insn):
            raise TranspileError(
                f"Forbidden reserved Go register (x28/g or x18) touched: {insn!r}"
            )
        if re.search(r"\b(?:x29|w29|x30|w30|fp|lr)\b", insn, re.I):
            raise TranspileError(
                f"Frame/link register (x29/x30) modified in leaf kernel: {insn!r}"
            )

        # Track leaf stack adjustment (must stay well within Go NOSPLIT guard <= 512B)
        m_sub_sp = re.match(r"^sub\s+sp,\s*sp,\s*#(\d+|0x[0-9a-f]+)$", insn, re.I)
        if m_sub_sp:
            stack_delta_max = max(stack_delta_max, int(m_sub_sp.group(1), 0))
            if stack_delta_max > 512:
                raise TranspileError(
                    f"Stack allocation {stack_delta_max}B exceeds safe NOSPLIT budget (512B)"
                )

        # Handle local .rodata adrp (deferred: Clang scheduler may insert independent
        # instructions between `adrp xN, sym` and its `:lo12:sym` consumer).
        m_adrp = re.match(r"^adrp\s+(x\d+),\s*([A-Za-z0-9_.$]+)$", insn, re.I)
        if m_adrp:
            ro_lbl = m_adrp.group(2)
            if ro_lbl not in rodata_syms:
                raise TranspileError(f"Unsupported external symbol in adrp: {insn!r}")
            # Emit nothing here; materialized directly when the :lo12: consumer runs.
            i += 1
            continue

        # Handle `:lo12:` consumers of local .rodata symbols (add or ldr/ldrb/ldrh)
        if ":lo12:" in insn:
            m_add = re.match(
                r"^add\s+(x\d+),\s*(x\d+),\s*:lo12:([A-Za-z0-9_.$]+)$",
                insn, re.I,
            )
            m_ldr = re.match(
                r"^(ldr|ldrb|ldrh|ldrsw|ldrsh|ldrsb)\s+([qdsxw]\d+),\s*\[\s*(x\d+),\s*:lo12:([A-Za-z0-9_.$]+)\s*\]$",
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
                if ld_op == "ldr" and dst.startswith("q"):
                    plan9_ops.append(("raw", f"\tVLD1 ({p9_base}), [V{dst[1:]}.B16]"))
                elif ld_op == "ldr" and dst.startswith("d"):
                    plan9_ops.append(("raw", f"\tFMOVD ({p9_base}), F{dst[1:]}"))
                elif ld_op == "ldr" and dst.startswith("s"):
                    plan9_ops.append(("raw", f"\tFMOVS ({p9_base}), F{dst[1:]}"))
                elif ld_op == "ldr" and dst.startswith("x"):
                    plan9_ops.append(("raw", f"\tMOVD ({p9_base}), R{dst[1:]}"))
                elif ld_op == "ldr" and dst.startswith("w"):
                    plan9_ops.append(("raw", f"\tMOVWU ({p9_base}), R{dst[1:]}"))
                elif ld_op == "ldrb":
                    plan9_ops.append(("raw", f"\tMOVBU ({p9_base}), R{dst[1:]}"))
                elif ld_op == "ldrh":
                    plan9_ops.append(("raw", f"\tMOVHU ({p9_base}), R{dst[1:]}"))
                elif ld_op == "ldrsw":
                    plan9_ops.append(("raw", f"\tMOVW ({p9_base}), R{dst[1:]}"))
                elif ld_op == "ldrsh":
                    plan9_ops.append(("raw", f"\tMOVH ({p9_base}), R{dst[1:]}"))
                elif ld_op == "ldrsb":
                    plan9_ops.append(("raw", f"\tMOVB ({p9_base}), R{dst[1:]}"))
                else:
                    raise TranspileError(f"Unsupported :lo12: load form: {insn!r}")
                i += 1
                continue
            raise TranspileError(f"Unsupported :lo12: relocation expression: {insn!r}")

        # Reject any other symbolic relocation tokens
        if ":got:" in insn or "@PAGE" in insn:
            raise TranspileError(f"Unsupported relocation expression: {insn!r}")

        # Branch / ret translation
        br = try_translate_branch(insn, local_labels, epilogue_label)
        if br is not None:
            # Skip redundant trailing branch straight to epilogue if it's the final item
            if i == n_items - 1 and br.strip() == f"B {epilogue_label}":
                i += 1
                continue
            plan9_ops.append(("raw", br))
            i += 1
            continue

        # Ordinary / NEON / SVE / CRC / Crypto instruction -> batch encode as WORD
        idx = len(raw_insns_to_encode)
        raw_insns_to_encode.append(insn)
        plan9_ops.append(("word", idx))
        i += 1

    encoded = batch_encode_words(raw_insns_to_encode, clang_path, objdump_path, march)

    # Assemble final Plan 9 .s text
    legacy_tags = build_tags.replace(" && ", ",").replace(" || ", " ")
    out_lines: List[str] = [
        f"// Code generated by c2plan9.py from {c_path.name} ({func_name}); DO NOT EDIT.",
        f"// Clang: {clang_path} | -march={march}",
        f"// Go signature: {sig_info['signature']}",
        f"//go:build {build_tags}",
        f"// +build {legacy_tags}",
        "",
        '#include "textflag.h"',
        "",
    ]

    if used_rodata:
        out_lines.extend(emit_rodata_plan9(used_rodata))

    out_lines.append(f"TEXT ·{sig_info['go_name']}(SB), NOSPLIT, $0-{sig_info['argsize']}")
    if sig_info["prologue"]:
        out_lines.append("\t// ABI0 prologue (" + "; ".join(sig_info["c_params_desc"]) + ")")
        out_lines.extend(sig_info["prologue"])
        out_lines.append("")

    has_epilogue_branch = False
    for kind, val in plan9_ops:
        if kind == "raw":
            if epilogue_label in val:
                has_epilogue_branch = True
            out_lines.append(val)
        else:
            word_hex, disasm = encoded[val]
            out_lines.append(f"\tWORD $0x{word_hex} // {disasm}")

    if has_epilogue_branch:
        out_lines.append(f"{epilogue_label}:")
    if sig_info["epilogue"]:
        out_lines.extend(sig_info["epilogue"])
    out_lines.append("\tRET")
    out_lines.append("")

    asm_output = "\n".join(out_lines)

    # Optional Go assembler verification (works down to Go 1.16!)
    go_asm_verified = False
    if go_bin:
        with tempfile.TemporaryDirectory(prefix="c2plan9-goasm-") as td:
            test_s = Path(td) / "verify_arm64.s"
            test_o = Path(td) / "verify.o"
            test_s.write_text(asm_output, encoding="utf-8")
            env = dict(os.environ)
            env.pop("GOROOT", None)
            env["GOOS"] = "linux"
            env["GOARCH"] = "arm64"
            # Go 1.16+ requires -gensymabis or direct asm -I $(go env GOROOT)/pkg/include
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
            go_asm_verified = True

    return {
        "go_name": sig_info["go_name"],
        "c_func": func_name,
        "march": march,
        "argsize": sig_info["argsize"],
        "word_count": len(encoded),
        "rodata_symbols": len(used_rodata),
        "stack_delta_max": stack_delta_max,
        "go_asm_verified": go_asm_verified,
        "asm": asm_output,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--input", required=True, type=Path, help="Input freestanding C file")
    ap.add_argument("--output", required=True, type=Path, help="Output Go Plan 9 *_arm64.s file")
    ap.add_argument("--go-sig", required=True, help='Go function signature, e.g. "func SumU64(a []uint64) uint64"')
    ap.add_argument("--c-func", help="C function name (optional when C file defines one function)")
    ap.add_argument("--march", default="armv8-a+sve", help="Clang -march value (default: armv8-a+sve)")
    ap.add_argument("--slice-mode", choices=["ptr-len", "ptr-len-cap"], default="ptr-len")
    ap.add_argument("--build-tags", default="arm64 && !noasmtest")
    ap.add_argument("--clang", help="Explicit clang executable path")
    ap.add_argument("--objdump", help="Explicit objdump/llvm-objdump path")
    ap.add_argument("--go", dest="go_bin", help="Verify generated .s with this Go binary's `go tool asm`")
    ap.add_argument("-I", "--include-dir", action="append", type=Path, help="Header include directory (repeatable)")
    ap.add_argument("--cflag", action="append", help="Extra Clang compiler flag (repeatable; use --cflag=... for leading dash)")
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
        )
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(res["asm"], encoding="utf-8")

        if args.emit_go_decl:
            if not args.package:
                raise TranspileError("--package is required with --emit-go-decl")
            legacy = args.build_tags.replace(" && ", ",").replace(" || ", " ")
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
