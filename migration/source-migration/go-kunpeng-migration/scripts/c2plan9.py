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
import hashlib
import inspect
import json
import os
from pathlib import Path
import platform
import re
import shutil
import struct
import subprocess
import sys
import tempfile
from typing import Any, Dict, List, Optional, Set, Tuple

sys.dont_write_bytecode = True

_ORIG_SUBPROCESS_RUN = subprocess.run

DEFAULT_CLANG_CANDIDATES = (
    "clang",
    "/opt/kunpeng-migration/llvm-19/bin/clang",
)
DEFAULT_OBJDUMP_CANDIDATES = (
    "llvm-objdump",
    "objdump",
    "/opt/kunpeng-migration/llvm-19/bin/llvm-objdump",
)


def _default_primitives_cflag() -> Optional[str]:
    inc = Path(__file__).resolve().parent.parent / "assets" / "plan9-arm64" / "atoms" / "primitives"
    return f"-I{inc}" if inc.is_dir() else None

# Go arm64 保留寄存器：x27=REGTMP（汇编器/linker 展开伪指令时使用），x28=g，x18=平台保留。
FORBIDDEN_ALWAYS_RE = re.compile(r"\b(?:x27|w27|x28|w28|x18|w18)\b", re.I)
LR_REG_RE = re.compile(r"\b(?:x30|w30|lr)\b", re.I)
FP_REG_RE = re.compile(r"\b(?:x29|w29|fp)\b", re.I)
FORBIDDEN_OPS = frozenset({
    "bl", "blr", "blraa", "blrab", "blraaz", "blrabz", "svc", "hvc", "smc", "brk",
    # PAC/BTI：paciasp/autiasp 会改写 Go 的 LR，braa/brab 是带签名的间接跳转。
    "paciasp", "autiasp", "pacibsp", "autibsp", "braa", "brab", "braaz", "brabz",
})

MAX_STACK_ARG_SLOTS = 7  # R9..R15 scratch staging registers before SUB RSP
GO_CALL_FRAME_OVERHEAD = 16  # Go cmd/asm reserves 16B LR/FP frame on functions containing CALL
GO_LEAF_LR_FRAME_OVERHEAD = 32  # Go cmd/asm $8-N leaf frame reserves 32B (LR+FP+local) for safe traceback

# AArch64 ELF64 relocation constants
EM_AARCH64 = 183
ELF_RELOC_RODATA_TYPES = frozenset({
    275,  # R_AARCH64_ADR_PREL_PG_HI21
    277,  # R_AARCH64_ADD_ABS_LO12_NC
    278,  # R_AARCH64_LDST8_ABS_LO12_NC
    284,  # R_AARCH64_LDST16_ABS_LO12_NC
    285,  # R_AARCH64_LDST32_ABS_LO12_NC
    286,  # R_AARCH64_LDST64_ABS_LO12_NC
    299,  # R_AARCH64_LDST128_ABS_LO12_NC
})
ELF_RELOC_CALL_TYPES = frozenset({
    282,  # R_AARCH64_JUMP26
    283,  # R_AARCH64_CALL26
})

_FIXED_X30_CACHE: Dict[Tuple[str, Tuple[str, ...]], bool] = {}
_CFLAG_CACHE: Dict[Tuple[str, Tuple[str, ...], str], bool] = {}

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
            else:
                pending_names.append(tok)

    if pending_names:
        for pn in pending_names:
            out.append((next_unnamed(), pn))
    return out


def resolve_target_args(target: Optional[str] = None) -> List[str]:
    """Return Clang --target flags for cross-compilation on non-aarch64 hosts."""
    if target:
        if target.lower() == "native":
            return []
        return [f"--target={target}"]
    if platform.machine().lower() not in ("aarch64", "arm64"):
        return ["--target=aarch64-linux-gnu"]
    return []


def _clang_supports_cflag(clang_path: str, target_args: Tuple[str, ...], flag: str) -> bool:
    """Probe and cache whether Clang accepts a backend tuning/alignment flag."""
    if subprocess.run is not _ORIG_SUBPROCESS_RUN:
        return False
    key = (clang_path, target_args, flag)
    if key in _CFLAG_CACHE:
        return _CFLAG_CACHE[key]
    try:
        proc = _ORIG_SUBPROCESS_RUN(
            [clang_path, *target_args, flag, "-S", "-x", "c", "-", "-o", os.devnull],
            input="int _c2p9_flag_probe(void) { return 0; }\n",
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=15,
        )
        supported = proc.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        supported = False
    _CFLAG_CACHE[key] = supported
    return supported


def _clang_supports_fixed_x30(clang_path: str, target_args: Tuple[str, ...]) -> bool:
    """Probe and cache whether Clang supports `-ffixed-x30` (LLVM 19 yes, Clang 21+ no)."""
    if subprocess.run is not _ORIG_SUBPROCESS_RUN:
        return True
    key = (clang_path, target_args)
    if key in _FIXED_X30_CACHE:
        return _FIXED_X30_CACHE[key]
    try:
        proc = _ORIG_SUBPROCESS_RUN(
            [clang_path, *target_args, "-ffixed-x30", "-fsyntax-only", "-x", "c", "-"],
            input="int _c2p9_probe(void) { return 0; }\n",
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=15,
        )
        supported = proc.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        supported = False
    _FIXED_X30_CACHE[key] = supported
    return supported


def parse_go_signature(sig: str, slice_mode: str = "ptr-len") -> Dict[str, Any]:
    """Parse Go function signature and compute exact ABI0 FP offsets & register/stack loads."""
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
    reg_prologue: List[str] = []
    stack_slots: List[Tuple[str, int, str, str]] = []  # (fp_load_op, fp_offset, sym_label, desc)
    c_params_desc: List[str] = []

    def alloc_gpr_or_stack(fp_load_op: str, fp_off: int, sym_lbl: str, desc_label: str) -> None:
        nonlocal gpr_idx
        if gpr_idx < 8:
            reg = f"R{gpr_idx}"
            gpr_idx += 1
            reg_prologue.append(f"\t{fp_load_op} {sym_lbl}+{fp_off}(FP), {reg}")
            c_params_desc.append(f"{reg}={desc_label}")
        else:
            if len(stack_slots) >= MAX_STACK_ARG_SLOTS:
                raise TranspileError(
                    f"Go signature {sig!r} exceeds {MAX_STACK_ARG_SLOTS} stack-passed argument slots "
                    "(>15 GPR/stack slots); pack extra arguments into a flat struct pointer"
                )
            slot_idx = len(stack_slots)
            stack_slots.append((fp_load_op, fp_off, sym_lbl, desc_label))
            c_params_desc.append(f"[sp+{slot_idx * 8}]={desc_label}")

    def alloc_fpr_or_stack(fp_load_op: str, stack_load_op: str, fp_off: int, sym_lbl: str, desc_label: str) -> None:
        nonlocal fpr_idx
        if fpr_idx < 8:
            reg = f"F{fpr_idx}"
            fpr_idx += 1
            reg_prologue.append(f"\t{fp_load_op} {sym_lbl}+{fp_off}(FP), {reg}")
            c_params_desc.append(f"{reg}={desc_label}")
        else:
            if len(stack_slots) >= MAX_STACK_ARG_SLOTS:
                raise TranspileError(
                    f"Go signature {sig!r} exceeds {MAX_STACK_ARG_SLOTS} stack-passed argument slots; "
                    "pack extra arguments into a flat struct pointer"
                )
            slot_idx = len(stack_slots)
            stack_slots.append((stack_load_op, fp_off, sym_lbl, desc_label))
            c_params_desc.append(f"[sp+{slot_idx * 8}]={desc_label}")

    for name, typ in params:
        if typ.startswith("[]"):
            offset = align_up(offset, 8)
            alloc_gpr_or_stack("MOVD", offset, f"{name}_base", f"{name}.ptr")
            alloc_gpr_or_stack("MOVD", offset + 8, f"{name}_len", f"{name}.len")
            if slice_mode == "ptr-len-cap":
                alloc_gpr_or_stack("MOVD", offset + 16, f"{name}_cap", f"{name}.cap")
            offset += 24
        elif typ == "string":
            offset = align_up(offset, 8)
            alloc_gpr_or_stack("MOVD", offset, f"{name}_base", f"{name}.ptr")
            alloc_gpr_or_stack("MOVD", offset + 8, f"{name}_len", f"{name}.len")
            offset += 16
        elif typ.startswith("*") or typ == "unsafe.Pointer":
            offset = align_up(offset, 8)
            alloc_gpr_or_stack("MOVD", offset, name, name)
            offset += 8
        elif typ in GO_SCALAR_TYPES:
            size, align, kind, load_op, _ = GO_SCALAR_TYPES[typ]
            offset = align_up(offset, align)
            if kind == "gpr":
                alloc_gpr_or_stack(load_op, offset, name, name)
            else:
                stack_raw_op = "MOVWU" if size == 4 else "MOVD"
                alloc_fpr_or_stack(load_op, stack_raw_op, offset, name, name)
            offset += size
        else:
            raise TranspileError(
                f"Unsupported Go parameter type {typ!r} in {sig!r}; pass pointer (*{typ}) or scalar/slice"
            )

    stack_arg_alloc = align_up(len(stack_slots) * 8, 16) if stack_slots else 0
    prologue: List[str] = []
    if stack_slots:
        # Must read all FP slots into R9..R{8+k} BEFORE subtracting RSP (Go cmd/asm keeps FP anchored to $0 frame).
        for idx, (fp_load_op, fp_off, sym_lbl, _) in enumerate(stack_slots):
            prologue.append(f"\t{fp_load_op} {sym_lbl}+{fp_off}(FP), R{9 + idx}")
        prologue.extend(reg_prologue)
        prologue.append(f"\tSUB ${stack_arg_alloc}, RSP")
        for idx in range(len(stack_slots)):
            prologue.append(f"\tMOVD R{9 + idx}, {idx * 8}(RSP)")
    else:
        prologue.extend(reg_prologue)

    if results:
        offset = align_up(offset, 8)

    epilogue: List[str] = []
    if stack_arg_alloc:
        epilogue.append(f"\tADD ${stack_arg_alloc}, RSP")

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
        "stack_arg_alloc": stack_arg_alloc,
        "go_params": params,
        "go_results": results,
    }


def _strip_c_qualifiers(t: str) -> str:
    s = " ".join(t.strip().split())
    for q in ("const", "volatile", "restrict", "__restrict__", "__restrict", "_Atomic"):
        s = re.sub(rf"\b{q}\b", "", s)
    return " ".join(s.split())


def classify_c_type(canon_type: str, raw_type: str = "") -> Tuple[str, int]:
    """Classify a C parameter or return type into (abi_class, bits)."""
    for candidate in (canon_type, raw_type):
        s = _strip_c_qualifiers(candidate)
        if not s:
            continue
        if "*" in s or re.search(r"\[[^\]]*\]$", s):
            return ("ptr", 64)
        if s == "void":
            return ("void", 0)
        if s in ("_Bool", "bool", "char", "signed char", "unsigned char", "int8_t", "uint8_t"):
            return ("int", 8)
        if s in ("short", "short int", "signed short", "unsigned short", "unsigned short int", "int16_t", "uint16_t"):
            return ("int", 16)
        if s in ("_Float16", "__fp16", "__bf16"):
            return ("fp16", 16)
        if s in ("int", "signed", "signed int", "unsigned", "unsigned int", "int32_t", "uint32_t"):
            return ("int", 32)
        if s in (
            "long", "long int", "signed long", "signed long int",
            "unsigned long", "unsigned long int",
            "long long", "long long int", "signed long long",
            "unsigned long long", "unsigned long long int",
            "int64_t", "uint64_t", "size_t", "ssize_t", "ptrdiff_t", "intptr_t", "uintptr_t",
        ):
            return ("int", 64)
        if s == "float":
            return ("fp", 32)
        if s == "double":
            return ("fp", 64)
        if s.startswith("struct "):
            return ("struct", 0)
    return ("unknown", 0)


def extract_c_prototypes(
    c_path: Path,
    clang_path: str,
    march: str,
    extra_cflags: Optional[List[str]] = None,
    target: Optional[str] = None,
) -> Dict[str, Dict[str, Any]]:
    """Extract defined function prototypes from C source using Clang JSON AST."""
    cmd = [
        clang_path,
        *resolve_target_args(target),
        "-ffreestanding",
        "-fsyntax-only",
        "-Xclang",
        "-ast-dump=json",
        "-march=" + march,
        *(extra_cflags or []),
        str(c_path),
    ]
    proc = _ORIG_SUBPROCESS_RUN(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=600
    )
    if proc.returncode != 0:
        raise TranspileError(f"Clang AST prototype parse failed:\n{proc.stderr or proc.stdout}")
    try:
        ast = json.loads(proc.stdout)
    except ValueError as exc:
        raise TranspileError(f"Failed to parse Clang JSON AST: {exc}") from exc

    target_resolved = c_path.resolve()
    cur_file: Optional[str] = None
    protos: Dict[str, Dict[str, Any]] = {}

    for node in ast.get("inner", []):
        loc = node.get("loc") or {}
        if "file" in loc:
            cur_file = loc["file"]
        elif isinstance(loc.get("expansionLoc"), dict) and "file" in loc["expansionLoc"]:
            cur_file = loc["expansionLoc"]["file"]

        if node.get("kind") != "FunctionDecl":
            continue
        if not any(ch.get("kind") == "CompoundStmt" for ch in node.get("inner", [])):
            continue
        if not cur_file:
            continue
        try:
            if Path(cur_file).resolve() != target_resolved:
                continue
        except OSError:
            continue

        fname = node.get("name")
        if not fname:
            continue
        tinfo = node.get("type") or {}
        fn_qual = tinfo.get("desugaredQualType") or tinfo.get("qualType") or ""
        fn_raw = tinfo.get("qualType") or fn_qual
        ret_canon = fn_qual.split("(", 1)[0].strip() if "(" in fn_qual else fn_qual.strip()
        ret_raw = fn_raw.split("(", 1)[0].strip() if "(" in fn_raw else fn_raw.strip()

        c_params: List[Tuple[str, str, str]] = []
        for ch in node.get("inner", []):
            if ch.get("kind") == "ParmVarDecl":
                pt = ch.get("type") or {}
                p_raw = pt.get("qualType") or ""
                p_canon = pt.get("desugaredQualType") or p_raw
                c_params.append((ch.get("name") or f"arg{len(c_params)}", p_raw, p_canon))

        protos[fname] = {
            "name": fname,
            "is_static": node.get("storageClass") == "static",
            "is_inline": bool(node.get("inline")),
            "return_raw": ret_raw,
            "return_canon": ret_canon,
            "params": c_params,
        }
    return protos


_INT_TYPE_WIDTHS = {
    "_Bool": 8, "bool": 8,
    "char": 8, "signed char": 8, "unsigned char": 8, "int8_t": 8, "uint8_t": 8,
    "short": 16, "unsigned short": 16, "int16_t": 16, "uint16_t": 16,
    "int": 32, "unsigned int": 32, "int32_t": 32, "uint32_t": 32,
    "long": 64, "unsigned long": 64, "long long": 64, "unsigned long long": 64,
    "int64_t": 64, "uint64_t": 64,
}


def _qual_type_width(qual: str) -> Optional[int]:
    """Map a Clang qualType string to its integer bit width; None when not a plain integer."""
    t = qual.strip().split("[")[0].split(":")[0].strip()
    if "*" in t or "&" in t:
        return None
    tokens = [w for w in t.split() if w not in ("const", "volatile", "restrict", "_Nullable")]
    return _INT_TYPE_WIDTHS.get(" ".join(tokens))


def scan_narrow_casts(
    c_path: Path,
    clang_path: str,
    march: str,
    extra_cflags: Optional[List[str]] = None,
    target: Optional[str] = None,
    max_sites: int = 60,
) -> Dict[str, List[Dict[str, Any]]]:
    """Scan C source for narrowing integer casts via Clang JSON AST.

    Translation-fidelity hazard: amd64 generators store positions with MOVL/MOVQ
    (32/64-bit); a C template narrowing the same value to uint16_t/uint8_t breaks
    hash-table or index semantics for large inputs. Returns cast sites grouped by
    enclosing function name ("" for file scope), main file only; casts inside
    #included helper headers are pre-reviewed assets and skipped. Degrades to {}
    when the AST pass is unavailable; never blocks generation.
    """
    if not _is_real_clang_pipeline():
        return {}
    cmd = [
        clang_path,
        *resolve_target_args(target),
        "-ffreestanding",
        "-fsyntax-only",
        "-Xclang",
        "-ast-dump=json",
        "-march=" + march,
        *(extra_cflags or []),
        str(c_path),
    ]
    try:
        proc = _ORIG_SUBPROCESS_RUN(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=180
        )
        if proc.returncode != 0:
            return {}
        ast = json.loads(proc.stdout)
    except (ValueError, OSError, subprocess.TimeoutExpired):
        return {}

    main_file = c_path.resolve()
    src_text = c_path.read_text(encoding="utf-8", errors="ignore")
    results: Dict[str, List[Dict[str, Any]]] = {"": []}
    state = {"count": 0}

    def _node_file(node: Dict[str, Any]) -> Optional[str]:
        loc = node.get("loc") or {}
        f = loc.get("file")
        if not f and isinstance(loc.get("expansionLoc"), dict):
            f = loc["expansionLoc"].get("file")
        return f

    def _is_main_file(node: Dict[str, Any]) -> bool:
        nf = _node_file(node)
        if not nf:
            return True
        try:
            return Path(nf).resolve() == main_file
        except OSError:
            return True

    def _node_line(node: Dict[str, Any]) -> Optional[int]:
        loc = node.get("loc") or {}
        if isinstance(loc.get("line"), int):
            return loc["line"]
        exp = loc.get("expansionLoc") or {}
        if isinstance(exp.get("line"), int):
            return exp["line"]
        rb = (node.get("range") or {}).get("begin") or {}
        if isinstance(rb.get("offset"), int) and not rb.get("file"):
            return src_text.count("\n", 0, rb["offset"]) + 1
        return None

    def _record(func: Optional[str], node: Dict[str, Any], inner: Dict[str, Any]) -> None:
        if func is None:
            return
        src_qual = ((inner or {}).get("type") or {}).get("qualType", "?")
        dst_qual = (node.get("type") or {}).get("qualType", "?")
        results.setdefault(func, []).append({
            "line": _node_line(node),
            "cast": f"{src_qual} -> {dst_qual}",
            "kind": node.get("kind"),
        })
        state["count"] += 1

    def _is_const_expr(node: Dict[str, Any]) -> bool:
        k = node.get("kind")
        if k in ("IntegerLiteral", "CharacterLiteral", "FloatingLiteral", "BoolLiteral", "StringLiteral"):
            return True
        if k in ("UnaryOperator", "ParenExpr") and node.get("inner"):
            return _is_const_expr(node["inner"][0])
        return False

    def _visit(node: Any, func: Optional[str], depth: int) -> None:
        if state["count"] >= max_sites or not isinstance(node, dict):
            return
        kind = node.get("kind")
        if depth == 1 and kind in ("FunctionDecl", "VarDecl"):
            own = _is_main_file(node)
            if kind == "FunctionDecl" and any(
                ch.get("kind") == "CompoundStmt" for ch in node.get("inner", []) or []
            ):
                func = (node.get("name") or "") if own else None
            else:
                func = "" if own else None
        if kind in ("CStyleCastExpr", "FunctionalCastExpr", "ImplicitCastExpr"):
            inner_list = node.get("inner") or []
            dst_w = _qual_type_width((node.get("type") or {}).get("qualType", ""))
            src_w = _qual_type_width(((inner_list[0].get("type") or {}).get("qualType", "")) if inner_list else "")
            if dst_w and src_w and dst_w < src_w:
                if kind != "ImplicitCastExpr":
                    _record(func, node, inner_list[0] if inner_list else {})
                else:
                    # implicit 64->32 is idiomatic; keep only drastic, state-derived drops
                    drastic = dst_w <= 16 and src_w >= 32
                    if drastic and inner_list and not _is_const_expr(inner_list[0]):
                        _record(func, node, inner_list[0])
        for ch in node.get("inner") or []:
            _visit(ch, func, depth + 1)

    _visit(ast, "", 0)
    if not results.get(""):
        results.pop("")
    return results


def narrow_cast_health_warnings(
    scans: Dict[str, List[Dict[str, Any]]], func_name: str
) -> List[Dict[str, Any]]:
    """Build NARROW_CAST health warnings for one unit from file-level scan results."""
    if not scans:
        return []
    sites = (scans.get(func_name) or []) + (scans.get("") or [])
    if not sites:
        return []
    shown = "; ".join(f"line {s.get('line')}: {s.get('cast')}" for s in sites[:4])
    suffix = "; ..." if len(sites) > 4 else ""
    return [{
        "code": "NARROW_CAST",
        "detail": (
            f"{len(sites)} narrowing integer cast(s) in {func_name} ({shown}{suffix}); "
            "verify each against the amd64 source store width (MOVL/MOVQ): a 32-bit "
            "store must keep a 32-bit C type, never uint16_t/uint8_t."
        ),
    }]


def validate_go_c_signature(
    sig_info: Dict[str, Any],
    c_proto: Dict[str, Any],
    slice_mode: str = "ptr-len",
) -> None:
    """Validate that Go ABI0 signature slots match C function prototype arity, classes, and widths."""
    go_slots: List[Tuple[str, int, str]] = []
    for pname, typ in sig_info.get("go_params", []):
        if typ.startswith("[]"):
            go_slots.append(("ptr", 64, f"{pname}.ptr ({typ})"))
            go_slots.append(("int", 64, f"{pname}.len ({typ})"))
            if slice_mode == "ptr-len-cap":
                go_slots.append(("int", 64, f"{pname}.cap ({typ})"))
        elif typ == "string":
            go_slots.append(("ptr", 64, f"{pname}.ptr (string)"))
            go_slots.append(("int", 64, f"{pname}.len (string)"))
        elif typ.startswith("*") or typ == "unsafe.Pointer":
            go_slots.append(("ptr", 64, f"{pname} ({typ})"))
        elif typ in GO_SCALAR_TYPES:
            size, _, kind, _, _ = GO_SCALAR_TYPES[typ]
            go_slots.append(("int" if kind == "gpr" else "fp", size * 8, f"{pname} ({typ})"))

    c_params = c_proto.get("params", [])
    c_name = c_proto.get("name", "<c_func>")
    go_sig = sig_info.get("signature", "<go_sig>")
    if len(go_slots) != len(c_params):
        raise TranspileError(
            f"Go/C signature arity mismatch for {c_name}: `{go_sig}` expands to {len(go_slots)} C slot(s), "
            f"but C prototype takes {len(c_params)} parameter(s)"
        )

    for idx, ((g_cls, g_bits, g_desc), (cp_name, cp_raw, cp_canon)) in enumerate(zip(go_slots, c_params)):
        c_cls, c_bits = classify_c_type(cp_canon, cp_raw)
        if c_cls == "unknown":
            continue
        if (g_cls, g_bits) != (c_cls, c_bits):
            raise TranspileError(
                f"Go/C parameter mismatch at C slot {idx} ({cp_name}: `{cp_raw}`) of `{c_name}`: "
                f"Go `{g_desc}` expects ({g_cls}, {g_bits}-bit), C has ({c_cls}, {c_bits}-bit)"
            )

    go_results = sig_info.get("go_results", [])
    ret_cls, ret_bits = classify_c_type(c_proto.get("return_canon", ""), c_proto.get("return_raw", ""))
    if not go_results:
        if ret_cls not in ("void", "unknown"):
            raise TranspileError(
                f"Go/C return mismatch for `{c_name}`: `{go_sig}` returns void, "
                f"but C returns `{c_proto.get('return_raw')}`"
            )
    elif len(go_results) == 1:
        r_name, r_typ = go_results[0]
        if r_typ.startswith("*") or r_typ == "unsafe.Pointer":
            gr_cls, gr_bits = "ptr", 64
        else:
            sz, _, kind, _, _ = GO_SCALAR_TYPES[r_typ]
            gr_cls, gr_bits = ("int" if kind == "gpr" else "fp"), sz * 8
        if ret_cls != "unknown" and (gr_cls, gr_bits) != (ret_cls, ret_bits):
            raise TranspileError(
                f"Go/C return mismatch for `{c_name}`: Go `{r_name} {r_typ}` expects ({gr_cls}, {gr_bits}-bit), "
                f"but C returns `{c_proto.get('return_raw')}` ({ret_cls}, {ret_bits}-bit)"
            )
    elif len(go_results) == 2:
        if ret_cls not in ("struct", "unknown"):
            raise TranspileError(
                f"Go/C return mismatch for `{c_name}`: `{go_sig}` has 2 return values (expects 2-field C struct), "
                f"but C returns `{c_proto.get('return_raw')}`"
            )


def _c_type_to_go(canon_type: str, raw_type: str) -> str:
    s = _strip_c_qualifiers(canon_type or raw_type)
    if s == "void":
        return ""
    if "*" in s or re.search(r"\[[^\]]*\]$", s):
        base = _strip_c_qualifiers(re.sub(r"(\*|\[[^\]]*\])$", "", s))
        if base == "void":
            return "unsafe.Pointer"
        if base in ("_Float16", "__fp16", "__bf16"):
            return "*uint16"
        if base.startswith("struct "):
            return "unsafe.Pointer"
        elem = _c_type_to_go(base, base)
        return f"*{elem}" if elem else "unsafe.Pointer"
    mapping = {
        "_Bool": "bool", "bool": "bool",
        "signed char": "int8", "int8_t": "int8", "char": "int8",
        "unsigned char": "uint8", "uint8_t": "uint8",
        "short": "int16", "short int": "int16", "signed short": "int16", "int16_t": "int16",
        "unsigned short": "uint16", "unsigned short int": "uint16", "uint16_t": "uint16",
        "int": "int32", "signed": "int32", "signed int": "int32", "int32_t": "int32",
        "unsigned": "uint32", "unsigned int": "uint32", "uint32_t": "uint32",
        "long": "int64", "long int": "int64", "signed long": "int64", "long long": "int64",
        "int64_t": "int64", "ssize_t": "int64", "ptrdiff_t": "int64", "intptr_t": "int64",
        "unsigned long": "uint64", "unsigned long int": "uint64", "unsigned long long": "uint64",
        "uint64_t": "uint64", "size_t": "uint64", "uintptr_t": "uintptr",
        "float": "float32", "double": "float64",
    }
    if s in mapping:
        return mapping[s]
    raise TranspileError(
        f"Cannot auto-derive Go type from C type `{raw_type or canon_type}`; pass explicit --go-sig or use pointer/integer scalar"
    )


def _to_go_ident(c_name: str) -> str:
    parts = [p for p in re.split(r"[^A-Za-z0-9]+", c_name) if p]
    if not parts:
        return "Fn"
    out = "".join(p[0].upper() + p[1:] for p in parts)
    if out[0].isdigit():
        out = "Fn" + out
    return out


def derive_go_signature(c_proto: Dict[str, Any], go_name: Optional[str] = None) -> str:
    """Derive a Go ABI0 declaration signature from a C function prototype."""
    name = go_name or _to_go_ident(c_proto["name"])
    go_params: List[str] = []
    for idx, (pname, p_raw, p_canon) in enumerate(c_proto.get("params", [])):
        clean_p = pname if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", pname) else f"arg{idx}"
        go_t = _c_type_to_go(p_canon, p_raw)
        go_params.append(f"{clean_p} {go_t}")
    go_ret = _c_type_to_go(c_proto.get("return_canon", ""), c_proto.get("return_raw", ""))
    ret_part = f" {go_ret}" if go_ret else ""
    return f"func {name}({', '.join(go_params)}){ret_part}"


def parse_elf64_aarch64(o_bytes: bytes) -> Dict[str, Any]:
    """Parse an AArch64 ELF64 relocatable object file using Python stdlib struct only."""
    if len(o_bytes) < 64 or o_bytes[:4] != b"\x7fELF":
        raise TranspileError("Invalid ELF object file header")
    if o_bytes[4] != 2 or o_bytes[5] != 1:
        raise TranspileError("Expected 64-bit little-endian ELF object")
    (
        _e_ident,
        _e_type,
        e_machine,
        _e_version,
        _e_entry,
        _e_phoff,
        e_shoff,
        _e_flags,
        _e_ehsize,
        _e_phentsize,
        _e_phnum,
        e_shentsize,
        e_shnum,
        e_shstrndx,
    ) = struct.unpack_from("<16sHHIQQQIHHHHHH", o_bytes, 0)
    if e_machine != EM_AARCH64:
        raise TranspileError(f"Expected EM_AARCH64 ({EM_AARCH64}) object, got e_machine={e_machine}")
    if e_shoff == 0 or e_shnum == 0 or e_shentsize < 64:
        raise TranspileError("ELF object missing section headers")

    raw_secs = []
    for idx in range(e_shnum):
        off = e_shoff + idx * e_shentsize
        sh = struct.unpack_from("<IIQQQQIIQQ", o_bytes, off)
        raw_secs.append({
            "idx": idx,
            "sh_name": sh[0],
            "sh_type": sh[1],
            "sh_flags": sh[2],
            "sh_addr": sh[3],
            "sh_offset": sh[4],
            "sh_size": sh[5],
            "sh_link": sh[6],
            "sh_info": sh[7],
            "sh_addralign": sh[8],
            "sh_entsize": sh[9],
        })

    shstr_sec = raw_secs[e_shstrndx]
    shstr_data = o_bytes[shstr_sec["sh_offset"] : shstr_sec["sh_offset"] + shstr_sec["sh_size"]]

    def _read_cstr(blob: bytes, off: int) -> str:
        if off >= len(blob):
            return ""
        end = blob.find(b"\x00", off)
        return blob[off : (end if end != -1 else len(blob))].decode("utf-8", errors="replace")

    sections: List[Dict[str, Any]] = []
    sec_by_name: Dict[str, Dict[str, Any]] = {}
    rodata_sections: Dict[str, Dict[str, Any]] = {}
    text_sections: Dict[str, bytes] = {}
    for s in raw_secs:
        name = _read_cstr(shstr_data, s["sh_name"])
        s["name"] = name
        data = b"" if s["sh_type"] == 8 else o_bytes[s["sh_offset"] : s["sh_offset"] + s["sh_size"]]
        s["data"] = data
        sections.append(s)
        if name:
            sec_by_name[name] = s
        if s["sh_type"] == 1 and (s["sh_flags"] & 0x4):
            text_sections[name] = data
        elif (
            s["sh_type"] == 1
            and (s["sh_flags"] & 0x2)
            and not (s["sh_flags"] & 0x1)
            and not (s["sh_flags"] & 0x4)
            and not name.startswith((".comment", ".note"))
        ):
            rodata_sections[name] = {"bytes": data, "align": s["sh_addralign"], "idx": s["idx"]}

    symbols: List[Dict[str, Any]] = []
    global_funcs: Set[str] = set()
    local_funcs: Set[str] = set()
    rodata_symbols: Dict[str, bytes] = {}

    symtab = next((s for s in sections if s["sh_type"] == 2), None)
    if symtab is not None:
        strtab_sec = sections[symtab["sh_link"]]
        strtab_data = strtab_sec["data"]
        ent_sz = symtab["sh_entsize"] or 24
        count = len(symtab["data"]) // ent_sz
        for i in range(count):
            st_name, st_info, _, st_shndx, st_value, st_size = struct.unpack_from(
                "<IBBHQQ", symtab["data"], i * ent_sz
            )
            bind = st_info >> 4
            stype = st_info & 0xF
            sec_name = sections[st_shndx]["name"] if st_shndx < len(sections) else ""
            if st_name == 0 and stype == 3 and sec_name:
                sname = sec_name
            else:
                sname = _read_cstr(strtab_data, st_name)
            sym_rec = {
                "idx": i,
                "name": sname,
                "bind": bind,
                "type": stype,
                "shndx": st_shndx,
                "sec_name": sec_name,
                "value": st_value,
                "size": st_size,
            }
            symbols.append(sym_rec)
            if st_shndx != 0 and stype == 2 and sname:
                if bind == 0:
                    local_funcs.add(sname)
                else:
                    global_funcs.add(sname)
            if st_shndx != 0 and sec_name in rodata_sections and st_size > 0 and sname and stype != 3:
                sec_bytes = rodata_sections[sec_name]["bytes"]
                if st_value + st_size <= len(sec_bytes):
                    rodata_symbols[sname] = sec_bytes[st_value : st_value + st_size]

    relocations: List[Dict[str, Any]] = []
    for s in sections:
        if s["sh_type"] != 4:  # SHT_RELA
            continue
        target_sec = sections[s["sh_info"]]["name"] if s["sh_info"] < len(sections) else ""
        if not target_sec.startswith(".text"):
            continue
        ent_sz = s["sh_entsize"] or 24
        count = len(s["data"]) // ent_sz
        for i in range(count):
            r_offset, r_info, r_addend = struct.unpack_from("<QQq", s["data"], i * ent_sz)
            sym_idx = r_info >> 32
            r_type = r_info & 0xFFFFFFFF
            sym = symbols[sym_idx] if sym_idx < len(symbols) else {}
            relocations.append({
                "section": target_sec,
                "offset": r_offset,
                "type": r_type,
                "sym_name": sym.get("name", ""),
                "sym_sec": sym.get("sec_name", ""),
                "sym_shndx": sym.get("shndx", 0),
                "sym_type": sym.get("type", 0),
                "addend": r_addend,
            })

    return {
        "text_bytes": text_sections.get(".text", b""),
        "text_sections": text_sections,
        "rodata_sections": rodata_sections,
        "rodata_symbols": rodata_symbols,
        "global_funcs": global_funcs,
        "local_funcs": local_funcs,
        "relocations": relocations,
    }


def validate_elf_relocations(
    elf_info: Dict[str, Any],
    allow_local_calls: bool,
    allowed_local_funcs: Optional[Set[str]] = None,
) -> None:
    """Enforce relocation whitelist on compiled ELF64 object (reject external/GOT/TLS/writable)."""
    rodata_secs = set(elf_info.get("rodata_sections", {}).keys())
    in_obj_funcs = set(elf_info.get("local_funcs", set())) | set(elf_info.get("global_funcs", set()))
    allowed_callees = set(allowed_local_funcs) if allowed_local_funcs is not None else in_obj_funcs

    for rel in elf_info.get("relocations", []):
        r_type = rel["type"]
        sym = rel["sym_name"]
        sym_sec = rel["sym_sec"]
        shndx = rel["sym_shndx"]
        if shndx == 0 or shndx >= 0xFF00:
            raise TranspileError(
                f"External or undefined ELF symbol relocation forbidden: {sym!r} (type={r_type})"
            )
        if r_type in ELF_RELOC_RODATA_TYPES:
            if sym_sec not in rodata_secs:
                raise TranspileError(
                    f"Relocation to non-rodata section {sym_sec!r} ({sym!r}, type={r_type}) forbidden"
                )
        elif r_type in ELF_RELOC_CALL_TYPES:
            if not allow_local_calls or sym not in allowed_callees or sym not in in_obj_funcs:
                raise TranspileError(
                    f"Call/branch relocation to {sym!r} (type={r_type}) forbidden"
                )
        else:
            raise TranspileError(
                f"Unsupported ELF relocation type {r_type} for {sym!r} in section {sym_sec!r}"
            )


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


def _parse_align_directive(dname: str, dval: str, cur_len: int) -> bytes:
    """Compute padding bytes for .p2align / .balign / .align directives."""
    toks = [t.strip() for t in dval.split(",")]
    raw_n = int(toks[0], 0)
    align = (1 << raw_n) if dname in ("p2align", "align") else raw_n
    if align <= 1:
        return b""
    fill = int(toks[1], 0) & 0xFF if len(toks) >= 2 and toks[1] else 0
    rem = cur_len % align
    pad = (align - rem) % align
    if len(toks) >= 3 and toks[2]:
        max_skip = int(toks[2], 0)
        if pad > max_skip:
            return b""
    return bytes([fill]) * pad


def parse_clang_asm_unit(asm_text: str, target_func: Optional[str]) -> Dict[str, Any]:
    """Parse Clang -S ARM64 assembly into functions, global symbols, .rodata blobs, and .LJTI tables."""
    lines = asm_text.splitlines()
    section = ".text"
    rodata: Dict[str, bytearray] = {}
    jump_tables: Dict[str, Tuple[str, List[str]]] = {}
    cur_ro_label: Optional[str] = None
    cur_jti_base: Optional[str] = None
    cur_jti_targets: List[str] = []

    functions: Dict[str, List[Tuple[str, str]]] = {}
    global_funcs: Set[str] = set()
    cur_func: Optional[str] = None

    def flush_jti() -> None:
        nonlocal cur_jti_base, cur_jti_targets
        if cur_ro_label and cur_ro_label.startswith(".LJTI") and cur_jti_targets and cur_jti_base:
            jump_tables[cur_ro_label] = (cur_jti_base, list(cur_jti_targets))
        cur_jti_base = None
        cur_jti_targets = []

    for raw in lines:
        m_lh = re.search(r"//\s*=>\s*This Inner Loop Header:\s*Depth=(\d+)", raw)
        m_il = re.search(r"//\s*in Loop:.*?\bDepth=(\d+)", raw)
        raw_loop_depth: Optional[int] = (
            int(m_lh.group(1)) if m_lh else (int(m_il.group(1)) if m_il else None)
        )
        raw_is_bb_comment = bool(re.match(r"^\s*//\s*%bb\.\d+:", raw))

        line = re.sub(r"//.*$", "", raw).strip()
        if not line:
            if section.startswith(".text") and cur_func is not None:
                if raw_loop_depth is not None:
                    functions[cur_func].append(("loop_depth", str(raw_loop_depth)))
                elif raw_is_bb_comment:
                    functions[cur_func].append(("loop_depth", "0"))
            continue

        m_sec = re.match(r"^\.section\s+([^,\s]+)", line)
        if m_sec:
            flush_jti()
            section = m_sec.group(1)
            cur_ro_label = None
            if not section.startswith(".text"):
                cur_func = None
            continue
        if line in (".text", ".rodata", ".data", ".bss"):
            flush_jti()
            section = line
            cur_ro_label = None
            if section != ".text":
                cur_func = None
            continue

        if section.startswith(".rodata"):
            m_lbl = re.match(r"^([A-Za-z0-9_.$]+):$", line)
            if m_lbl:
                flush_jti()
                cur_ro_label = m_lbl.group(1)
                if not cur_ro_label.startswith(".LJTI"):
                    rodata.setdefault(cur_ro_label, bytearray())
                continue
            if cur_ro_label is None:
                continue
            if cur_ro_label.startswith(".LJTI"):
                m_jti = re.match(
                    r"^\.(?:byte|hword|short|2byte|word|long|4byte)\s+\(\s*(\.[A-Za-z0-9_.$]+)\s*-\s*(\.[A-Za-z0-9_.$]+)\s*\)\s*>>\s*2$",
                    line,
                )
                if m_jti:
                    t_lbl, b_lbl = m_jti.group(1), m_jti.group(2)
                    if cur_jti_base is None:
                        cur_jti_base = b_lbl
                    cur_jti_targets.append(t_lbl)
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
            elif dname == "float":
                for tok in dval.split(","):
                    buf.extend(struct.pack("<f", float(tok.strip())))
            elif dname == "double":
                for tok in dval.split(","):
                    buf.extend(struct.pack("<d", float(tok.strip())))
            elif dname in ("zero", "space"):
                parts_z = [p.strip() for p in dval.split(",")]
                cnt = int(parts_z[0], 0)
                fill = int(parts_z[1], 0) & 0xFF if len(parts_z) >= 2 and parts_z[1] else 0
                buf.extend(bytes([fill]) * cnt)
            elif dname == "fill":
                parts_f = [p.strip() for p in dval.split(",")]
                rep = int(parts_f[0], 0)
                sz = int(parts_f[1], 0) if len(parts_f) >= 2 and parts_f[1] else 1
                val_f = int(parts_f[2], 0) if len(parts_f) >= 3 and parts_f[2] else 0
                fmt_map = {1: "<B", 2: "<H", 4: "<I", 8: "<Q"}
                if sz in fmt_map and rep > 0:
                    elem = struct.pack(fmt_map[sz], val_f & ((1 << (8 * sz)) - 1))
                    buf.extend(elem * rep)
            elif dname in ("p2align", "balign", "align"):
                buf.extend(_parse_align_directive(dname, dval, len(buf)))
            elif dname in ("ascii", "asciz"):
                s = dval
                if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
                    buf.extend(decode_gas_string(s[1:-1]))
                    if dname == "asciz":
                        buf.append(0)
            continue

        if not section.startswith(".text"):
            continue

        m_globl = re.match(r"^\.(?:globl|global)\s+([A-Za-z_][A-Za-z0-9_.$]*)$", line)
        if m_globl:
            global_funcs.add(m_globl.group(1))
            continue

        if line.startswith("."):
            m_local = re.match(r"^(\.[A-Za-z0-9_.$]+):$", line)
            if m_local and cur_func is not None:
                functions[cur_func].append(("label", m_local.group(1)))
                if raw_loop_depth is not None:
                    functions[cur_func].append(("loop_depth", str(raw_loop_depth)))
                elif raw_is_bb_comment:
                    functions[cur_func].append(("loop_depth", "0"))
            elif cur_func is not None:
                m_align = re.match(r"^\.(p2align|balign|align)\s+(\d+)(?:\s*,.*)?$", line)
                if m_align:
                    dname, raw_n = m_align.group(1), int(m_align.group(2))
                    align_bytes = (1 << raw_n) if dname in ("p2align", "align") else raw_n
                    if align_bytes in (16, 32, 64):
                        functions[cur_func].append(("raw_plan9", f"\tPCALIGN ${align_bytes}"))
                elif line.startswith(".Lfunc_end"):
                    cur_func = None
            continue

        m_flbl = re.match(r"^([A-Za-z_][A-Za-z0-9_.$]*):$", line)
        if m_flbl:
            lbl = m_flbl.group(1)
            if lbl.startswith(".L"):
                if cur_func is not None:
                    functions[cur_func].append(("label", lbl))
                    if raw_loop_depth is not None:
                        functions[cur_func].append(("loop_depth", str(raw_loop_depth)))
            else:
                cur_func = lbl
                functions.setdefault(cur_func, [])
            continue

        if cur_func is not None:
            functions[cur_func].append(("insn", line))

    flush_jti()

    if not functions:
        raise TranspileError("No .text functions found in Clang assembly output")

    if target_func:
        if target_func not in functions:
            raise TranspileError(
                f"Function {target_func!r} not found in Clang output; available: {sorted(functions)}"
            )
        chosen = target_func
    else:
        if len(functions) == 1:
            chosen = next(iter(functions))
        else:
            cand_globals = [f for f in functions if f in global_funcs]
            if len(cand_globals) == 1:
                chosen = cand_globals[0]
            else:
                raise TranspileError(
                    f"Multiple functions found ({sorted(functions)}); specify --c-func explicitly"
                )

    return {
        "chosen": chosen,
        "body_items": functions[chosen],
        "rodata_blobs": {k: bytes(v) for k, v in rodata.items() if v},
        "functions": functions,
        "global_funcs": global_funcs,
        "jump_tables": jump_tables,
    }


def _has_paired_reg_spill_restore(body_items: List[Tuple[str, str]], reg_re: re.Pattern) -> bool:
    saves = 0
    restores = 0
    for kind, val in body_items:
        if kind != "insn":
            continue
        s = val.strip()
        m_st = re.match(r"^(?:str|stp)\s+([^[]+),\s*\[\s*sp\b", s, re.I)
        if m_st and reg_re.search(m_st.group(1)):
            saves += 1
        m_ld = re.match(r"^(?:ldr|ldp)\s+([^[]+),\s*\[\s*sp\b", s, re.I)
        if m_ld and reg_re.search(m_ld.group(1)):
            restores += 1
    return saves >= 1 and restores >= 1


def has_paired_fp_spill_restore(body_items: List[Tuple[str, str]]) -> bool:
    """Return True iff Clang emits both a stack spill and a stack reload for fp/x29."""
    return _has_paired_reg_spill_restore(body_items, FP_REG_RE)


def has_paired_lr_spill_restore(body_items: List[Tuple[str, str]]) -> bool:
    """Return True iff Clang emits both a stack spill and a stack reload for lr/x30."""
    return _has_paired_reg_spill_restore(body_items, LR_REG_RE)


def _gpr_num(reg: str) -> Optional[int]:
    r = reg.lower().strip()
    if r == "fp":
        return 29
    if r == "lr":
        return 30
    m = re.fullmatch(r"[xw](\d+)", r)
    return int(m.group(1)) if m else None


def map_gpr(reg: str) -> str:
    r = reg.lower().strip()
    if r in ("xzr", "wzr"):
        return "ZR"
    if r in ("sp", "wsp"):
        return "RSP"
    if r == "fp":
        return "R29"
    if r == "lr":
        return "R30"
    m = re.fullmatch(r"[xw](\d+)", r)
    if m:
        return f"R{m.group(1)}"
    raise TranspileError(f"Unsupported GPR name in branch/address rewrite: {reg!r}")


def try_translate_branch(insn: str, local_labels: Dict[str, str], epilogue_label: Optional[str]) -> Optional[str]:
    """Translate ARM64 control-flow instructions to native Go Plan 9 mnemonics."""
    s = insn.strip()
    parts = s.split(None, 1)
    op = parts[0].lower()
    args = parts[1].strip() if len(parts) > 1 else ""

    if op == "ret":
        if args:
            raise TranspileError(f"Unsupported ret form: {insn!r}")
        return f"\tB {epilogue_label}" if epilogue_label else "\tRET"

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


def _insn_writes_gpr(insn: str, reg_num: int) -> bool:
    """Return True if an ARM64 instruction writes to GPR `reg_num`."""
    s = insn.strip()
    parts = s.split(None, 1)
    if not parts:
        return False
    op = parts[0].lower()
    args = parts[1] if len(parts) > 1 else ""
    if op in ("cmp", "cmn", "tst", "prfm", "b", "bl", "br", "blr", "ret", "cbz", "cbnz", "tbz", "tbnz") or op.startswith("b."):
        return False
    if op in ("str", "strb", "strh", "stp", "stur", "stlr", "stlrb", "stlrh"):
        # Only pre/post-indexed addressing mutates the base GPR.
        if "]!" in args or re.search(r"\],\s*#", args):
            m_base = re.search(r"\[\s*([xw]\d+|fp)\b", args, re.I)
            if m_base and _gpr_num(m_base.group(1)) == reg_num:
                return True
        return False
    first_op = args.split(",", 1)[0].strip()
    if _gpr_num(first_op) == reg_num:
        return True
    if op in ("ldp", "ldxp", "ldaxp"):
        toks = [t.strip() for t in args.split(",")]
        if len(toks) >= 2 and _gpr_num(toks[1]) == reg_num:
            return True
    if "]!" in args or re.search(r"\],\s*#", args):
        m_base = re.search(r"\[\s*([xw]\d+|fp)\b", args, re.I)
        if m_base and _gpr_num(m_base.group(1)) == reg_num:
            return True
    return False


def rewrite_jump_tables(
    body_items: List[Tuple[str, str]],
    jump_tables: Dict[str, Tuple[str, List[str]]],
    local_labels: Dict[str, str],
    jtbl_prefix: str = "",
) -> List[Tuple[str, str]]:
    """Replace Clang .LJTI jump-table dispatch sequences with offset-invariant 4B branch trampolines."""
    if not any(kind == "insn" and (".LJTI" in val or re.match(r"^\s*br\s+", val, re.I)) for kind, val in body_items):
        return body_items

    # 1. Identify adrp + add :lo12:.LJTI pairs (may be hoisted outside loops).
    pending_adrp: Dict[int, Tuple[int, str]] = {}
    jti_reg_defs: Dict[int, List[Tuple[int, int, str]]] = {}
    for idx, (kind, val) in enumerate(body_items):
        if kind != "insn":
            continue
        s = val.strip()
        m_a = re.match(r"^adrp\s+([xw]\d+|fp),\s*(\.LJTI[A-Za-z0-9_.$]+)$", s, re.I)
        if m_a:
            rn = _gpr_num(m_a.group(1))
            if rn is not None:
                pending_adrp[rn] = (idx, m_a.group(2))
            continue
        m_add_lo = re.match(r"^add\s+([xw]\d+|fp),\s*([xw]\d+|fp),\s*:lo12:(\.LJTI[A-Za-z0-9_.$]+)$", s, re.I)
        if m_add_lo:
            rn_dst = _gpr_num(m_add_lo.group(1))
            rn_src = _gpr_num(m_add_lo.group(2))
            jti_lbl = m_add_lo.group(3)
            if rn_dst is not None and rn_dst == rn_src and rn_src in pending_adrp and pending_adrp[rn_src][1] == jti_lbl:
                adrp_idx, _ = pending_adrp.pop(rn_src)
                jti_reg_defs.setdefault(rn_dst, []).append((adrp_idx, idx, jti_lbl))

    # Map each instruction index to the currently active jti_lbl held in a GPR.
    active_jti_at: List[Dict[int, Tuple[str, int, int]]] = []
    cur_map: Dict[int, Tuple[str, int, int]] = {}
    def_end_lookup: Dict[int, Tuple[int, int, str]] = {}
    for rn, defs in jti_reg_defs.items():
        for a_i, add_i, jlbl in defs:
            def_end_lookup[add_i] = (rn, a_i, jlbl)

    for idx, (kind, val) in enumerate(body_items):
        if kind == "insn":
            if idx in def_end_lookup:
                rn, a_i, jlbl = def_end_lookup[idx]
                cur_map[rn] = (jlbl, a_i, idx)
            else:
                for rn in list(cur_map.keys()):
                    if _insn_writes_gpr(val, rn):
                        cur_map.pop(rn, None)
        active_jti_at.append(dict(cur_map))

    remove_indices: Set[int] = set()
    replacements: Dict[int, List[str]] = {}
    jtbl_counter = 0

    for br_idx, (kind, val) in enumerate(body_items):
        if kind != "insn":
            continue
        m_br = re.match(r"^br\s+([xw]\d+|fp)$", val.strip(), re.I)
        if not m_br:
            continue
        br_reg_n = _gpr_num(m_br.group(1))
        if br_reg_n is None:
            continue

        # Scan backward within current basic block
        block_start = br_idx - 1
        while block_start >= 0:
            pk, pv = body_items[block_start]
            if pk == "label":
                block_start += 1
                break
            pop = pv.strip().split(None, 1)[0].lower()
            if pop in ("b", "br", "ret", "cbz", "cbnz", "tbz", "tbnz") or pop.startswith("b."):
                block_start += 1
                break
            block_start -= 1
        if block_start < 0:
            block_start = 0

        add_idx = None
        base_reg_n = None
        off_reg_n = None
        for k in range(br_idx - 1, block_start - 1, -1):
            if k in remove_indices:
                continue
            pk, pv = body_items[k]
            if pk != "insn":
                continue
            m_add = re.match(
                r"^add\s+([xw]\d+|fp),\s*([xw]\d+|fp),\s*([xw]\d+|fp)\s*,\s*(?:lsl|sxtw|uxtw)\s+#2$",
                pv.strip(), re.I,
            )
            if m_add and _gpr_num(m_add.group(1)) == br_reg_n:
                add_idx = k
                base_reg_n = _gpr_num(m_add.group(2))
                off_reg_n = _gpr_num(m_add.group(3))
                break
        if add_idx is None or base_reg_n is None or off_reg_n is None:
            continue

        ldr_idx = None
        idx_reg_n = None
        jti_lbl = None
        jti_def_pair: Optional[Tuple[int, int]] = None
        adr_idx = None
        base_lbl = None

        for k in range(add_idx - 1, block_start - 1, -1):
            if k in remove_indices:
                continue
            pk, pv = body_items[k]
            if pk != "insn":
                continue
            s = pv.strip()
            if ldr_idx is None:
                m_ldr = re.match(
                    r"^(?:ldrb|ldrh|ldrsw|ldrsh|ldr)\s+([xw]\d+|fp),\s*\[\s*([xw]\d+|fp),\s*([xw]\d+|fp)(?:\s*,\s*(?:uxtw|sxtw|lsl)(?:\s+#\d+)?)?\s*\]$",
                    s, re.I,
                )
                if m_ldr and _gpr_num(m_ldr.group(1)) == off_reg_n:
                    tbl_rn = _gpr_num(m_ldr.group(2))
                    if tbl_rn in active_jti_at[k]:
                        jti_lbl, a_i, add_lo_i = active_jti_at[k][tbl_rn]
                        idx_reg_n = _gpr_num(m_ldr.group(3))
                        ldr_idx = k
                        jti_def_pair = (a_i, add_lo_i)
                        continue
            if adr_idx is None:
                m_adr = re.match(r"^adr\s+([xw]\d+|fp),\s*(\.[A-Za-z0-9_.$]+)$", s, re.I)
                if m_adr and _gpr_num(m_adr.group(1)) == base_reg_n:
                    adr_idx = k
                    base_lbl = m_adr.group(2)
                    continue
            if ldr_idx is not None and adr_idx is not None:
                break

        if ldr_idx is None or adr_idx is None or jti_lbl is None or idx_reg_n is None or jti_lbl not in jump_tables:
            continue
        expected_base, targets = jump_tables[jti_lbl]
        if base_lbl != expected_base or not targets:
            continue
        if any(t not in local_labels for t in targets):
            raise TranspileError(f"Jump table {jti_lbl} contains non-local target(s): {targets}")
        # Verify idx_reg is not clobbered strictly between ldr_idx and br_idx
        if any(
            body_items[k][0] == "insn" and _insn_writes_gpr(body_items[k][1], idx_reg_n)
            for k in range(ldr_idx + 1, br_idx)
        ):
            raise TranspileError(f"Jump table index R{idx_reg_n} modified before branch: {val!r}")

        scratch_n = br_reg_n if br_reg_n != idx_reg_n else (base_reg_n if base_reg_n != idx_reg_n else None)
        if scratch_n is None:
            raise TranspileError(f"Jump table register conflict at {val!r}")

        jtbl_sym = f"_{jtbl_prefix}c2p9_jtbl_{jtbl_counter}"
        jtbl_counter += 1
        trampoline = [
            f"\tADR {jtbl_sym}(PC), R{scratch_n}",
            f"\tADD R{idx_reg_n}.UXTW<<2, R{scratch_n}, R{scratch_n}",
            f"\tJMP (R{scratch_n})",
            f"{jtbl_sym}:",
        ] + [f"\tB {local_labels[t]}" for t in targets]

        remove_indices.update({adr_idx, ldr_idx, add_idx})
        if jti_def_pair:
            remove_indices.update(jti_def_pair)
        replacements[br_idx] = trampoline

    out: List[Tuple[str, str]] = []
    for idx, item in enumerate(body_items):
        if idx in remove_indices:
            continue
        if idx in replacements:
            for raw_line in replacements[idx]:
                out.append(("raw_plan9", raw_line))
        else:
            out.append(item)
    return out


def batch_encode_words(
    insns: List[str],
    clang_path: str,
    objdump_path: str,
    march: str,
    target: Optional[str] = None,
) -> List[Tuple[str, str]]:
    """Batch-assemble non-branch instructions via Clang and extract (hex_word, disasm)."""
    if not insns:
        return []
    with tempfile.TemporaryDirectory(prefix="c2plan9-enc-") as td:
        s_path = Path(td) / "batch.s"
        o_path = Path(td) / "batch.o"
        lines = [".text", ".global _c2p9_batch", "_c2p9_batch:"] + [f"\t{ins}" for ins in insns]
        s_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

        cmd = [clang_path, *resolve_target_args(target), "-march=" + march, "-c", str(s_path), "-o", str(o_path)]
        proc = subprocess.run(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=600
        )
        if proc.returncode != 0:
            raise TranspileError(f"Clang batch encoding failed:\n{proc.stdout}")

        elf_info = parse_elf64_aarch64(o_path.read_bytes())
        if elf_info["relocations"]:
            raise TranspileError(f"Unexpected relocation in encoded instructions: {elf_info['relocations'][:3]}")

        encoded: List[Tuple[str, str]] = []
        dp = subprocess.run(
            [objdump_path, "-d", str(o_path)],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=600,
        )
        if dp.returncode == 0:
            for line in dp.stdout.splitlines():
                m = re.match(r"^\s*[0-9a-f]+:\s+([0-9a-f]{8})\s+(.*)$", line, re.I)
                if m:
                    encoded.append((m.group(1).lower(), " ".join(m.group(2).split())))

        if len(encoded) == len(insns):
            return encoded

        # Fallback for cross-compilation hosts where host GNU objdump is non-AArch64:
        # read exact 32-bit little-endian instruction words directly from ELF64 .text.
        text_bytes = elf_info["text_bytes"]
        if len(text_bytes) != len(insns) * 4:
            raise TranspileError(
                f"Instruction count mismatch during batch encoding: input={len(insns)}, "
                f"text_bytes={len(text_bytes)} (objdump_rc={dp.returncode})"
            )
        encoded = []
        for idx, ins in enumerate(insns):
            word_val = struct.unpack_from("<I", text_bytes, idx * 4)[0]
            encoded.append((f"{word_val:08x}", " ".join(ins.split())))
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
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env, timeout=600,
        )
        inc_dir = Path(rc_goroot.stdout.strip()) / "pkg" / "include"
        vp = subprocess.run(
            [go_bin, "tool", "asm", "-I", str(inc_dir), "-o", str(test_o), str(test_s)],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, env=env, timeout=600,
        )
        if vp.returncode != 0:
            raise TranspileError(f"Go assembler ({go_bin}) rejected generated .s:\n{vp.stdout}")


def _extract_bl_targets(body_items: List[Tuple[str, str]]) -> List[str]:
    targets: List[str] = []
    for kind, val in body_items:
        if kind != "insn":
            continue
        parts = val.strip().split(None, 1)
        if parts and parts[0].lower() == "bl" and len(parts) > 1:
            targets.append(parts[1].strip())
    return targets


def _lower_single_function(
    func_name: str,
    body_items: List[Tuple[str, str]],
    sig_info: Optional[Dict[str, Any]],
    march: str,
    clang_path: str,
    objdump_path: str,
    rodata_syms: Dict[str, Tuple[str, bytes]],
    jump_tables: Dict[str, Tuple[str, List[str]]],
    all_functions: Dict[str, List[Tuple[str, str]]],
    label_prefix: str,
    helper_scope: str,
    allow_local_calls: bool,
    allow_jump_tables: bool,
    target: Optional[str],
    is_local_helper: bool,
) -> Dict[str, Any]:
    local_labels: Dict[str, str] = {}
    for kind, val in body_items:
        if kind == "label":
            local_labels[val] = sanitize_label(val, prefix=label_prefix)

    if allow_jump_tables:
        body_items = rewrite_jump_tables(
            body_items=body_items,
            jump_tables=jump_tables,
            local_labels=local_labels,
            jtbl_prefix=label_prefix,
        )

    epilogue_label = (
        (f"_{label_prefix}c2p9_epilogue" if label_prefix else "_c2p9_epilogue")
        if sig_info is not None
        else None
    )

    fp_paired = has_paired_fp_spill_restore(body_items)
    lr_paired = has_paired_lr_spill_restore(body_items)
    callees = _extract_bl_targets(body_items)
    has_local_call = len(callees) > 0
    stack_arg_alloc = int(sig_info.get("stack_arg_alloc", 0)) if sig_info else 0
    leaf_lr_frame = GO_LEAF_LR_FRAME_OVERHEAD if (not is_local_helper and lr_paired and not has_local_call) else 0

    plan9_ops: List[Tuple[str, Any]] = []
    raw_insns_to_encode: List[str] = []
    used_rodata: Dict[str, Tuple[str, bytes]] = {}
    stack_delta_max = 0
    sp_depth = 0
    sp_allocs = 0
    sp_frees = 0
    spill_ops = 0
    cur_loop_depth = 0
    hot_loop_calls = 0
    hot_loop_spills = 0
    hot_loop_cross_domain = 0
    hot_loop_insns = 0
    hot_loop_vec_mem = 0
    hot_loop_vec_arith = 0
    hot_loop_sve_ops = 0

    vec_mem_re = re.compile(
        r"^(?:ld[1-4]|st[1-4]|svld\w*|svst\w*)\b|^(?:ldr|str|ldp|stp|ldur|stur)\s+q\d+",
        re.I,
    )
    sve_op_re = re.compile(
        r"(?:\bz\d+\.[bhsd]\b|\bp\d+/[mz]\b|^(?:whilel[to]|whileh[is]|whilel[s]|ptest|cnt[bhwdp]|brk[abn]\w*|compact|rdvl|inc[bhwd]|dec[bhwd]|add[vp]l|ld1[bhwd]|st1[bhwd]|sv\w+)\b)",
        re.I,
    )
    neon_vec_re = re.compile(
        r"\bv\d+\.(?:16b|8b|8h|4h|4s|2s|2d|1q|1d|4b)\b|^(?:tbl|tbx|pmull|pmull2|aese|aesd|aesmc|aesimc|sha\w+|eor3|bcax|rax1|xar|sdot|udot)\b",
        re.I,
    )

    i = 0
    n_items = len(body_items)
    while i < n_items:
        kind, val = body_items[i]
        if kind == "loop_depth":
            cur_loop_depth = int(val)
            i += 1
            continue
        if kind == "label":
            plan9_ops.append(("raw", f"{local_labels[val]}:"))
            i += 1
            continue
        if kind == "raw_plan9":
            plan9_ops.append(("raw", val))
            i += 1
            continue

        insn = val.strip()
        op = insn.split(None, 1)[0].lower()

        # Local `bl` handling vs forbidden ops
        if op == "bl":
            callee = insn.split(None, 1)[1].strip() if len(insn.split(None, 1)) > 1 else ""
            if allow_local_calls and callee in all_functions:
                if cur_loop_depth >= 1:
                    hot_loop_calls += 1
                plan9_ops.append(("raw", f"\tCALL __c2p9_{helper_scope}_{callee}<>(SB)"))
                i += 1
                continue
            raise TranspileError(
                f"Forbidden instruction {op!r} in {func_name}: {insn!r} "
                "(external BL/BLR calls not allowed in Go Plan 9 kernels)"
            )

        if op in FORBIDDEN_OPS:
            raise TranspileError(
                f"Forbidden instruction {op!r} in {func_name}: {insn!r} "
                "(no BL/BLR/PAC calls allowed in leaf Go Plan 9 / SVE kernels)"
            )
        if FORBIDDEN_ALWAYS_RE.search(insn):
            raise TranspileError(
                f"Forbidden reserved Go register (x27/REGTMP, x28/g, x18) touched: {insn!r}"
            )
        if LR_REG_RE.search(insn) and not lr_paired:
            raise TranspileError(
                f"Forbidden reserved Go register (x30/lr) touched without paired stack spill/restore in {func_name}: {insn!r}"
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
            if stack_arg_alloc + stack_delta_max > 512:
                raise TranspileError(
                    f"Stack allocation {stack_arg_alloc + stack_delta_max}B exceeds safe NOSPLIT budget (512B)"
                )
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
            if stack_arg_alloc + stack_delta_max > 512:
                raise TranspileError(
                    f"Stack allocation {stack_arg_alloc + stack_delta_max}B exceeds safe NOSPLIT budget (512B)"
                )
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
        m_adrp = re.match(r"^adrp\s+(x\d+|fp),\s*([A-Za-z0-9_.$]+)(?:\s*\+\s*(\d+|0x[0-9a-f]+))?$", insn, re.I)
        if m_adrp:
            ro_lbl = m_adrp.group(2)
            if ro_lbl not in rodata_syms:
                raise TranspileError(f"Unsupported external symbol in adrp: {insn!r}")
            i += 1
            continue

        if ":lo12:" in insn:
            m_add = re.match(
                r"^add\s+(x\d+|fp),\s*(x\d+|fp),\s*:lo12:([A-Za-z0-9_.$]+)(?:\s*\+\s*(\d+|0x[0-9a-f]+))?$",
                insn, re.I,
            )
            m_ldr = re.match(
                r"^(ldr|ldrb|ldrh|ldrsw|ldrsh|ldrsb)\s+([qdsxw]\d+|fp),\s*\[\s*(x\d+|fp),\s*:lo12:([A-Za-z0-9_.$]+)(?:\s*\+\s*(\d+|0x[0-9a-f]+))?\s*\]$",
                insn, re.I,
            )
            if m_add:
                dst_x, _, ro_lbl, off_s = m_add.group(1), m_add.group(2), m_add.group(3), m_add.group(4)
                if ro_lbl not in rodata_syms:
                    raise TranspileError(f"External rodata symbol in :lo12: add: {insn!r}")
                sym_name, blob = rodata_syms[ro_lbl]
                used_rodata[ro_lbl] = (sym_name, blob)
                sym_off = int(off_s, 0) if off_s else 0
                sym_ref = f"{sym_name}<>+{sym_off}(SB)" if sym_off else f"{sym_name}<>(SB)"
                plan9_ops.append(("raw", f"\tMOVD ${sym_ref}, {map_gpr(dst_x)}"))
                i += 1
                continue
            if m_ldr:
                ld_op, dst, base_x, ro_lbl, off_s = (
                    m_ldr.group(1).lower(), m_ldr.group(2).lower(), m_ldr.group(3).lower(), m_ldr.group(4), m_ldr.group(5)
                )
                if ro_lbl not in rodata_syms:
                    raise TranspileError(f"External rodata symbol in :lo12: ldr: {insn!r}")
                sym_name, blob = rodata_syms[ro_lbl]
                used_rodata[ro_lbl] = (sym_name, blob)
                sym_off = int(off_s, 0) if off_s else 0
                sym_ref = f"{sym_name}<>+{sym_off}(SB)" if sym_off else f"{sym_name}<>(SB)"
                dst_reg = "R29" if dst == "fp" else (f"R{dst[1:]}" if dst[0] in ("x", "w") else dst[1:])

                # Direct symbol loads avoid clobbering shared `adrp` page base registers.
                if ld_op == "ldr" and dst.startswith("q"):
                    p9_base = map_gpr(base_x)
                    plan9_ops.append(("raw", f"\tMOVD ${sym_ref}, {p9_base}"))
                    plan9_ops.append(("raw", f"\tVLD1 ({p9_base}), [V{dst[1:]}.B16]"))
                elif ld_op == "ldr" and dst.startswith("d"):
                    plan9_ops.append(("raw", f"\tFMOVD {sym_ref}, F{dst[1:]}"))
                elif ld_op == "ldr" and dst.startswith("s"):
                    plan9_ops.append(("raw", f"\tFMOVS {sym_ref}, F{dst[1:]}"))
                elif ld_op == "ldr" and (dst.startswith("x") or dst == "fp"):
                    plan9_ops.append(("raw", f"\tMOVD {sym_ref}, {dst_reg}"))
                elif ld_op == "ldr" and dst.startswith("w"):
                    plan9_ops.append(("raw", f"\tMOVWU {sym_ref}, {dst_reg}"))
                elif ld_op == "ldrb":
                    plan9_ops.append(("raw", f"\tMOVBU {sym_ref}, {dst_reg}"))
                elif ld_op == "ldrh":
                    plan9_ops.append(("raw", f"\tMOVHU {sym_ref}, {dst_reg}"))
                elif ld_op == "ldrsw":
                    plan9_ops.append(("raw", f"\tMOVW {sym_ref}, {dst_reg}"))
                elif ld_op == "ldrsh":
                    plan9_ops.append(("raw", f"\tMOVH {sym_ref}, {dst_reg}"))
                elif ld_op == "ldrsb":
                    plan9_ops.append(("raw", f"\tMOVB {sym_ref}, {dst_reg}"))
                else:
                    raise TranspileError(f"Unsupported :lo12: load form: {insn!r}")
                i += 1
                continue
            raise TranspileError(f"Unsupported :lo12: relocation expression: {insn!r}")

        if ":got:" in insn or "@PAGE" in insn or ".LJTI" in insn:
            raise TranspileError(f"Unsupported relocation expression: {insn!r}")

        if op == "br":
            raise TranspileError(f"Indirect branch without validated jump table forbidden: {insn!r}")

        br = try_translate_branch(insn, local_labels, epilogue_label)
        if br is not None:
            if sig_info is not None and i == n_items - 1 and br.strip() == f"B {epilogue_label}":
                i += 1
                continue
            if sig_info is None and i == n_items - 1 and br.strip() == "\tRET":
                i += 1
                continue
            plan9_ops.append(("raw", br))
            i += 1
            continue

        # Detect stack-passed arg load inside a non-leaf local helper (Go adds 16B CALL frame).
        if (
            is_local_helper
            and has_local_call
            and sp_depth == 0
            and op in ("ldr", "ldp", "ldrb", "ldrh", "ldrsw", "ldrsh", "ldrsb")
            and re.search(r"\[\s*sp(?:\s*,|\s*\])", insn, re.I)
        ):
            raise TranspileError(
                f"Non-leaf local helper {func_name} reads caller stack args before frame allocation: {insn!r}"
            )

        if op in ("ldr", "ldp", "str", "stp") and re.search(r"\[\s*sp(?:\s*,|\s*\])", insn, re.I):
            spill_ops += 1
            if cur_loop_depth >= 1:
                hot_loop_spills += 1
        elif (
            cur_loop_depth >= 1
            and op in ("ldrb", "strb", "ldrh", "strh", "ldrsw", "ldur", "stur")
            and re.search(r"\[\s*sp(?:\s*,|\s*\])", insn, re.I)
        ):
            hot_loop_spills += 1

        if cur_loop_depth >= 1 and re.match(
            r"^(?:fmov\s+[xw]\d+,\s*[ds]\d+|(?:u?mov|smov)\s+[xw]\d+,\s*v\d+\.)", insn, re.I
        ):
            hot_loop_cross_domain += 1

        if cur_loop_depth >= 1:
            hot_loop_insns += 1
            if vec_mem_re.search(insn):
                hot_loop_vec_mem += 1
            elif sve_op_re.search(insn):
                hot_loop_sve_ops += 1
            elif op != "mov" and neon_vec_re.search(insn):
                hot_loop_vec_arith += 1

        idx = len(raw_insns_to_encode)
        raw_insns_to_encode.append(insn)
        plan9_ops.append(("word", idx))
        i += 1

    if sp_allocs > 0 and sp_frees == 0:
        raise TranspileError(f"Unbalanced stack allocation in {func_name}: SUB SP without matching ADD SP")

    encoded = batch_encode_words(raw_insns_to_encode, clang_path, objdump_path, march, target)

    text_lines: List[str] = []
    if is_local_helper:
        flags = "NOSPLIT" if has_local_call else "NOSPLIT|NOFRAME"
        text_lines.append(f"// local static helper ({func_name}, -march={march})")
        text_lines.append(f"TEXT __c2p9_{helper_scope}_{func_name}<>(SB), {flags}, $0-0")
    else:
        assert sig_info is not None
        frame_bytes = 8 if leaf_lr_frame else 0
        text_lines.append(f"// {sig_info['signature']} (-march={march}, c_func={func_name})")
        text_lines.append(f"TEXT ·{sig_info['go_name']}(SB), NOSPLIT, ${frame_bytes}-{sig_info['argsize']}")
        if sig_info["prologue"]:
            text_lines.append("\t// ABI0 prologue (" + "; ".join(sig_info["c_params_desc"]) + ")")
            text_lines.extend(sig_info["prologue"])
            text_lines.append("")

    has_epilogue_branch = False
    for kind, val in plan9_ops:
        if kind == "raw":
            if epilogue_label and epilogue_label in val:
                has_epilogue_branch = True
            text_lines.append(val)
        else:
            word_hex, disasm = encoded[val]
            text_lines.append(f"\tWORD $0x{word_hex} // {disasm}")

    if sig_info is not None:
        if has_epilogue_branch and epilogue_label:
            text_lines.append(f"{epilogue_label}:")
        if sig_info["epilogue"]:
            text_lines.extend(sig_info["epilogue"])
    text_lines.append("\tRET")
    text_lines.append("")

    return {
        "c_func": func_name,
        "helper_sym": f"__c2p9_{helper_scope}_{func_name}" if is_local_helper else func_name,
        "fn_label_prefix": label_prefix,
        "word_count": len(encoded),
        "stack_delta_max": stack_delta_max,
        "stack_arg_alloc": stack_arg_alloc,
        "leaf_lr_frame": leaf_lr_frame,
        "has_local_call": has_local_call,
        "callees": callees,
        "spill_ops": spill_ops,
        "hot_loop_calls": hot_loop_calls,
        "hot_loop_spills": hot_loop_spills,
        "hot_loop_cross_domain": hot_loop_cross_domain,
        "hot_loop_insns": hot_loop_insns,
        "hot_loop_vec_mem": hot_loop_vec_mem,
        "hot_loop_vec_arith": hot_loop_vec_arith,
        "hot_loop_sve_ops": hot_loop_sve_ops,
        "fp_spilled_paired": fp_paired,
        "lr_spilled_paired": lr_paired,
        "used_rodata": used_rodata,
        "text_lines": text_lines,
    }


def lower_clang_assembly(
    asm_text: str,
    go_sig: str,
    march: str,
    clang_path: str,
    objdump_path: str,
    c_func: Optional[str] = None,
    slice_mode: str = "ptr-len",
    label_prefix: str = "",
    allow_local_calls: bool = True,
    allow_jump_tables: bool = False,
    target: Optional[str] = None,
    elf_info: Optional[Dict[str, Any]] = None,
    helper_scope: Optional[str] = None,
    emitted_helpers: Optional[Set[str]] = None,
    emitted_rodata_syms: Optional[Set[str]] = None,
) -> Dict[str, Any]:
    """Lower Clang -S output into isolated Plan 9 rodata + TEXT blocks (callable in unit tests)."""
    sig_info = parse_go_signature(go_sig, slice_mode=slice_mode)
    parsed = parse_clang_asm_unit(asm_text, c_func)
    func_name = parsed["chosen"]
    rodata_blobs = dict(parsed["rodata_blobs"])
    all_functions = parsed["functions"]
    jump_tables = parsed["jump_tables"]

    if elf_info is not None:
        for rname, rbytes in elf_info.get("rodata_symbols", {}).items():
            if rbytes:
                rodata_blobs[rname] = rbytes

    go_name = sig_info["go_name"]
    scope = helper_scope or (f"{label_prefix}{go_name}" if label_prefix else go_name)
    sym_prefix = f"__c2p9_{helper_scope}_" if helper_scope else f"__c2p9_{go_name}_"
    rodata_syms: Dict[str, Tuple[str, bytes]] = {
        raw_lbl: (f"{sym_prefix}ro{idx}", blob)
        for idx, (raw_lbl, blob) in enumerate(sorted(rodata_blobs.items()))
    }

    # Build reachable local call graph and reject recursion or external/disallowed BL.
    reachable_order: List[str] = [func_name]
    visited: Set[str] = {func_name}
    call_graph: Dict[str, List[str]] = {}
    queue: List[str] = [func_name]
    while queue:
        cur = queue.pop(0)
        callees = _extract_bl_targets(all_functions[cur])
        call_graph[cur] = callees
        for callee in callees:
            if not allow_local_calls:
                raise TranspileError(
                    f"Forbidden instruction 'bl' in {cur}: 'bl {callee}' "
                    "(local calls disabled; remove --forbid-local-calls to allow same-TU helpers)"
                )
            if callee not in all_functions:
                raise TranspileError(
                    f"Forbidden instruction 'bl' in {cur}: 'bl {callee}' "
                    "(no external BL/BLR calls allowed in Go Plan 9 / SVE kernels)"
                )
            if callee not in visited:
                visited.add(callee)
                reachable_order.append(callee)
                queue.append(callee)

    # Cycle detection (no recursion under NOSPLIT).
    color: Dict[str, int] = {}

    def _dfs_cycle(node: str) -> None:
        color[node] = 1
        for nxt in call_graph.get(node, []):
            st = color.get(nxt, 0)
            if st == 1:
                raise TranspileError(f"Recursive local call cycle forbidden in {func_name}: {node} -> {nxt}")
            if st == 0:
                _dfs_cycle(nxt)
        color[node] = 2

    _dfs_cycle(func_name)

    if elf_info is not None:
        validate_elf_relocations(
            elf_info,
            allow_local_calls=allow_local_calls,
            allowed_local_funcs=set(all_functions.keys()),
        )

    lowered_by_fn: Dict[str, Dict[str, Any]] = {}
    combined_used_rodata: Dict[str, Tuple[str, bytes]] = {}
    combined_text: List[str] = []
    helper_blocks: List[Dict[str, Any]] = []
    local_helpers_emitted: List[str] = []

    for fn in reachable_order:
        is_helper = fn != func_name
        if is_helper and emitted_helpers is not None and fn in emitted_helpers:
            continue
        fn_lbl_prefix = f"{scope}_{sanitize_label(fn)}_" if is_helper else label_prefix
        res = _lower_single_function(
            func_name=fn,
            body_items=all_functions[fn],
            sig_info=None if is_helper else sig_info,
            march=march,
            clang_path=clang_path,
            objdump_path=objdump_path,
            rodata_syms=rodata_syms,
            jump_tables=jump_tables,
            all_functions=all_functions,
            label_prefix=fn_lbl_prefix,
            helper_scope=scope,
            allow_local_calls=allow_local_calls,
            allow_jump_tables=allow_jump_tables,
            target=target,
            is_local_helper=is_helper,
        )
        lowered_by_fn[fn] = res
        combined_used_rodata.update(res["used_rodata"])
        combined_text.extend(res["text_lines"])
        if is_helper:
            local_helpers_emitted.append(fn)
            helper_blocks.append({
                "fn": fn,
                "sym": res["helper_sym"],
                "label_prefix": res["fn_label_prefix"],
                "lines": list(res["text_lines"]),
                "word_count": res["word_count"],
                "spill_ops": res["spill_ops"],
            })
            if emitted_helpers is not None:
                emitted_helpers.add(fn)

    # Combined worst-case DAG stack depth across entry + local helpers (when helpers were lowered here).
    stack_memo: Dict[str, int] = {}

    def _dag_stack(fn: str) -> int:
        if fn in stack_memo:
            return stack_memo[fn]
        info = lowered_by_fn.get(fn)
        if info is None:
            return 0
        self_cost = (
            info["stack_arg_alloc"]
            + info.get("leaf_lr_frame", 0)
            + (GO_CALL_FRAME_OVERHEAD if info["has_local_call"] else 0)
            + info["stack_delta_max"]
        )
        child_max = max((_dag_stack(c) for c in call_graph.get(fn, [])), default=0)
        tot = self_cost + child_max
        stack_memo[fn] = tot
        return tot

    entry_res = lowered_by_fn[func_name]
    total_stack_max = _dag_stack(func_name)
    if total_stack_max > 512:
        raise TranspileError(
            f"Combined stack allocation {total_stack_max}B across {func_name} and helpers exceeds safe NOSPLIT budget (512B)"
        )

    rodata_to_emit: Dict[str, Tuple[str, bytes]] = {}
    for raw_lbl, (sym_name, blob) in combined_used_rodata.items():
        if emitted_rodata_syms is not None:
            if sym_name in emitted_rodata_syms:
                continue
            emitted_rodata_syms.add(sym_name)
        rodata_to_emit[raw_lbl] = (sym_name, blob)

    rodata_lines = emit_rodata_plan9(rodata_to_emit) if rodata_to_emit else []

    return {
        "go_name": go_name,
        "c_func": func_name,
        "march": march,
        "signature": sig_info["signature"],
        "argsize": sig_info["argsize"],
        "word_count": sum(r["word_count"] for r in lowered_by_fn.values()),
        "rodata_symbols": len(rodata_to_emit),
        "stack_arg_alloc": entry_res["stack_arg_alloc"],
        "stack_delta_max": entry_res["stack_delta_max"],
        "total_stack_max": total_stack_max,
        "spill_ops": sum(r["spill_ops"] for r in lowered_by_fn.values()),
        "hot_loop_calls": sum(r.get("hot_loop_calls", 0) for r in lowered_by_fn.values()),
        "hot_loop_spills": sum(r.get("hot_loop_spills", 0) for r in lowered_by_fn.values()),
        "hot_loop_cross_domain": sum(r.get("hot_loop_cross_domain", 0) for r in lowered_by_fn.values()),
        "hot_loop_insns": sum(r.get("hot_loop_insns", 0) for r in lowered_by_fn.values()),
        "hot_loop_vec_mem": sum(r.get("hot_loop_vec_mem", 0) for r in lowered_by_fn.values()),
        "hot_loop_vec_arith": sum(r.get("hot_loop_vec_arith", 0) for r in lowered_by_fn.values()),
        "hot_loop_sve_ops": sum(r.get("hot_loop_sve_ops", 0) for r in lowered_by_fn.values()),
        "fp_spilled_paired": entry_res["fp_spilled_paired"],
        "lr_spilled_paired": entry_res["lr_spilled_paired"],
        "local_helpers": local_helpers_emitted,
        "entry_text_lines": list(entry_res["text_lines"]),
        "helper_blocks": helper_blocks,
        "rodata_lines": rodata_lines,
        "text_lines": combined_text,
    }


VALID_OPT_LEVELS = ("O3", "O2", "Os", "auto")

_VEC_REMARK_RE = re.compile(
    r"^(?P<file>[^:\n]+):(?P<line>\d+):(?P<col>\d+):\s*remark:\s*(?P<msg>.+?)\s*"
    r"\[-Rpass(?P<kind>|-missed|-analysis)=loop-vectorize\]\s*$"
)


def _classify_vec_reason(msg: str) -> Tuple[str, str]:
    ml = msg.lower()
    if any(k in ml for k in ("array bounds", "dependent memory", "alias", "overlap", "pointer")):
        return "pointer-alias", "add __restrict__ pointers or hoist bounds checks outside the loop"
    if any(k in ml for k in ("dependent", "reorder", "carried", "reduction", "unsafe")):
        return "loop-carried-dep", "decouple loop-carried dependency or use explicit NEON/SVE intrinsics"
    if any(k in ml for k in ("control flow", "multiple exits", "switch", "not understood")):
        return "control-flow", "split early-exit tail or flatten conditional into branchless compare"
    if any(k in ml for k in ("cost", "beneficial", "width")):
        return "cost-model", "unroll, widen element accumulators, or rewrite with explicit NEON/SVE"
    return "other", "inspect loop structure or apply parameterized SIMD template/building-block"


def _parse_clang_vec_remarks(diag_text: str) -> List[Dict[str, Any]]:
    by_loc: Dict[Tuple[str, int], Dict[str, Any]] = {}
    ordered_keys: List[Tuple[str, int]] = []
    for raw in (diag_text or "").splitlines():
        m = _VEC_REMARK_RE.match(raw.strip())
        if not m:
            continue
        loc = (m.group("file"), int(m.group("line")))
        kind = m.group("kind")
        msg = m.group("msg").strip()
        if loc not in by_loc:
            by_loc[loc] = {
                "file": Path(loc[0]).name,
                "line": loc[1],
                "status": "vectorized" if kind == "" else "missed",
                "message": msg,
                "reason_tag": "ok" if kind == "" else "other",
                "hint": "",
            }
            ordered_keys.append(loc)
        rec = by_loc[loc]
        if kind == "":
            rec["status"] = "vectorized"
            rec["message"] = msg
            rec["reason_tag"] = "ok"
            rec["hint"] = ""
        elif kind == "-missed":
            rec["status"] = "missed"
            if rec["message"] == "loop not vectorized" or not rec.get("analysis"):
                rec["message"] = msg
        elif kind == "-analysis":
            rec["status"] = "missed"
            rec["analysis"] = msg
            rec["message"] = msg
        if rec["status"] == "missed":
            tag, hint = _classify_vec_reason(rec.get("analysis") or rec["message"])
            rec["reason_tag"] = tag
            rec["hint"] = hint
    return [by_loc[k] for k in ordered_keys]


def analyze_unit_health(unit: Dict[str, Any], c_source: str = "") -> Dict[str, Any]:
    """Check generated kernel size, spill, and vectorization metrics cleanly."""
    word_count = int(unit.get("word_count", 0))
    stack_delta_max = int(unit.get("stack_delta_max", 0))
    total_stack_max = int(unit.get("total_stack_max", stack_delta_max))
    effective_stack = max(stack_delta_max, total_stack_max)
    spill_ops = int(unit.get("spill_ops", 0))
    hot_loop_calls = int(unit.get("hot_loop_calls", 0))
    hot_loop_spills = int(unit.get("hot_loop_spills", 0))
    hot_loop_cross_domain = int(unit.get("hot_loop_cross_domain", 0))
    hot_loop_insns = int(unit.get("hot_loop_insns", 0))
    hot_loop_vec_mem = int(unit.get("hot_loop_vec_mem", 0))
    hot_loop_vec_arith = int(unit.get("hot_loop_vec_arith", 0))
    hot_loop_sve_ops = int(unit.get("hot_loop_sve_ops", 0))
    hot_loop_vec_ratio = round((hot_loop_vec_mem + hot_loop_vec_arith + hot_loop_sve_ops) / max(1, hot_loop_insns), 3)
    code_bytes = word_count * 4
    has_always_inline = "always_inline" in (c_source or "")
    march_l = str(unit.get("march", "")).lower()
    no_vec = bool(unit.get("no_vectorize", False))
    vec_remarks = list(unit.get("vectorize_remarks") or [])
    missed_remarks = [r for r in vec_remarks if r.get("status") == "missed"]

    warnings: List[Dict[str, Any]] = []
    if word_count > 1000:
        warnings.append({
            "code": "CODE_BLOAT",
            "detail": f"Symbol emits {word_count} WORDs ({code_bytes}B > 4000B L1 I-cache budget); consider splitting slow copy paths out of loop or trying -O2/-Os.",
        })
    if effective_stack > 128 or spill_ops >= 24:
        warnings.append({
            "code": "REG_SPILL",
            "detail": (
                f"Stack frame {effective_stack}B with {spill_ops} SP load/store op(s) (>128B or >=24 ops); "
                "try --opt-level O2/Os, lifting hot struct fields into locals, or outlining cold/slow paths into "
                "static __attribute__((noinline)) local helpers."
            ),
        })
    if hot_loop_calls > 0:
        warnings.append({
            "code": "HOT_LOOP_CALL",
            "detail": (
                f"{hot_loop_calls} local CALL(s) occur inside inner loop(s) (Depth >= 1), forcing caller-saved "
                "register spills; inline hot literal/copy paths and restrict noinline to cold/rare paths."
            ),
        })
    if hot_loop_spills >= 8:
        warnings.append({
            "code": "HOT_LOOP_SPILL",
            "detail": (
                f"{hot_loop_spills} stack SP load/store op(s) occur inside inner loop(s) (Depth >= 1); "
                "try -O2/-Os, lift hot struct fields to locals, or split cold slow paths out of the loop."
            ),
        })
    if hot_loop_cross_domain > 0:
        warnings.append({
            "code": "HOT_LOOP_CROSS_DOMAIN",
            "detail": (
                f"{hot_loop_cross_domain} FP/NEON-to-GPR cross-domain move(s) (fmov/umov) inside inner loop(s); "
                "check whether an 8B GPR fast path or keeping reductions in GPR/NEON avoids domain crossings."
            ),
        })
    if effective_stack > 384:
        warnings.append({
            "code": "NOSPLIT_PRESSURE",
            "detail": f"Stack frame {effective_stack}B approaches 512B NOSPLIT safety ceiling.",
        })
    if has_always_inline and word_count > 600:
        warnings.append({
            "code": "ALWAYS_INLINE_BLOAT",
            "detail": f"`always_inline` present with {word_count} WORDs; keep variable-length/fallback copy helpers out-of-line inside state-machine loops.",
        })
    if not no_vec and ("+simd" in march_l or "+sve" in march_l or "+dotprod" in march_l) and hot_loop_insns >= 12:
        if "+sve" in march_l and hot_loop_sve_ops == 0:
            warnings.append({
                "code": "FAKE_SIMD_TIER",
                "detail": (
                    f"SVE tier (-march={unit.get('march')}) emitted 0 SVE ops across {hot_loop_insns} hot-loop insns "
                    "(vec_mem=" + str(hot_loop_vec_mem) + f", vec_arith={hot_loop_vec_arith}); "
                    "add explicit arm_sve.h predicates/compact/gather or drop SVE tier."
                ),
            })
        elif (hot_loop_vec_arith + hot_loop_sve_ops) == 0:
            is_bulk_vec_mem = (hot_loop_vec_mem > 0) and ((hot_loop_vec_mem / max(1, hot_loop_insns)) >= 0.25)
            if not is_bulk_vec_mem:
                mode_note = (
                    f"only {hot_loop_vec_mem} sparse vector load/store(s) (<25%) with 0 SIMD compute ops"
                    if hot_loop_vec_mem > 0
                    else "0 NEON/SVE instructions"
                )
                warnings.append({
                    "code": "FAKE_SIMD_TIER",
                    "detail": (
                        f"SIMD tier (-march={unit.get('march')}) emitted {mode_note} across {hot_loop_insns} hot-loop insns; "
                        "use explicit NEON/SVE intrinsics, stage decoupling, or document scalar preference after ABBA."
                    ),
                })
    is_bulk_mem_loop = (hot_loop_vec_mem > 0) and ((hot_loop_vec_mem / max(1, hot_loop_insns)) >= 0.25)
    if not no_vec and missed_remarks and (hot_loop_vec_arith + hot_loop_sve_ops) == 0 and not is_bulk_mem_loop:
        summary = "; ".join(
            f"{r.get('file')}:{r.get('line')} ({r.get('reason_tag')}: {r.get('hint')})"
            for r in missed_remarks[:3]
        )
        warnings.append({
            "code": "VECTORIZATION_MISSED",
            "detail": f"Clang skipped loop vectorization ({len(missed_remarks)} site(s)): {summary}",
        })
    out_h: Dict[str, Any] = {
        "code_bytes": code_bytes,
        "spill_ops": spill_ops,
        "hot_loop_calls": hot_loop_calls,
        "hot_loop_spills": hot_loop_spills,
        "hot_loop_cross_domain": hot_loop_cross_domain,
        "hot_loop_insns": hot_loop_insns,
        "hot_loop_vec_mem": hot_loop_vec_mem,
        "hot_loop_vec_arith": hot_loop_vec_arith,
        "hot_loop_sve_ops": hot_loop_sve_ops,
        "hot_loop_vec_ratio": hot_loop_vec_ratio,
        "stack_delta_max": stack_delta_max,
        "total_stack_max": total_stack_max,
        "health_warnings": warnings,
    }
    if vec_remarks:
        out_h["vectorize_remarks"] = vec_remarks
    return out_h


def _build_clang_base_cmd(
    clang_path: str,
    march: str,
    opt_level: str,
    extra_cflags: Optional[List[str]] = None,
    allow_local_calls: bool = True,
    allow_jump_tables: bool = False,
    target: Optional[str] = None,
    reserve_x30: Optional[bool] = None,
    mtune: str = "auto",
    align_loops: int = 64,
) -> List[str]:
    target_args = resolve_target_args(target)
    cmd = [
        clang_path,
        *target_args,
        f"-{opt_level}",
        "-ffreestanding",
        "-fno-builtin",
        "-fno-stack-protector",
        # Go arm64 保留寄存器：x27=REGTMP（汇编器展开伪指令用）、x28=g、x18=平台保留。
        "-ffixed-x27",
        "-ffixed-x28",
        "-ffixed-x18",
        # PAC/BTI 会产出 paciasp/braa/hint，改写 Go 的 LR 或引入签名间接跳转。
        "-mbranch-protection=none",
    ]
    use_fixed_x30 = (not allow_local_calls) if reserve_x30 is None else bool(reserve_x30)
    if use_fixed_x30 and _clang_supports_fixed_x30(clang_path, tuple(target_args)):
        cmd.append("-ffixed-x30")
    cmd.extend([
        "-mno-outline-atomics",
        "-fno-optimize-sibling-calls",
        "-fno-asynchronous-unwind-tables",
        "-fno-unwind-tables",
        "-fomit-frame-pointer",
    ])
    if not allow_jump_tables:
        cmd.append("-fno-jump-tables")
    cmd.append("-march=" + march)
    if mtune and mtune != "none":
        tune_cpu = "tsv110" if mtune == "auto" else mtune
        mtune_flag = f"-mtune={tune_cpu}"
        if mtune != "auto" or _clang_supports_cflag(clang_path, tuple(target_args), mtune_flag):
            cmd.append(mtune_flag)
    if align_loops and align_loops > 0:
        align_flag = f"-falign-loops={align_loops}"
        if _clang_supports_cflag(clang_path, tuple(target_args), align_flag):
            cmd.append(align_flag)
    cmd.extend(extra_cflags or [])
    return cmd


def compile_c_to_asm(
    c_path: Path,
    march: str,
    clang_path: str,
    extra_cflags: Optional[List[str]] = None,
    opt_level: str = "O3",
    allow_local_calls: bool = True,
    allow_jump_tables: bool = False,
    target: Optional[str] = None,
    reserve_x30: Optional[bool] = None,
    mtune: str = "auto",
    align_loops: int = 64,
    remarks_out: Optional[List[Dict[str, Any]]] = None,
) -> str:
    if opt_level not in VALID_OPT_LEVELS:
        raise TranspileError(f"Unsupported --opt-level {opt_level!r}; expected one of {VALID_OPT_LEVELS}")
    with tempfile.TemporaryDirectory(prefix="c2plan9-") as td:
        s_out = Path(td) / "compiled.s"
        clang_cmd = _build_clang_base_cmd(
            clang_path=clang_path,
            march=march,
            opt_level=opt_level,
            extra_cflags=extra_cflags,
            allow_local_calls=allow_local_calls,
            allow_jump_tables=allow_jump_tables,
            target=target,
            reserve_x30=reserve_x30,
            mtune=mtune,
            align_loops=align_loops,
        )
        want_remarks = (
            remarks_out is not None
            and ("simd" in march.lower() or "sve" in march.lower())
            and "-fno-vectorize" not in (extra_cflags or [])
        )
        if want_remarks:
            clang_cmd.extend([
                "-Rpass=loop-vectorize",
                "-Rpass-missed=loop-vectorize",
                "-Rpass-analysis=loop-vectorize",
            ])
        clang_cmd.extend(["-S", str(c_path), "-o", str(s_out)])
        proc = subprocess.run(
            clang_cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=600
        )
        if proc.returncode != 0:
            raise TranspileError(f"Clang compilation failed:\n{proc.stdout}")
        if want_remarks and remarks_out is not None:
            remarks_out.extend(_parse_clang_vec_remarks(proc.stdout))
        return s_out.read_text(encoding="utf-8")


_ORIG_COMPILE_C_TO_ASM = compile_c_to_asm


def compile_c_to_obj(
    c_path: Path,
    march: str,
    clang_path: str,
    extra_cflags: Optional[List[str]] = None,
    opt_level: str = "O3",
    allow_local_calls: bool = True,
    allow_jump_tables: bool = False,
    target: Optional[str] = None,
    reserve_x30: Optional[bool] = None,
    mtune: str = "auto",
    align_loops: int = 64,
) -> bytes:
    """Compile C source to relocatable ELF64 object for exact .rodata and relocation checks."""
    with tempfile.TemporaryDirectory(prefix="c2plan9-obj-") as td:
        o_out = Path(td) / "compiled.o"
        clang_cmd = _build_clang_base_cmd(
            clang_path=clang_path,
            march=march,
            opt_level=opt_level,
            extra_cflags=extra_cflags,
            allow_local_calls=allow_local_calls,
            allow_jump_tables=allow_jump_tables,
            target=target,
            reserve_x30=reserve_x30,
            mtune=mtune,
            align_loops=align_loops,
        ) + ["-c", str(c_path), "-o", str(o_out)]
        proc = _ORIG_SUBPROCESS_RUN(
            clang_cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=600
        )
        if proc.returncode != 0:
            raise TranspileError(f"Clang object compilation failed:\n{proc.stdout}")
        return o_out.read_bytes()


def _is_real_clang_pipeline() -> bool:
    return compile_c_to_asm is _ORIG_COMPILE_C_TO_ASM and subprocess.run is _ORIG_SUBPROCESS_RUN


def _should_reserve_x30_for_c(
    c_path: Path,
    clang_path: str,
    march: str,
    extra_cflags: Optional[List[str]],
    allow_local_calls: bool,
    target: Optional[str],
    protos: Optional[Dict[str, Dict[str, Any]]] = None,
) -> bool:
    """Return True if `-ffixed-x30` is supported by Clang and the C unit looks like a leaf."""
    if not _is_real_clang_pipeline():
        return False
    target_args = tuple(resolve_target_args(target))
    if not _clang_supports_fixed_x30(clang_path, target_args):
        return False
    if not allow_local_calls:
        return True
    if protos is None:
        protos = extract_c_prototypes(c_path, clang_path, march, extra_cflags=extra_cflags, target=target)
    has_noninline_static = any(p["is_static"] and not p["is_inline"] for p in protos.values())
    return not has_noninline_static


def _resolve_c_proto_and_go_sig(
    c_path: Path,
    go_sig: Optional[str],
    c_func: Optional[str],
    march: str,
    clang_path: str,
    extra_cflags: Optional[List[str]],
    slice_mode: str,
    check_c_proto: bool,
    target: Optional[str],
) -> Tuple[str, Optional[str], Optional[Dict[str, Dict[str, Any]]]]:
    """Extract C prototypes via Clang AST, auto-derive missing go_sig, and validate Go/C consistency."""
    if not _is_real_clang_pipeline():
        if not go_sig:
            raise TranspileError("--go-sig is required when Clang AST inspection is mocked")
        return go_sig, c_func, None

    if not check_c_proto and go_sig:
        return go_sig, c_func, None

    protos = extract_c_prototypes(c_path, clang_path, march, extra_cflags=extra_cflags, target=target)
    if not protos:
        if not go_sig:
            raise TranspileError(f"No function definitions found in {c_path}")
        return go_sig, c_func, protos

    chosen_c = c_func
    if chosen_c is None:
        non_static = [name for name, p in protos.items() if not p["is_static"]]
        if len(non_static) == 1:
            chosen_c = non_static[0]
        elif len(protos) == 1:
            chosen_c = next(iter(protos))
        elif not go_sig:
            raise TranspileError(
                f"Multiple non-static C functions found ({sorted(non_static or protos)}); "
                "specify --c-func or --export-all"
            )

    if chosen_c and chosen_c not in protos:
        raise TranspileError(f"C function {chosen_c!r} not found in {c_path}; available: {sorted(protos)}")

    resolved_sig = go_sig
    if resolved_sig is None:
        assert chosen_c is not None
        resolved_sig = derive_go_signature(protos[chosen_c])

    if check_c_proto and chosen_c and chosen_c in protos:
        sig_info = parse_go_signature(resolved_sig, slice_mode=slice_mode)
        validate_go_c_signature(sig_info, protos[chosen_c], slice_mode=slice_mode)

    return resolved_sig, chosen_c, protos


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
    allow_local_calls: bool = True,
    allow_jump_tables: bool = False,
    target: Optional[str] = None,
    reserve_x30: Optional[bool] = None,
    mtune: str = "auto",
    align_loops: int = 64,
) -> Tuple[str, Dict[str, Any], Dict[str, Any], Optional[Dict[str, Any]]]:
    c_src = c_path.read_text(encoding="utf-8", errors="ignore") if c_path.is_file() else ""
    real_pipeline = _is_real_clang_pipeline()
    accepted_params = set(inspect.signature(compile_c_to_asm).parameters.keys())

    def run_one(lvl: str) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        ckwargs: Dict[str, Any] = {"extra_cflags": extra_cflags}
        if lvl != "O3":
            ckwargs["opt_level"] = lvl
        if not allow_local_calls and "allow_local_calls" in accepted_params:
            ckwargs["allow_local_calls"] = False
        if allow_jump_tables and "allow_jump_tables" in accepted_params:
            ckwargs["allow_jump_tables"] = True
        if target is not None and "target" in accepted_params:
            ckwargs["target"] = target
        if mtune != "auto" and "mtune" in accepted_params:
            ckwargs["mtune"] = mtune
        if align_loops != 64 and "align_loops" in accepted_params:
            ckwargs["align_loops"] = align_loops
        eff_reserve_x30 = reserve_x30
        if eff_reserve_x30 and "reserve_x30" in accepted_params:
            ckwargs["reserve_x30"] = True
        vec_remarks: List[Dict[str, Any]] = []
        if real_pipeline and "remarks_out" in accepted_params:
            ckwargs["remarks_out"] = vec_remarks
        try:
            asm_text = compile_c_to_asm(c_path, march, clang_path, **ckwargs)
        except TranspileError:
            if eff_reserve_x30 and allow_local_calls and "reserve_x30" in accepted_params:
                vec_remarks.clear()
                eff_reserve_x30 = False
                ckwargs["reserve_x30"] = False
                asm_text = compile_c_to_asm(c_path, march, clang_path, **ckwargs)
            else:
                raise
        elf_info = None
        if real_pipeline:
            o_bytes = compile_c_to_obj(
                c_path, march, clang_path,
                extra_cflags=extra_cflags, opt_level=lvl,
                allow_local_calls=allow_local_calls,
                allow_jump_tables=allow_jump_tables,
                target=target,
                reserve_x30=eff_reserve_x30,
                mtune=mtune,
                align_loops=align_loops,
            )
            elf_info = parse_elf64_aarch64(o_bytes)
        u = lower_clang_assembly(
            asm_text=asm_text,
            go_sig=go_sig,
            march=march,
            clang_path=clang_path,
            objdump_path=objdump_path,
            c_func=c_func,
            slice_mode=slice_mode,
            label_prefix=label_prefix,
            allow_local_calls=allow_local_calls,
            allow_jump_tables=allow_jump_tables,
            target=target,
            elf_info=elf_info,
        )
        u["vectorize_remarks"] = vec_remarks
        u["no_vectorize"] = ("-fno-vectorize" in (extra_cflags or []))
        return u, analyze_unit_health(u, c_src)

    if opt_level != "auto":
        unit, health = run_one(opt_level)
        return opt_level, unit, health, None

    def _eff_stack(u: Dict[str, Any]) -> int:
        return max(int(u.get("stack_delta_max", 0)), int(u.get("total_stack_max", u.get("stack_delta_max", 0))))

    o3_unit, o3_health = run_one("O3")
    o3_codes = {w["code"] for w in o3_health["health_warnings"]}
    if not (o3_codes & {"CODE_BLOAT", "REG_SPILL", "HOT_LOOP_SPILL"}):
        return "O3", o3_unit, o3_health, {
            "mode": "auto",
            "selected": "O3",
            "reason": "O3 passed I-cache & stack-spill health gates directly",
            "tried": {
                "O3": {
                    "word_count": o3_unit["word_count"],
                    "stack_delta_max": o3_unit["stack_delta_max"],
                    "effective_stack": _eff_stack(o3_unit),
                    "spill_ops": int(o3_unit.get("spill_ops", 0)),
                    "hot_loop_spills": int(o3_unit.get("hot_loop_spills", 0)),
                }
            },
        }

    candidates: Dict[str, Tuple[Dict[str, Any], Dict[str, Any]]] = {"O3": (o3_unit, o3_health)}
    o2_unit, o2_health = run_one("O2")
    candidates["O2"] = (o2_unit, o2_health)
    if any(w["code"] in ("CODE_BLOAT", "REG_SPILL", "HOT_LOOP_SPILL") for w in o2_health["health_warnings"]):
        os_unit, os_health = run_one("Os")
        candidates["Os"] = (os_unit, os_health)

    best_lvl = "O3"
    qualifying: List[Tuple[str, Dict[str, Any], Dict[str, Any]]] = []
    o3_stack = _eff_stack(o3_unit)
    o3_spill = int(o3_unit.get("spill_ops", 0))
    o3_hot_spills = int(o3_unit.get("hot_loop_spills", 0))
    o3_words = int(o3_unit.get("word_count", 0))
    for lvl in ("O2", "Os"):
        if lvl not in candidates:
            continue
        cu, ch = candidates[lvl]
        cu_stack = _eff_stack(cu)
        cu_spill = int(cu.get("spill_ops", 0))
        cu_hot_spills = int(cu.get("hot_loop_spills", 0))
        cu_words = int(cu.get("word_count", 0))
        stack_drop = (
            (o3_stack - cu_stack) >= max(16, int(0.25 * o3_stack))
            if o3_stack > 0
            else False
        )
        stack_under_budget = (o3_stack > 128 and cu_stack <= 128)
        spill_drop = (
            (cu_stack <= o3_stack and (o3_spill - cu_spill) >= max(6, int(0.25 * o3_spill)))
            if o3_spill > 0
            else False
        )
        hot_spill_drop = (
            (o3_hot_spills >= 8 and cu_stack <= o3_stack and (o3_hot_spills - cu_hot_spills) >= max(4, int(0.25 * o3_hot_spills)))
        )
        word_drop = (
            (o3_words - cu_words) >= max(10, int(0.20 * o3_words))
            if o3_words > 0
            else False
        )
        if stack_drop or stack_under_budget or spill_drop or hot_spill_drop or word_drop:
            qualifying.append((lvl, cu, ch))

    if qualifying:
        qualifying.sort(key=lambda item: (_eff_stack(item[1]), int(item[1].get("spill_ops", 0)), item[1]["word_count"]))
        best_lvl = qualifying[0][0]
    best_unit, best_health = candidates[best_lvl]
    return best_lvl, best_unit, best_health, {
        "mode": "auto",
        "selected": best_lvl,
        "tried": {
            lvl: {
                "word_count": u["word_count"],
                "stack_delta_max": u["stack_delta_max"],
                "effective_stack": _eff_stack(u),
                "spill_ops": int(u.get("spill_ops", 0)),
                "hot_loop_spills": int(u.get("hot_loop_spills", 0)),
            }
            for lvl, (u, _) in candidates.items()
        },
    }


def _format_go_decls_file(
    header_comment: str,
    build_tags: str,
    pkg_name: str,
    go_sigs: List[str],
) -> str:
    legacy = to_legacy_build_tags(build_tags)
    needs_unsafe = any("unsafe.Pointer" in s for s in go_sigs)
    lines = [
        f"// {header_comment}",
        f"//go:build {build_tags}",
        f"// +build {legacy}",
        "",
        f"package {pkg_name}",
        "",
    ]
    if needs_unsafe:
        lines.extend(['import "unsafe"', ""])
    for s in go_sigs:
        lines.append("//go:noescape")
        lines.append(s.strip())
        lines.append("")
    return "\n".join(lines)


def transpile(
    c_path: Path,
    go_sig: Optional[str],
    march: str,
    clang_path: str,
    objdump_path: str,
    c_func: Optional[str] = None,
    slice_mode: str = "ptr-len",
    build_tags: str = "arm64 && !noasmtest",
    extra_cflags: Optional[List[str]] = None,
    go_bin: Optional[str] = None,
    opt_level: str = "auto",
    allow_local_calls: bool = True,
    allow_jump_tables: bool = False,
    check_c_proto: bool = True,
    target: Optional[str] = None,
    mtune: str = "auto",
    align_loops: int = 64,
) -> Dict[str, Any]:
    resolved_sig, resolved_c_func, protos = _resolve_c_proto_and_go_sig(
        c_path=c_path,
        go_sig=go_sig,
        c_func=c_func,
        march=march,
        clang_path=clang_path,
        extra_cflags=extra_cflags,
        slice_mode=slice_mode,
        check_c_proto=check_c_proto,
        target=target,
    )
    reserve_x30 = _should_reserve_x30_for_c(
        c_path=c_path,
        clang_path=clang_path,
        march=march,
        extra_cflags=extra_cflags,
        allow_local_calls=allow_local_calls,
        target=target,
        protos=protos,
    )
    chosen_opt, unit, health, opt_cmp = _compile_and_lower_with_opt(
        c_path=c_path,
        go_sig=resolved_sig,
        march=march,
        clang_path=clang_path,
        objdump_path=objdump_path,
        c_func=resolved_c_func,
        slice_mode=slice_mode,
        extra_cflags=extra_cflags,
        opt_level=opt_level,
        label_prefix="",
        allow_local_calls=allow_local_calls,
        allow_jump_tables=allow_jump_tables,
        target=target,
        reserve_x30=reserve_x30,
        mtune=mtune,
        align_loops=align_loops,
    )
    health["health_warnings"].extend(
        narrow_cast_health_warnings(
            scan_narrow_casts(c_path, clang_path, march, extra_cflags=extra_cflags, target=target),
            unit["c_func"],
        )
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
        "go_sig": unit["signature"],
        "c_func": unit["c_func"],
        "march": march,
        "opt_level": chosen_opt,
        "argsize": unit["argsize"],
        "word_count": unit["word_count"],
        "code_bytes": health["code_bytes"],
        "spill_ops": health["spill_ops"],
        "rodata_symbols": unit["rodata_symbols"],
        "stack_arg_alloc": unit.get("stack_arg_alloc", 0),
        "stack_delta_max": unit["stack_delta_max"],
        "total_stack_max": unit.get("total_stack_max", unit["stack_delta_max"]),
        "local_helpers": unit.get("local_helpers", []),
        "hot_loop_insns": health.get("hot_loop_insns", 0),
        "hot_loop_vec_mem": health.get("hot_loop_vec_mem", 0),
        "hot_loop_vec_arith": health.get("hot_loop_vec_arith", 0),
        "hot_loop_sve_ops": health.get("hot_loop_sve_ops", 0),
        "hot_loop_vec_ratio": health.get("hot_loop_vec_ratio", 0.0),
        "health_warnings": health["health_warnings"],
        "go_asm_verified": go_asm_verified,
        "asm": asm_output,
    }
    if health.get("vectorize_remarks"):
        out["vectorize_remarks"] = health["vectorize_remarks"]
    if opt_cmp is not None:
        out["opt_comparison"] = opt_cmp
    return out


def transpile_export_all(
    c_path: Path,
    march: str,
    clang_path: str,
    objdump_path: str,
    build_tags: str = "arm64 && !noasmtest",
    extra_cflags: Optional[List[str]] = None,
    go_bin: Optional[str] = None,
    opt_level: str = "O3",
    allow_local_calls: bool = True,
    allow_jump_tables: bool = False,
    target: Optional[str] = None,
    mtune: str = "auto",
    align_loops: int = 64,
) -> Dict[str, Any]:
    """Compile a single C file once and export all non-static functions into one Plan 9 .s."""
    chosen_opt = "O3" if opt_level == "auto" else opt_level
    protos = extract_c_prototypes(c_path, clang_path, march, extra_cflags=extra_cflags, target=target)
    exported = [p for p in protos.values() if not p["is_static"]]
    if not exported:
        raise TranspileError(f"No non-static exported functions found in {c_path}")

    reserve_x30 = _should_reserve_x30_for_c(
        c_path=c_path,
        clang_path=clang_path,
        march=march,
        extra_cflags=extra_cflags,
        allow_local_calls=allow_local_calls,
        target=target,
        protos=protos,
    )
    try:
        asm_text = compile_c_to_asm(
            c_path=c_path,
            march=march,
            clang_path=clang_path,
            extra_cflags=extra_cflags,
            opt_level=chosen_opt,
            allow_local_calls=allow_local_calls,
            allow_jump_tables=allow_jump_tables,
            target=target,
            reserve_x30=reserve_x30,
            mtune=mtune,
            align_loops=align_loops,
        )
    except TranspileError:
        if reserve_x30 and allow_local_calls:
            reserve_x30 = False
            asm_text = compile_c_to_asm(
                c_path=c_path,
                march=march,
                clang_path=clang_path,
                extra_cflags=extra_cflags,
                opt_level=chosen_opt,
                allow_local_calls=allow_local_calls,
                allow_jump_tables=allow_jump_tables,
                target=target,
                reserve_x30=False,
                mtune=mtune,
                align_loops=align_loops,
            )
        else:
            raise
    o_bytes = compile_c_to_obj(
        c_path=c_path,
        march=march,
        clang_path=clang_path,
        extra_cflags=extra_cflags,
        opt_level=chosen_opt,
        allow_local_calls=allow_local_calls,
        allow_jump_tables=allow_jump_tables,
        target=target,
        reserve_x30=reserve_x30,
        mtune=mtune,
        align_loops=align_loops,
    )
    elf_info = parse_elf64_aarch64(o_bytes)

    scope = sanitize_label(c_path.stem)
    emitted_helpers: Set[str] = set()
    emitted_rodata_syms: Set[str] = set()
    rodata_all: List[str] = []
    text_all: List[str] = []
    go_sigs: List[str] = []
    summaries: List[Dict[str, Any]] = []
    c_src = c_path.read_text(encoding="utf-8", errors="ignore")
    narrow_scans = scan_narrow_casts(
        c_path, clang_path, march, extra_cflags=extra_cflags, target=target
    )

    for idx, proto in enumerate(exported):
        go_sig = derive_go_signature(proto)
        unit = lower_clang_assembly(
            asm_text=asm_text,
            go_sig=go_sig,
            march=march,
            clang_path=clang_path,
            objdump_path=objdump_path,
            c_func=proto["name"],
            label_prefix=f"exp{idx}_{sanitize_label(proto['name'])}_",
            allow_local_calls=allow_local_calls,
            allow_jump_tables=allow_jump_tables,
            target=target,
            elf_info=elf_info,
            helper_scope=scope,
            emitted_helpers=emitted_helpers,
            emitted_rodata_syms=emitted_rodata_syms,
        )
        health = analyze_unit_health(unit, c_src)
        rodata_all.extend(unit["rodata_lines"])
        text_all.extend(unit["text_lines"])
        go_sigs.append(unit["signature"])
        summaries.append({
            "go_name": unit["go_name"],
            "go_sig": unit["signature"],
            "c_func": unit["c_func"],
            "word_count": unit["word_count"],
            "stack_arg_alloc": unit["stack_arg_alloc"],
            "stack_delta_max": unit["stack_delta_max"],
            "total_stack_max": unit["total_stack_max"],
            "local_helpers": unit["local_helpers"],
            "health_warnings": health["health_warnings"]
            + narrow_cast_health_warnings(narrow_scans, unit["c_func"]),
        })

    legacy_tags = to_legacy_build_tags(build_tags)
    header = [
        f"// Code generated by c2plan9.py (export-all) from {c_path.name}; DO NOT EDIT.",
        f"// Clang: {clang_path} | -march={march} | -{chosen_opt}",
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

    return {
        "mode": "export-all",
        "opt_level": chosen_opt,
        "exported_count": len(summaries),
        "total_words": sum(s["word_count"] for s in summaries),
        "go_asm_verified": go_asm_verified,
        "go_sigs": go_sigs,
        "functions": summaries,
        "asm": asm_output,
    }


def _apply_helper_sym_rewrites(lines: List[str], rewrites: Dict[str, str]) -> List[str]:
    if not rewrites:
        return lines
    out: List[str] = []
    for ln in lines:
        nl = ln
        if "CALL __c2p9_" in nl:
            for old_sym, new_sym in rewrites.items():
                nl = nl.replace(f"CALL {old_sym}<>(SB)", f"CALL {new_sym}<>(SB)")
        out.append(nl)
    return out


def _fingerprint_helper_block(sym: str, label_prefix: str, lines: List[str]) -> Optional[str]:
    if any(re.search(r"__c2p9_\S+_ro\d+<>", ln) for ln in lines):
        return None
    norm: List[str] = []
    for ln in lines:
        s = ln
        if s.startswith("// local static helper"):
            continue
        if f"TEXT {sym}<>" in s:
            s = s.replace(f"TEXT {sym}<>", "TEXT <SELF><>")
        elif label_prefix:
            s = s.replace(label_prefix, "<P>")
        norm.append(s)
    return hashlib.sha256("\n".join(norm).encode("utf-8")).hexdigest()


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
    cli_allow_local_calls: Optional[bool] = None,
    cli_allow_jump_tables: Optional[bool] = None,
    cli_check_c_proto: Optional[bool] = None,
    cli_target: Optional[str] = None,
    cli_mtune: str = "auto",
    cli_align_loops: int = 64,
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
    default_prim = _default_primitives_cflag()
    if default_prim and default_prim not in shared_cflags:
        shared_cflags.append(default_prim)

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

    default_local_calls = manifest.get("allow_local_calls", True) if cli_allow_local_calls is None else cli_allow_local_calls
    default_jump_tables = manifest.get("allow_jump_tables", False) if cli_allow_jump_tables is None else cli_allow_jump_tables
    default_check_proto = manifest.get("check_c_proto", True) if cli_check_c_proto is None else cli_check_c_proto
    default_target = cli_target if cli_target is not None else manifest.get("target")

    seen_fingerprints: Dict[Tuple[Any, ...], str] = {}
    for v in variants:
        c_path = res_path(v["input"])
        go_sig = v.get("go_sig") or ""
        march = v.get("march") or "armv8-a+sve"
        c_func = v.get("c_func")
        slice_mode = v.get("slice_mode") or "ptr-len"
        v_opt = v.get("opt_level") or manifest.get("opt_level") or cli_opt_level or "auto"
        v_local = v.get("allow_local_calls", default_local_calls)
        v_jt = v.get("allow_jump_tables", default_jump_tables)
        vcflags = _variant_cflags(v)
        fp_key = (str(c_path), c_func or "", march, v_opt, tuple(sorted(vcflags)), slice_mode, bool(v_local), bool(v_jt))
        desc_sig = go_sig or (c_func or c_path.name)
        if fp_key in seen_fingerprints and not v.get("allow_duplicate"):
            raise TranspileError(
                f"Duplicate identical variant in batch manifest ({desc_sig} duplicates {seen_fingerprints[fp_key]}); "
                "share a single .s symbol from Go wrappers to avoid I-cache bloat, or set allow_duplicate: true"
            )
        seen_fingerprints.setdefault(fp_key, desc_sig)

    rodata_all: List[str] = []
    text_all: List[str] = []
    go_decls: List[str] = []
    summaries: List[Dict[str, Any]] = []
    narrow_cache: Dict[Path, Dict[str, List[Dict[str, Any]]]] = {}
    emitted_helpers_by_fp: Dict[str, str] = {}
    deduped_helpers = 0
    seen_go_names: Dict[str, int] = {}

    for idx, v in enumerate(variants):
        c_path = res_path(v["input"])
        march = v.get("march") or "armv8-a+sve"
        c_func = v.get("c_func")
        slice_mode = v.get("slice_mode") or "ptr-len"
        v_opt = v.get("opt_level") or manifest.get("opt_level") or cli_opt_level or "auto"
        v_local = bool(v.get("allow_local_calls", default_local_calls))
        v_jt = bool(v.get("allow_jump_tables", default_jump_tables))
        v_check_proto = bool(v.get("check_c_proto", default_check_proto))
        v_target = v.get("target", default_target)
        vcflags = _variant_cflags(v)

        resolved_sig, resolved_c_func, protos = _resolve_c_proto_and_go_sig(
            c_path=c_path,
            go_sig=v.get("go_sig"),
            c_func=c_func,
            march=march,
            clang_path=clang_path,
            extra_cflags=vcflags,
            slice_mode=slice_mode,
            check_c_proto=v_check_proto,
            target=v_target,
        )
        v_reserve_x30 = _should_reserve_x30_for_c(
            c_path=c_path,
            clang_path=clang_path,
            march=march,
            extra_cflags=vcflags,
            allow_local_calls=v_local,
            target=v_target,
            protos=protos,
        )

        lbl_prefix = f"v{idx}_{sanitize_label(resolved_c_func or resolved_sig.split('(')[0].split()[-1])}_"
        chosen_opt, unit, health, opt_cmp = _compile_and_lower_with_opt(
            c_path=c_path,
            go_sig=resolved_sig,
            march=march,
            clang_path=clang_path,
            objdump_path=objdump_path,
            c_func=resolved_c_func,
            slice_mode=slice_mode,
            extra_cflags=vcflags,
            opt_level=v_opt,
            label_prefix=lbl_prefix,
            allow_local_calls=v_local,
            allow_jump_tables=v_jt,
            target=v_target,
            reserve_x30=v_reserve_x30,
            mtune=cli_mtune,
            align_loops=cli_align_loops,
        )
        if c_path not in narrow_cache:
            narrow_cache[c_path] = scan_narrow_casts(
                c_path, clang_path, march, extra_cflags=vcflags, target=v_target
            )
        # 同名 TEXT/GLOBL 只会在用户 `go build` 时才炸（--go 校验是可选的），这里提前硬失败。
        go_name = unit["go_name"]
        if go_name in seen_go_names:
            raise TranspileError(
                f"Batch manifest has duplicate Go symbol {go_name!r} (variants {seen_go_names[go_name]} and {idx}); "
                "give each variant a distinct go_sig so the combined .s does not redeclare TEXT/GLOBL"
            )
        seen_go_names[go_name] = idx
        rodata_all.extend(unit["rodata_lines"])

        hblocks = unit.get("helper_blocks") or []
        if hblocks:
            sym_rewrites: Dict[str, str] = {}
            kept_helper_lines: List[str] = []
            # Process callees (later in reachable BFS order) before callers
            kept_rev: List[List[str]] = []
            for hb in reversed(hblocks):
                hlines = _apply_helper_sym_rewrites(hb["lines"], sym_rewrites)
                fp = _fingerprint_helper_block(hb["sym"], hb["label_prefix"], hlines)
                if fp is not None and fp in emitted_helpers_by_fp:
                    sym_rewrites[hb["sym"]] = emitted_helpers_by_fp[fp]
                    deduped_helpers += 1
                else:
                    if fp is not None:
                        emitted_helpers_by_fp[fp] = hb["sym"]
                    kept_rev.append(hlines)
            for hlines in reversed(kept_rev):
                kept_helper_lines.extend(hlines)
            entry_lines = _apply_helper_sym_rewrites(unit["entry_text_lines"], sym_rewrites)
            text_all.extend(entry_lines)
            text_all.extend(kept_helper_lines)
        else:
            text_all.extend(unit["text_lines"])

        go_decls.append(unit["signature"])
        v_summary: Dict[str, Any] = {
            "go_name": unit["go_name"],
            "c_func": unit["c_func"],
            "march": march,
            "opt_level": chosen_opt,
            "argsize": unit["argsize"],
            "word_count": unit["word_count"],
            "code_bytes": health["code_bytes"],
            "spill_ops": health["spill_ops"],
            "hot_loop_calls": health.get("hot_loop_calls", 0),
            "hot_loop_spills": health.get("hot_loop_spills", 0),
            "hot_loop_cross_domain": health.get("hot_loop_cross_domain", 0),
            "hot_loop_insns": health.get("hot_loop_insns", 0),
            "hot_loop_vec_mem": health.get("hot_loop_vec_mem", 0),
            "hot_loop_vec_arith": health.get("hot_loop_vec_arith", 0),
            "hot_loop_sve_ops": health.get("hot_loop_sve_ops", 0),
            "hot_loop_vec_ratio": health.get("hot_loop_vec_ratio", 0.0),
            "rodata_symbols": unit["rodata_symbols"],
            "stack_arg_alloc": unit.get("stack_arg_alloc", 0),
            "stack_delta_max": unit["stack_delta_max"],
            "total_stack_max": unit.get("total_stack_max", unit["stack_delta_max"]),
            "local_helpers": unit.get("local_helpers", []),
            "health_warnings": health["health_warnings"]
            + narrow_cast_health_warnings(narrow_cache[c_path], unit["c_func"]),
        }
        if health.get("vectorize_remarks"):
            v_summary["vectorize_remarks"] = health["vectorize_remarks"]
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
        go_src = _format_go_decls_file("Code generated by c2plan9.py (batch); DO NOT EDIT.", build_tags, pkg_name, go_decls)
        output_go.parent.mkdir(parents=True, exist_ok=True)
        output_go.write_text(go_src, encoding="utf-8")

    return {
        "mode": "batch",
        "output": str(output_s),
        "output_go": str(output_go) if output_go else None,
        "variant_count": len(variants),
        "deduped_helpers": deduped_helpers,
        "total_words": sum(s["word_count"] for s in summaries),
        "go_asm_verified": go_asm_verified,
        "variants": summaries,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--batch", type=Path, help="Batch manifest JSON to compile & merge multiple variants")
    ap.add_argument("--input", type=Path, help="Input freestanding C file (single-variant / --export-all mode)")
    ap.add_argument("--output", type=Path, help="Output Go Plan 9 *_arm64.s file")
    ap.add_argument("--go-sig", help='Go function signature, e.g. "func SumU64(a []uint64) uint64" (optional when derivable from C)')
    ap.add_argument("--c-func", help="C function name (optional when C file defines one exported function)")
    ap.add_argument("--export-all", action="store_true", help="Export all non-static C functions from --input into one *_arm64.s")
    ap.add_argument("--march", default="armv8-a+sve", help="Clang -march value (default: armv8-a+sve)")
    ap.add_argument("--opt-level", choices=list(VALID_OPT_LEVELS), default="auto", help="Clang optimization level (default: auto; tries O2/Os only on CODE_BLOAT/REG_SPILL)")
    ap.add_argument("--slice-mode", choices=["ptr-len", "ptr-len-cap"], default="ptr-len")
    ap.add_argument("--build-tags", default="arm64 && !noasmtest")
    ap.add_argument("--clang", help="Explicit clang executable path")
    ap.add_argument("--objdump", help="Explicit objdump/llvm-objdump path")
    ap.add_argument("--go", dest="go_bin", help="Verify generated .s with this Go binary's `go tool asm`")
    ap.add_argument("--target", help="Explicit Clang --target triple (auto-cross-compiles on non-aarch64 hosts)")
    ap.add_argument("-I", "--include-dir", action="append", type=Path, help="Header include directory (repeatable)")
    ap.add_argument("--cflag", action="append", help="Extra Clang compiler flag (repeatable; use --cflag=...)")
    ap.add_argument("--no-vectorize", action="store_true", help="Disable Clang auto-vectorization (true scalar tier)")
    ap.add_argument("--no-check-c-proto", action="store_true", help="Skip Clang AST Go/C signature consistency check")
    ap.add_argument("--forbid-local-calls", action="store_true", help="Reject same-TU static helper BL calls")
    ap.add_argument("--allow-jump-tables", action="store_true", help="Allow Clang .LJTI jump tables via 4B branch trampolines")
    ap.add_argument("--mtune", default="auto", help="Clang -mtune target (default: auto -> tsv110 when supported, or pass 'none')")
    ap.add_argument("--align-loops", type=int, default=64, choices=[0, 16, 32, 64], help="Inner-loop alignment bytes (default: 64)")
    ap.add_argument("--emit-go-decl", type=Path, help="Optional: also emit matching *_arm64.go declaration file")
    ap.add_argument("--package", help="Go package name (required with --emit-go-decl)")
    args = ap.parse_args()

    try:
        clang_path = find_executable(args.clang, DEFAULT_CLANG_CANDIDATES, ("clang",))
        objdump_path = find_executable(args.objdump, DEFAULT_OBJDUMP_CANDIDATES, ("objdump",))
        extra_cflags = list(args.cflag or [])
        for inc in args.include_dir or []:
            extra_cflags.append(f"-I{inc}")
        default_prim = _default_primitives_cflag()
        if default_prim and default_prim not in extra_cflags:
            extra_cflags.append(default_prim)
        if args.no_vectorize:
            extra_cflags.extend(["-fno-vectorize", "-fno-slp-vectorize"])

        allow_local_calls = not args.forbid_local_calls
        allow_jump_tables = bool(args.allow_jump_tables)
        check_c_proto = not args.no_check_c_proto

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
                cli_allow_local_calls=(False if args.forbid_local_calls else None),
                cli_allow_jump_tables=(True if args.allow_jump_tables else None),
                cli_check_c_proto=(False if args.no_check_c_proto else None),
                cli_target=args.target,
                cli_mtune=args.mtune,
                cli_align_loops=args.align_loops,
            )
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0

        if args.export_all:
            if not args.input or not args.output:
                raise TranspileError("--export-all requires --input and --output")
            res = transpile_export_all(
                c_path=args.input,
                march=args.march,
                clang_path=clang_path,
                objdump_path=objdump_path,
                build_tags=args.build_tags,
                extra_cflags=extra_cflags,
                go_bin=args.go_bin,
                opt_level=args.opt_level,
                allow_local_calls=allow_local_calls,
                allow_jump_tables=allow_jump_tables,
                target=args.target,
                mtune=args.mtune,
                align_loops=args.align_loops,
            )
            if args.emit_go_decl and not args.package:
                raise TranspileError("--package is required with --emit-go-decl")
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(res["asm"], encoding="utf-8")
            if args.emit_go_decl:
                go_src = _format_go_decls_file(
                    f"Code generated by c2plan9.py (export-all) from {args.input.name}; DO NOT EDIT.",
                    args.build_tags, args.package, res["go_sigs"],
                )
                args.emit_go_decl.parent.mkdir(parents=True, exist_ok=True)
                args.emit_go_decl.write_text(go_src, encoding="utf-8")
            summary = {k: v for k, v in res.items() if k != "asm"}
            summary["output"] = str(args.output)
            print(json.dumps(summary, ensure_ascii=False, indent=2))
            return 0

        if not args.input or not args.output:
            raise TranspileError("Single-variant mode requires --input and --output (or pass --batch / --export-all)")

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
            allow_local_calls=allow_local_calls,
            allow_jump_tables=allow_jump_tables,
            check_c_proto=check_c_proto,
            target=args.target,
            mtune=args.mtune,
            align_loops=args.align_loops,
        )
        if args.emit_go_decl and not args.package:
            raise TranspileError("--package is required with --emit-go-decl")
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(res["asm"], encoding="utf-8")

        if args.emit_go_decl:
            decl = _format_go_decls_file(
                "Code generated by c2plan9.py; DO NOT EDIT.",
                args.build_tags, args.package, [res["go_sig"]],
            )
            args.emit_go_decl.parent.mkdir(parents=True, exist_ok=True)
            args.emit_go_decl.write_text(decl, encoding="utf-8")

        summary = {k: v for k, v in res.items() if k != "asm"}
        summary["output"] = str(args.output)
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0
    except (TranspileError, OSError, ValueError, subprocess.TimeoutExpired) as exc:
        sys.stderr.write(f"c2plan9: ERROR: {exc}\n")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
