#!/usr/bin/env python3
"""把 Clang 编译的独立 ARM64 C 内联函数（NEON/SVE/CRC/Crypto）转成 Go Plan 9 .s 汇编。

用法：
  python3 c2plan9.py --input kernel.c --output kernel_arm64.s --go-sig "func Sum(a []uint64) uint64"
  python3 c2plan9.py --batch manifest.json
  python3 c2plan9.py --input multi.c --output out_arm64.s --export-all --package pkg --emit-go-decl out_arm64.go

设计（仅依赖 Clang，生成物兼容 Go 1.16+）：
  1. 用 Go 运行时安全的参数编译 C 源码：
       -O3 -ffreestanding -fno-builtin -fno-stack-protector
       -ffixed-x28 -ffixed-x18 -ffixed-x30 -mno-outline-atomics
       -fno-asynchronous-unwind-tables -fno-unwind-tables
       -fomit-frame-pointer -fno-jump-tables -march=armv8-a[+ext] -S
  2. 解析 Clang 汇编输出：
       - 硬性拒绝 BL/BLR/SVC/BRK、外部重定位，以及对保留寄存器（x28/g、x18/平台、x30/lr）的任何触碰；
       - x29/fp 仅允许在成对的栈保存/恢复序言/尾声中出现，未成对修改一律拒绝；
       - 把栈调整（sub/add sp、前/后变址 [sp,#-N]! 与 [sp],#N）翻译成原生 Go Plan 9 `SUB/ADD $N, RSP`，
         保持 Go 运行时 `pcsp` 表精确，且不超过 512B NOSPLIT 预算；
       - 把局部 .rodata 常量池导出为 Go Plan 9 DATA/GLOBL RODATA 符号；
       - 保留控制流标签，并把全部 ARM64 分支指令翻译成原生 Go Plan 9 分支
         （B、BEQ、BNE、...、CBZ/CBNZ/CBZW/CBNZW、TBZ/TBNZ）；
       - 把每条内部 `ret` 改写为 `B <尾声>`，安全支持多处返回；
       - 其余数据/NEON/SVE/CRC/Crypto 指令经 `clang -c` 加 `objdump -d` 批量汇编，
         产出经过验证的 `WORD $0x<hex> // <asm>` 行。
  3. 支持单文件模式或 `--batch <manifest.json>` 把多个 C/宏变体合并成一个 `*_arm64.s` 加 `*_arm64.go`
     （兼容 Go 1.16+）；`--export-all` 把一个 C 文件的全部非静态函数导出进单个 .s。
  4. 可选 `--go`：用指定 Go 工具链的 `go tool asm` 汇编校验生成的 .s。

仅用 Python 3.9+ 标准库。
"""

# 注意：这里刻意不使用 `from __future__ import annotations`。自测会通过 importlib 装载本模块
# 而不注册 sys.modules；Python 3.14 的 dataclasses 在处理字符串注解时会查 sys.modules[cls.__module__]
# 并解引用 None。保持真实注解对象可让 @dataclass 在该装载路径下正常工作。

import argparse
import hashlib
import inspect
import json
import os
from pathlib import Path
import platform
import re
import struct
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterator, List, Optional, Set, Tuple

sys.dont_write_bytecode = True

_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

import clang_ast  # noqa: E402
from script_common import (  # noqa: E402
    C_SLICE_MODES, GO_COMPLEX_COMPONENTS, GO_SCALAR_TYPES, align_up, go_abi_slot,
    load_json_dict, parse_clang_vec_remarks, pick_executable, to_legacy_build_tags, word_abi_types,
)
from tool_registry import MANIFEST_DEFAULT  # noqa: E402

_ORIG_SUBPROCESS_RUN = subprocess.run

# 生成记录：传入 --build-record 时收集每次 Clang 调用及其读取的头文件，全部输出成功后才落盘。
_BUILD_TRACE: Optional[List[Dict[str, Any]]] = None

DEFAULT_CLANG_CANDIDATES = (
    "clang",
    "/opt/kunpeng-migration/llvm-19/bin/clang",
)
DEFAULT_OBJDUMP_CANDIDATES = (
    "llvm-objdump",
    "objdump",
    "/opt/kunpeng-migration/llvm-19/bin/llvm-objdump",
)


_ARM_ASSETS = Path(__file__).resolve().parent.parent / "assets" / "plan9-arm64"


def kernel_headers(root, meta, tier):
    """内核档位显式指定依赖时覆盖公共列表，空列表表示没有依赖。"""
    atoms = tier.get("uses_atoms", meta.get("uses_atoms") or [])
    return [Path(root) / item for item in atoms if item.endswith(".h")]


def _kernel_includes(source):
    """仅为随工具分发且已登记的单文件内核补齐依赖。独立重建只读归档。"""
    if not source or os.environ.get("C2PLAN9_NO_DEFAULT_INCLUDES") == "1":
        return []
    source = Path(source).resolve()
    if source.parent.parent != _ARM_ASSETS / "optimizations" / "kernels":
        return []
    meta = load_json_dict(source.parent / "meta.json")
    dirs = []
    for tier in (meta.get("tiers") or {}).values():
        if tier.get("src") == source.name:
            for header in kernel_headers(_ARM_ASSETS, meta, tier):
                if header.parent != source.parent and header.parent not in dirs:
                    dirs.append(header.parent)
    return dirs


def _default_primitives_cflag() -> Optional[str]:
    """若内置 Plan 9 原语头文件目录存在，返回对应的 Clang `-I` 参数。

    归档的隔离重建设置 `C2PLAN9_NO_DEFAULT_INCLUDES=1`：重建只能用归档里的头文件，
    不能悄悄回落到 Skill 自身的资产目录。
    """
    if os.environ.get("C2PLAN9_NO_DEFAULT_INCLUDES") == "1":
        return None
    inc = _ARM_ASSETS / "atoms" / "primitives"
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

MAX_STACK_ARG_SLOTS = 7  # SUB RSP 之前经 R9..R15 暂存寄存器落栈的栈传参槽数上限
GO_CALL_FRAME_OVERHEAD = 16  # 含 CALL 的函数，Go cmd/asm 会额外保留 16B LR/FP 帧
GO_LEAF_LR_FRAME_OVERHEAD = 32  # Go cmd/asm 的 $8-N 叶函数帧预留 32B（LR+FP+局部），保证回溯安全

# AArch64 ELF64 重定位类型常量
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

# ARM64 条件码别名 -> Go Plan 9 B<cc> 助记符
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

class TranspileError(RuntimeError):
    """转译流程中发现非法汇编、ABI 不匹配或工具链失败时抛出的异常。"""


def find_executable(explicit: Optional[str], candidates: Tuple[str, ...], manifest_keys: Tuple[str, ...]) -> str:
    """按显式路径、机器工具登记表与默认候选顺序查找首个可用可执行文件。"""
    if explicit:
        found = pick_executable([explicit])
        if found:
            return found
        raise TranspileError(f"Executable not found: {explicit}")

    manifest = load_json_dict(MANIFEST_DEFAULT)
    manifest_cands = [manifest.get(k) for k in manifest_keys]
    found = pick_executable(manifest_cands) or pick_executable(candidates)
    if found:
        return found
    raise TranspileError(f"Could not locate required tool among {candidates}")


def split_top_level(text: str, sep: str = ",") -> List[str]:
    """忽略圆括号与方括号嵌套，按顶层分隔符切分签名片段。"""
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
    """解析 Go 参数或返回值列表为 `(名称, 类型字符串)` 序列，支持共享类型简写与匿名项。"""
    text = text.strip()
    if not text:
        return []
    raw_items = split_top_level(text)
    # 同一参数列表必须全具名或全匿名。int 等预声明标识符也可作分组中的形参名。
    items = [item.split(None, 1) for item in raw_items]
    if all(len(pair) == 1 for pair in items):
        return [("ret" if prefix == "ret" and not i else f"{prefix}{i}", pair[0])
                for i, pair in enumerate(items)]
    pending, out = [], []
    for pair in items:
        if not pair[0].isidentifier():
            raise TranspileError(f"Invalid Go parameter name in {text!r}")
        pending.append(pair[0])
        if len(pair) == 2:
            out.extend((name, pair[1]) for name in pending)
            pending.clear()
    if pending:
        raise TranspileError(f"Missing type in Go parameter list {text!r}")
    return out


def _target_triple(target: Optional[str]) -> str:
    """编译与生成记录共用目标解析。native 表示使用 Clang 默认目标。"""
    if target:
        return "native" if target.lower() == "native" else target
    return "native" if platform.machine().lower() in ("aarch64", "arm64") else "aarch64-linux-gnu"


def resolve_target_args(target: Optional[str] = None) -> List[str]:
    """返回 Clang 交叉编译参数。"""
    triple = _target_triple(target)
    return [] if triple == "native" else [f"--target={triple}"]


def _clang_supports_cflag(clang_path: str, target_args: Tuple[str, ...], flag: str) -> bool:
    """探测并缓存当前 Clang 是否支持指定后端调优或对齐参数，子进程被 mock 时直接跳过探测。"""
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
    """探测并缓存当前 Clang 是否接受 `-ffixed-x30`（LLVM 19 支持，Clang 21+ 已移除）。"""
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


def _require_slice_mode(slice_mode: str) -> None:
    """拒绝未知切片模式，不得回退默认展开。"""
    if not isinstance(slice_mode, str) or slice_mode not in C_SLICE_MODES:
        raise TranspileError(
            f"Unknown slice_mode {slice_mode!r}; expected one of {sorted(C_SLICE_MODES)}"
        )


def _alloc_go_params(
    params: List[Tuple[str, str]],
    slice_mode: str,
    sig: str,
) -> Tuple[int, List[str], List[Tuple[str, int, str, str]], List[str]]:
    """按 Go ABI0 布局计算各输入参数的 FP 偏移，并分配 AAPCS64 寄存器加载或栈暂存槽。"""
    offset = 0
    gpr_idx = 0
    fpr_idx = 0
    reg_prologue: List[str] = []
    stack_slots: List[Tuple[str, int, str, str]] = []
    c_params_desc: List[str] = []

    def alloc_gpr_or_stack(fp_load_op: str, fp_off: int, sym_lbl: str, desc_label: str) -> None:
        """为整数或指针参数分配 R0..R7，超出后记录为经 R9..R15 中转的栈参数槽。"""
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

    def alloc_fpr_or_stack(
        fp_load_op: str, stack_load_op: str, fp_off: int, sym_lbl: str, desc_label: str
    ) -> None:
        """为浮点参数分配 F0..F7，超出后按原始位宽记入栈参数槽。"""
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

    has_complex = any(typ in GO_COMPLEX_COMPONENTS for _, typ in params)
    if has_complex:
        labels = {name for name, _ in params}
        if len(labels) != len(params):
            raise TranspileError(f"Duplicate Go parameter name in {sig!r}")
        for name, typ in params:
            if typ in GO_COMPLEX_COMPONENTS:
                if {name + "_real", name + "_imag"} & labels:
                    raise TranspileError(f"Complex component name collides with another parameter in {sig!r}")
            elif (typ not in GO_SCALAR_TYPES and
                  not (typ.startswith("[]") and typ[2:] in GO_SCALAR_TYPES.keys() | GO_COMPLEX_COMPONENTS.keys())):
                raise TranspileError(f"Complex parameters require scalar or numeric slice arguments in {sig!r}")
    for name, typ in params:
        slot = go_abi_slot(typ)
        if slot is None:
            raise TranspileError(
                f"Unsupported Go parameter type {typ!r} in {sig!r}; pass pointer (*{typ}) or scalar/slice"
            )
        size, align = slot
        offset = align_up(offset, align)
        if typ in GO_COMPLEX_COMPONENTS:
            width, _, _, load_op, _ = GO_SCALAR_TYPES[GO_COMPLEX_COMPONENTS[typ]]
            if fpr_idx + 2 > 8:
                raise TranspileError("Complex inputs require consecutive FP registers without spill")
            for i, part in enumerate(("real", "imag")):
                alloc_fpr_or_stack(load_op, "", offset + width * i, f"{name}_{part}", f"{name}.{part}")
        elif typ.startswith("[]"):
            for lbl_suffix, desc_suffix, sub_off in C_SLICE_MODES[slice_mode]:
                alloc_gpr_or_stack(
                    "MOVD", offset + sub_off, f"{name}_{lbl_suffix}", f"{name}.{desc_suffix}"
                )
        elif typ == "string":
            alloc_gpr_or_stack("MOVD", offset, f"{name}_base", f"{name}.ptr")
            alloc_gpr_or_stack("MOVD", offset + 8, f"{name}_len", f"{name}.len")
        elif typ.startswith("*") or typ == "unsafe.Pointer":
            alloc_gpr_or_stack("MOVD", offset, name, name)
        else:
            _, _, kind, load_op, _ = GO_SCALAR_TYPES[typ]
            if kind == "gpr":
                alloc_gpr_or_stack(load_op, offset, name, name)
            else:
                if has_complex and fpr_idx == 8:
                    raise TranspileError("Complex signatures cannot spill floating-point inputs")
                stack_raw_op = "MOVWU" if size == 4 else "MOVD"
                alloc_fpr_or_stack(load_op, stack_raw_op, offset, name, name)
        offset += size
    return offset, reg_prologue, stack_slots, c_params_desc


def _go_result_slots(results: List[Tuple[str, str]]) -> list:
    """Go 结果区内的相对偏移和写宽，同时用于检查 C 结构体和生成 ABI0 尾声。"""
    if len(results) > 2:
        raise TranspileError("At most two scalar returns are supported directly; use an output pointer")
    slots = []
    off = 0
    for name, typ in results:
        if typ in GO_COMPLEX_COMPONENTS:
            raise TranspileError(
                f"Complex return value {typ!r} is not supported; return real/imag components "
                "separately or write results through an output pointer"
            )
        if typ.startswith("*") or typ == "unsafe.Pointer":
            size, align, kind, store = 8, 8, "ptr", "MOVD"
        elif typ in GO_SCALAR_TYPES:
            size, align, reg, _, store = GO_SCALAR_TYPES[typ]
            kind = "int" if reg == "gpr" else "fp"
        else:
            raise TranspileError(f"Unsupported Go return type {typ!r}; return scalar/pointer or write via out-pointer")
        off = align_up(off, align)
        slots.append((name, (kind, size * 8), off, store))
        off += size
    return slots


def _build_go_prologue_epilogue(
    reg_prologue: List[str],
    stack_slots: List[Tuple[str, int, str, str]],
    results: List[Tuple[str, str]],
    offset: int,
) -> Tuple[int, int, List[str], List[str]]:
    """根据已分配参数槽与返回值列表生成 ABI0 序言、尾声以及最终 argsize。"""
    stack_arg_alloc = align_up(len(stack_slots) * 8, 16) if stack_slots else 0
    prologue: List[str] = []
    if stack_slots:
        # 必须在 SUB RSP 之前将全部 FP 参数槽读入 R9..R{8+k}，保证 FP 相对偏移仍锚定在 $0 帧上。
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

    end = offset
    for i, (name, (kind, bits), rel, store) in enumerate(_go_result_slots(results)):
        if kind == "fp":
            register = f"F{i}"
        elif i == 1 and rel < 8:
            # 已验证的小端紧凑整数对共用 R0。首项写回后再取高位，包含字段间填充。
            epilogue.append(f"\tLSR ${rel * 8}, R0, R1")
            register = "R1"
        else:
            register = f"R{i}"
        epilogue.append(f"\t{store} {register}, {name}+{offset + rel}(FP)")
        end = offset + rel + bits // 8
    return end, stack_arg_alloc, prologue, epilogue


def _go_fields(sig: str):
    """分离函数名、参数与返回值，保留声明中的槽名。"""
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

    return go_name, params, results


def word_abi_signature(sig, view):
    """仅在 ABI 计算中映射具名整字类型。保留原生 uint 与每个槽名。"""
    if view is None:
        return sig
    name, params, results = _go_fields(sig)
    abi = word_abi_types(view, [t for _, t in params], [t for _, t in results])
    if not abi:
        raise TranspileError(f"incompatible unsigned word layout for {name}")

    def fields(slots, types):
        return ", ".join(f"{arg} {typ}" for (arg, _), typ in zip(slots, types))

    return f"func {name}({fields(params, abi[0])}) ({fields(results, abi[1])})"


def variant_abi_signature(variant):
    origin = (variant.get("direct_entry") or {}).get("origin") or {}
    return word_abi_signature(variant.get("go_sig"), origin.get("word_view"))


def parse_variant_signature(variant):
    origin = (variant.get("direct_entry") or {}).get("origin") or {}
    return parse_go_signature(variant_abi_signature(variant), variant.get("slice_mode", "ptr-len"),
                              slice_result=origin.get("slice_result"))


def parse_go_signature(sig: str, slice_mode: str = "ptr-len", *, slice_result=None) -> Dict[str, Any]:
    """解析 Go 函数签名，计算精确的 ABI0 FP 偏移并生成寄存器/栈加载序言与回写尾声。"""
    _require_slice_mode(slice_mode)
    go_name, params, results = _go_fields(sig)
    if results and any(typ in GO_COMPLEX_COMPONENTS for _, typ in params):
        raise TranspileError("Complex parameters are only supported on void functions")
    offset, reg_prologue, stack_slots, c_params_desc = _alloc_go_params(params, slice_mode, sig)
    # 仅完整整核可声明第一参数的前缀。C 返回有效长度，基址和容量只从原始槽位读取。
    if slice_result is not None:
        if (slice_result != "prefix-of-first" or slice_mode != "ptr-len" or len(results) != 1
                or not params or not results[0][1].startswith("[]")
                or any(typ != results[0][1] for _, typ in params)):
            raise TranspileError("invalid slice prefix result or parameter layout")
        argsize, stack_arg_alloc, prologue, epilogue = _build_go_prologue_epilogue(
            reg_prologue, stack_slots, [], offset)
        # 栈参数已还原。加载须在返回区写入之前完成，不能沿用 C 已破坏的寄存器。
        first, result = params[0][0], results[0][0]
        epilogue.extend([
            f"\tMOVD {first}_base+0(FP), R1",
            f"\tMOVD {first}_cap+16(FP), R2",
            f"\tMOVD R1, {result}_base+{offset}(FP)",
            f"\tMOVD R0, {result}_len+{offset+8}(FP)",
            f"\tMOVD R2, {result}_cap+{offset+16}(FP)",
        ])
        argsize = offset + 24
    else:
        argsize, stack_arg_alloc, prologue, epilogue = _build_go_prologue_epilogue(
            reg_prologue, stack_slots, results, offset)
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
        **({"slice_result": slice_result} if slice_result is not None else {}),
    }


def _strip_c_qualifiers(t: str) -> str:
    """去除 C 类型串中的 const/volatile/restrict/_Atomic 限定符并压平空白。"""
    s = " ".join(t.strip().split())
    for q in ("const", "volatile", "restrict", "__restrict__", "__restrict", "_Atomic"):
        s = re.sub(rf"\b{q}\b", "", s)
    return " ".join(s.split())


def classify_c_type(canon_type: str, raw_type: str = "") -> Tuple[str, int]:
    """把 C 参数或返回类型归类为 (ABI 类别, 位宽)，供 Go/C 签名一致性校验使用。"""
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


def _pair_records(ast: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """按 Clang 的声明 ID 连接结构体与 typedef，区分标签名和普通类型名。"""
    nodes = ast.get("inner", [])
    records = {n["id"]: n for n in nodes if n.get("kind") == "RecordDecl"
               and n.get("tagUsed") == "struct" and n.get("completeDefinition")}
    by_name = {"struct " + n["name"]: n for n in records.values() if n.get("name")}
    for node in nodes:
        if node.get("kind") != "TypedefDecl" or not node.get("name"):
            continue
        # 仅展开直接的类型别名。指针、数组、带属性的类型不能按结构体值处理。
        ref = node
        while ref.get("kind") in ("TypedefDecl", "ElaboratedType", "TypedefType"):
            children = ref.get("inner", [])
            if len(children) != 1:
                break
            ref = children[0]
        if ref.get("kind") == "RecordType":
            record = records.get(ref.get("decl", {}).get("id"))
            if record:
                by_name[node["name"]] = record
    return by_name


def _pair_fields(record: Dict[str, Any]) -> list:
    """字段的种类和顺序由 AST 提供。源码位置不能充当内存偏移。"""
    fields = []
    for node in record.get("inner", []):
        if node.get("kind") != "FieldDecl" or node.get("inner") or node.get("isBitfield"):
            return []
        ty = node.get("type", {})
        cname = ty.get("desugaredQualType") or ty.get("qualType", "")
        if not node.get("name") or "[" in cname or "(" in cname or "_Atomic" in cname:
            return []
        fields.append((node["name"], classify_c_type(cname)))
    return fields


# 主文件函数原型的最小留存：(name, is_static, is_inline, return_raw, return_canon, params)。
_FnSkel = Tuple[str, bool, bool, str, str, List[Tuple[str, str, str]], bool]


def _inspect_c_source(
    c_path: Path, flags: List[str], source: str,
) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, List[Dict[str, Any]]]]:
    """用当前编译选项产生一份 AST，同时提取主文件的原型和窄化转换。

    Clang 输出通过管道按顶层声明消费到 EOF。只在编译器正常退出后使用结果。
    """
    cmd = [*flags, "-fsyntax-only", "-Xclang", "-ast-dump=json", str(c_path)]
    try:
        with clang_ast.captured_ast_dump(cmd, _ORIG_SUBPROCESS_RUN, timeout=600) as stream:
            target_resolved = c_path.resolve()
            cur_file: Optional[str] = None
            small_decls: List[Dict[str, Any]] = []
            fn_skels: List[_FnSkel] = []

            def _fn_skeleton(node: Dict[str, Any]) -> Optional[_FnSkel]:
                if not cur_file:
                    return None
                try:
                    if Path(cur_file).resolve() != target_resolved:
                        return None
                except OSError:
                    return None
                fname = node.get("name")
                if not fname:
                    return None
                tinfo = node.get("type") or {}
                fn_qual = tinfo.get("desugaredQualType") or tinfo.get("qualType") or ""
                c_params: List[Tuple[str, str, str]] = []
                for ch in node.get("inner", []):
                    if ch.get("kind") == "ParmVarDecl":
                        pt = ch.get("type") or {}
                        p_raw = pt.get("qualType") or ""
                        p_canon = pt.get("desugaredQualType") or p_raw
                        c_params.append((ch.get("name") or "", p_raw, p_canon))
                return (fname, node.get("storageClass") == "static", bool(node.get("inline")),
                        tinfo.get("qualType") or fn_qual, fn_qual, c_params, bool(node.get("variadic")))

            def _iter_decls() -> Iterator[Any]:
                """消费逐项声明：留存 RecordDecl/TypedefDecl 与主文件函数的必要信息。"""
                nonlocal cur_file
                for node in stream:
                    loc = node.get("loc") or {}
                    if "file" in loc:
                        cur_file = loc["file"]
                    elif isinstance(loc.get("expansionLoc"), dict) and "file" in loc["expansionLoc"]:
                        cur_file = loc["expansionLoc"]["file"]
                    kind = node.get("kind")
                    if kind in ("RecordDecl", "TypedefDecl"):
                        small_decls.append(node)
                    elif kind == "FunctionDecl" and any(
                        ch.get("kind") == "CompoundStmt" for ch in node.get("inner", [])
                    ):
                        skel = _fn_skeleton(node)
                        if skel is not None:
                            fn_skels.append(skel)
                    yield node

            try:
                scans = _scan_narrow_cast_ast(
                    {"inner": _iter_decls()}, source, target_resolved, max_sites=60
                )
            except (OSError, ValueError) as exc:
                raise TranspileError(f"Failed to parse Clang JSON AST: {exc}") from exc
    except clang_ast.AstCommandError as exc:
        raise TranspileError(f"Clang AST prototype parse failed:\n{exc}") from exc
    except clang_ast.AstCaptureError as exc:
        raise TranspileError(f"Failed to create Clang AST pipe: {exc}") from exc

    records = _pair_records({"inner": small_decls})
    protos: Dict[str, Dict[str, Any]] = {}
    for fname, is_static, is_inline, fn_raw, fn_qual, c_params, variadic in fn_skels:
        ret_raw = fn_raw.split("(", 1)[0].strip() if "(" in fn_raw else fn_raw.strip()
        ret_canon = fn_qual.split("(", 1)[0].strip() if "(" in fn_qual else fn_qual.strip()
        protos[fname] = {
            "name": fname,
            "is_static": is_static,
            "is_inline": is_inline,
            "return_raw": ret_raw,
            "return_canon": ret_canon,
            "return_fields": _pair_fields(records.get(ret_raw, {})),
            "params": c_params,
        }
        if variadic:
            protos[fname]["variadic"] = True
    return protos, scans


_INT_TYPE_WIDTHS = {
    "_Bool": 8, "bool": 8,
    "char": 8, "signed char": 8, "unsigned char": 8, "int8_t": 8, "uint8_t": 8,
    "short": 16, "unsigned short": 16, "int16_t": 16, "uint16_t": 16,
    "int": 32, "unsigned int": 32, "int32_t": 32, "uint32_t": 32,
    "long": 64, "unsigned long": 64, "long long": 64, "unsigned long long": 64,
    "int64_t": 64, "uint64_t": 64,
}


def _qual_type_width(qual: str) -> Optional[int]:
    """把 Clang qualType 串映射为整型位宽；指针/引用或非整型返回 None。"""
    t = qual.strip().split("[")[0].split(":")[0].strip()
    if "*" in t or "&" in t:
        return None
    tokens = [w for w in t.split() if w not in ("const", "volatile", "restrict", "_Nullable")]
    return _INT_TYPE_WIDTHS.get(" ".join(tokens))


def _scan_narrow_cast_ast(
    ast_doc: Dict[str, Any],
    src_text: str,
    main_file: Path,
    max_sites: int,
) -> Dict[str, List[Dict[str, Any]]]:
    """遍历 Clang JSON AST，按外层函数分组收集主文件内的窄化整型转换位置（空键表示文件级）。"""
    results: Dict[str, List[Dict[str, Any]]] = {"": []}
    state = {"count": 0}

    def _node_file(node: Dict[str, Any]) -> Optional[str]:
        """取 AST 节点所属源文件；普通位置缺失时回退到宏展开位置。"""
        loc = node.get("loc") or {}
        f = loc.get("file")
        if not f and isinstance(loc.get("expansionLoc"), dict):
            f = loc["expansionLoc"].get("file")
        return f

    def _is_main_file(node: Dict[str, Any]) -> bool:
        """判断节点是否属于主文件；无法判定时按主文件处理，避免漏报。"""
        nf = _node_file(node)
        if not nf:
            return True
        try:
            return Path(nf).resolve() == main_file
        except OSError:
            return True

    def _node_line(node: Dict[str, Any]) -> Optional[int]:
        """取节点行号；无直接行号时用 range.begin 的文件内偏移折算。"""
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
        """登记一处窄化转换（源类型 -> 目标类型）；函数归属未知时忽略。"""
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
        """判断表达式是否为字面量或其括号/一元包裹；常量窄化不构成迁移风险。"""
        k = node.get("kind")
        if k in ("IntegerLiteral", "CharacterLiteral", "FloatingLiteral", "BoolLiteral", "StringLiteral"):
            return True
        if k in ("UnaryOperator", "ParenExpr") and node.get("inner"):
            return _is_const_expr(node["inner"][0])
        return False

    def _visit(node: Any, func: Optional[str], depth: int) -> None:
        """深度优先遍历 AST 记录窄化转换；达到配额即停止，隐式转换只保留剧烈且非常量的下探。"""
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
                    # 隐式 64->32 属惯用写法；只保留位宽剧烈收窄且源自状态的场景。
                    drastic = dst_w <= 16 and src_w >= 32
                    if drastic and inner_list and not _is_const_expr(inner_list[0]):
                        _record(func, node, inner_list[0])
        for ch in node.get("inner") or []:
            _visit(ch, func, depth + 1)

    _visit(ast_doc, "", 0)
    if not results.get(""):
        results.pop("")
    return results


def narrow_cast_health_warnings(
    scans: Dict[str, List[Dict[str, Any]]], func_name: str
) -> List[Dict[str, Any]]:
    """根据文件级窄化转换扫描结果，为指定函数生成 NARROW_CAST 健康告警。"""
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
    """校验 Go ABI0 签名槽位与 C 函数原型在参数数量、ABI 类别和位宽上是否完全匹配。"""
    _require_slice_mode(slice_mode)
    go_slots: List[Tuple[str, int, str, Optional[str]]] = []
    for pname, typ in sig_info.get("go_params", []):
        if typ.startswith("[]"):
            for _, desc_suffix, _ in C_SLICE_MODES[slice_mode]:
                slot_cls = "ptr" if desc_suffix == "ptr" else "int"
                go_slots.append((slot_cls, 64, f"{pname}.{desc_suffix} ({typ})", None))
        elif typ == "string":
            go_slots.append(("ptr", 64, f"{pname}.ptr (string)", None))
            go_slots.append(("int", 64, f"{pname}.len (string)", None))
        elif typ.startswith("*") or typ == "unsafe.Pointer":
            go_slots.append(("ptr", 64, f"{pname} ({typ})", None))
        elif typ in GO_COMPLEX_COMPONENTS:
            comp_bits = GO_SCALAR_TYPES[GO_COMPLEX_COMPONENTS[typ]][0] * 8
            go_slots.append(("fp", comp_bits, f"{pname}_real ({typ})", "real"))
            go_slots.append(("fp", comp_bits, f"{pname}_imag ({typ})", "imag"))
        elif typ in GO_SCALAR_TYPES:
            size, _, kind, _, _ = GO_SCALAR_TYPES[typ]
            go_slots.append(("int" if kind == "gpr" else "fp", size * 8, f"{pname} ({typ})", None))

    has_complex = any(part is not None for _, _, _, part in go_slots)
    if has_complex and c_proto.get("variadic"):
        raise TranspileError("Complex arguments require a non-variadic C prototype")
    c_params = c_proto.get("params", [])
    c_name = c_proto.get("name", "<c_func>")
    go_sig = sig_info.get("signature", "<go_sig>")
    if len(go_slots) != len(c_params):
        raise TranspileError(
            f"Go/C signature arity mismatch for {c_name}: `{go_sig}` expands to {len(go_slots)} C slot(s), "
            f"but C prototype takes {len(c_params)} parameter(s)"
        )

    for idx, (g_cls, g_bits, g_desc, comp_role) in enumerate(go_slots):
        cp_name, cp_raw, cp_canon = c_params[idx]
        c_cls, c_bits = classify_c_type(cp_canon, cp_raw)
        if comp_role is not None:
            if "_Complex" in (cp_raw or "") or "_Complex" in (cp_canon or ""):
                raise TranspileError(
                    f"Go/C parameter mismatch at C slot {idx} ({cp_name}: `{cp_raw}`) of `{c_name}`: "
                    f"Go `{g_desc}` requires two separate named float C parameters; C _Complex is not accepted"
                )
            if (c_cls, c_bits) != ("fp", g_bits):
                raise TranspileError(
                    f"Go/C parameter mismatch at C slot {idx} ({cp_name}: `{cp_raw}`) of `{c_name}`: "
                    f"Go `{g_desc}` expects (fp, {g_bits}-bit), C has ({c_cls}, {c_bits}-bit)"
                )
            if comp_role == "real" and (
                    not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", cp_name)
                    or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", c_params[idx + 1][0])
                    or cp_name == c_params[idx + 1][0]
            ):
                raise TranspileError(
                    f"Go `{g_desc}` requires two distinct named float C parameters; "
                    f"got `{cp_name}`, `{c_params[idx + 1][0]}`"
                )
            continue
        if c_cls == "unknown" and not (sig_info.get("slice_result") or has_complex):
            continue
        if (g_cls, g_bits) != (c_cls, c_bits):
            raise TranspileError(
                f"Go/C parameter mismatch at C slot {idx} ({cp_name}: `{cp_raw}`) of `{c_name}`: "
                f"Go `{g_desc}` expects ({g_cls}, {g_bits}-bit), C has ({c_cls}, {c_bits}-bit)"
            )

    go_results = sig_info.get("go_results", [])
    ret_cls, ret_bits = classify_c_type(c_proto.get("return_canon", ""), c_proto.get("return_raw", ""))
    if not go_results:
        if c_proto.get("return_fields") or not (ret_cls == "void" or ret_cls == "unknown" and not has_complex):
            raise TranspileError(
                f"Go/C return mismatch for `{c_name}`: `{go_sig}` returns void, "
                f"but C returns `{c_proto.get('return_raw')}`"
            )
    elif sig_info.get("slice_result"):
        if c_proto.get("return_fields") or (ret_cls, ret_bits) != ("int", 64):
            raise TranspileError(f"slice prefix {c_name} requires a 64-bit length result")
    elif len(go_results) == 1:
        r_name, r_typ = go_results[0]
        expected = _go_result_slots(go_results)[0][1]
        if c_proto.get("return_fields") or (ret_cls != "unknown" and expected != (ret_cls, ret_bits)):
            raise TranspileError(
                f"Go/C return mismatch for `{c_name}`: Go `{r_name} {r_typ}` expects {expected}, "
                f"but C returns `{c_proto.get('return_raw')}` ({ret_cls}, {ret_bits}-bit)"
            )
    else:
        expected = [slot[1] for slot in _go_result_slots(go_results)]
        actual = [field[1] for field in c_proto.get("return_fields", [])]
        homogeneous = expected[0] == expected[1]
        if actual != expected or (not homogeneous and any(kind == "fp" for kind, _ in expected)):
            raise TranspileError(
                f"Go/C return mismatch for {c_name}: two-result fields {actual} must match {expected}. "
                "Use a natural two-field integer/pointer struct or two identical floats. "
                "For other layouts write a C adapter and keep the Go signature."
            )


def _c_type_to_go(canon_type: str, raw_type: str) -> str:
    """将常见 C 标量或指针类型映射为对应的 Go ABI0 声明类型，无法自动映射时抛错。"""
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
    """将 C 函数名（如蛇形命名）转换为首字母大写的 Go 导出标识符。"""
    parts = [p for p in re.split(r"[^A-Za-z0-9]+", c_name) if p]
    if not parts:
        return "Fn"
    out = "".join(p[0].upper() + p[1:] for p in parts)
    if out[0].isdigit():
        out = "Fn" + out
    return out


def derive_go_signature(c_proto: Dict[str, Any], go_name: Optional[str] = None) -> str:
    """从 Clang AST 提取的 C 函数原型自动推导对应的 Go ABI0 声明签名。"""
    name = go_name or _to_go_ident(c_proto["name"])
    go_params: List[str] = []
    for idx, (pname, p_raw, p_canon) in enumerate(c_proto.get("params", [])):
        clean_p = pname if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", pname) else f"arg{idx}"
        go_t = _c_type_to_go(p_canon, p_raw)
        go_params.append(f"{clean_p} {go_t}")
    go_ret = _c_type_to_go(c_proto.get("return_canon", ""), c_proto.get("return_raw", ""))
    ret_part = f" {go_ret}" if go_ret else ""
    return f"func {name}({', '.join(go_params)}){ret_part}"


def _elf_read_cstr(blob: bytes, off: int) -> str:
    """从 ELF 字符串表读取 NUL 结尾的 C 字符串；偏移越界时返回空串。"""
    if off >= len(blob):
        return ""
    end = blob.find(b"\x00", off)
    return blob[off : (end if end != -1 else len(blob))].decode("utf-8", errors="replace")


def _elf_sections(
    o_bytes: bytes,
    e_shoff: int,
    e_shentsize: int,
    e_shnum: int,
    e_shstrndx: int,
) -> Tuple[List[Dict[str, Any]], bytes, Dict[str, bytes], Dict[str, Dict[str, Any]]]:
    """解析 ELF 节头表并附加节名与节内容，归类 .text 与可分配只读数据节。

    返回 (节列表, 节名字符串表字节, text 节内容表, rodata 节信息表)；SHT_NOBITS 节内容为空。
    """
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

    if e_shstrndx >= len(raw_secs):
        raise TranspileError(f"ELF e_shstrndx ({e_shstrndx}) out of range (e_shnum={len(raw_secs)})")
    shstr_sec = raw_secs[e_shstrndx]
    shstr_data = o_bytes[shstr_sec["sh_offset"] : shstr_sec["sh_offset"] + shstr_sec["sh_size"]]

    sections: List[Dict[str, Any]] = []
    text_sections: Dict[str, bytes] = {}
    rodata_sections: Dict[str, Dict[str, Any]] = {}
    for s in raw_secs:
        s["name"] = _elf_read_cstr(shstr_data, s["sh_name"])
        name = s["name"]
        data = b"" if s["sh_type"] == 8 else o_bytes[s["sh_offset"] : s["sh_offset"] + s["sh_size"]]
        s["data"] = data
        sections.append(s)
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
    return sections, shstr_data, text_sections, rodata_sections


def _elf_symbols(
    sections: List[Dict[str, Any]],
    shstr_data: bytes,
    rodata_sections: Dict[str, Dict[str, Any]],
) -> Tuple[List[Dict[str, Any]], Set[str], Set[str], Dict[str, bytes]]:
    """解析 .symtab 符号表，收集全局/本地函数名集合与 rodata 节内的命名常量块。

    节符号（stype=3）沿用其所在节名；返回 (符号列表, 全局函数, 本地函数, rodata 符号字节块)。
    """
    symbols: List[Dict[str, Any]] = []
    global_funcs: Set[str] = set()
    local_funcs: Set[str] = set()
    rodata_symbols: Dict[str, bytes] = {}

    symtab = next((s for s in sections if s["sh_type"] == 2), None)
    if symtab is not None:
        if symtab["sh_link"] >= len(sections):
            raise TranspileError(f"ELF symtab sh_link ({symtab['sh_link']}) out of range")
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
                sname = _elf_read_cstr(strtab_data, st_name)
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
    return symbols, global_funcs, local_funcs, rodata_symbols


def _elf_relocations(
    sections: List[Dict[str, Any]],
    symbols: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """收集作用于 .text 的 SHT_RELA 重定位项，附带已解析的符号名与符号所属节。"""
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
    return relocations


def parse_elf64_aarch64(o_bytes: bytes) -> Dict[str, Any]:
    """用标准库 struct 解析 AArch64 ELF64 可重定位目标文件（节头、符号、重定位三段）。"""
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

    sections, shstr_data, text_sections, rodata_sections = _elf_sections(
        o_bytes, e_shoff, e_shentsize, e_shnum, e_shstrndx
    )
    symbols, global_funcs, local_funcs, rodata_symbols = _elf_symbols(sections, shstr_data, rodata_sections)
    relocations = _elf_relocations(sections, symbols)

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
    """对编译产出的 ELF64 目标执行重定位白名单校验：拒绝外部符号、非 rodata 引用与未放行调用。"""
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
    """把汇编标签规整为 Plan 9 合法标号：非字母数字替换为下划线，纯数字开头补 L_ 前缀。"""
    s = re.sub(r"[^A-Za-z0-9_]", "_", lbl.lstrip("."))
    if not s or (not prefix and s[0].isdigit()):
        s = "L_" + s
    return f"{prefix}{s}"


def decode_gas_string(lit: str) -> bytes:
    """解码 GAS .ascii/.asciz 引号字符串字面量，支持八进制、十六进制与常见转义。"""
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
    """计算 .p2align/.balign/.align 所需的填充字节；对齐不超过 1 或超过 max_skip 时返回空。"""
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


def _decode_rodata_directive(dname: str, dval: str, cur_len: int) -> bytes:
    """把一条 GAS 数据指令解码为待追加的字节；未识别的指令返回空 bytes。"""
    out = bytearray()
    if dname == "byte":
        for tok in dval.split(","):
            out.append(int(tok.strip(), 0) & 0xFF)
    elif dname in ("hword", "short", "2byte"):
        for tok in dval.split(","):
            out.extend(struct.pack("<H", int(tok.strip(), 0) & 0xFFFF))
    elif dname in ("word", "long", "4byte"):
        for tok in dval.split(","):
            out.extend(struct.pack("<I", int(tok.strip(), 0) & 0xFFFFFFFF))
    elif dname in ("xword", "quad", "8byte"):
        for tok in dval.split(","):
            out.extend(struct.pack("<Q", int(tok.strip(), 0) & 0xFFFFFFFFFFFFFFFF))
    elif dname == "float":
        for tok in dval.split(","):
            out.extend(struct.pack("<f", float(tok.strip())))
    elif dname == "double":
        for tok in dval.split(","):
            out.extend(struct.pack("<d", float(tok.strip())))
    elif dname in ("zero", "space"):
        parts_z = [p.strip() for p in dval.split(",")]
        cnt = int(parts_z[0], 0)
        fill = int(parts_z[1], 0) & 0xFF if len(parts_z) >= 2 and parts_z[1] else 0
        out.extend(bytes([fill]) * cnt)
    elif dname == "fill":
        parts_f = [p.strip() for p in dval.split(",")]
        rep = int(parts_f[0], 0)
        sz = int(parts_f[1], 0) if len(parts_f) >= 2 and parts_f[1] else 1
        val_f = int(parts_f[2], 0) if len(parts_f) >= 3 and parts_f[2] else 0
        fmt_map = {1: "<B", 2: "<H", 4: "<I", 8: "<Q"}
        if sz in fmt_map and rep > 0:
            elem = struct.pack(fmt_map[sz], val_f & ((1 << (8 * sz)) - 1))
            out.extend(elem * rep)
    elif dname in ("p2align", "balign", "align"):
        out.extend(_parse_align_directive(dname, dval, cur_len))
    elif dname in ("ascii", "asciz"):
        s = dval
        if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
            out.extend(decode_gas_string(s[1:-1]))
            if dname == "asciz":
                out.append(0)
    return bytes(out)


@dataclass
class _AsmUnitCursor:
    """parse_clang_asm_unit 的逐行解析游标：当前节、当前函数、rodata 常量池与 .LJTI 收集状态。"""

    functions: Dict[str, List[Tuple[str, str]]] = field(default_factory=dict)
    global_funcs: Set[str] = field(default_factory=set)
    rodata: Dict[str, bytearray] = field(default_factory=dict)
    jump_tables: Dict[str, Tuple[str, List[str]]] = field(default_factory=dict)
    section: str = ".text"
    cur_func: Optional[str] = None
    cur_ro_label: Optional[str] = None
    cur_jti_base: Optional[str] = None
    cur_jti_targets: List[str] = field(default_factory=list)

    def flush_jti(self) -> None:
        """把累计的 .LJTI 偏移表登记进 jump_tables，并重置当前 JTI 收集状态。"""
        if self.cur_ro_label and self.cur_ro_label.startswith(".LJTI") and self.cur_jti_targets and self.cur_jti_base:
            self.jump_tables[self.cur_ro_label] = (self.cur_jti_base, list(self.cur_jti_targets))
        self.cur_jti_base = None
        self.cur_jti_targets = []

    def switch_section(self, section: str) -> None:
        """切换当前节；离开 .text 后停止收集指令，并失效当前 rodata 标签。"""
        self.flush_jti()
        self.section = section
        self.cur_ro_label = None
        if not section.startswith(".text"):
            self.cur_func = None

    def record_loop_depth(self, raw_loop_depth: Optional[int], raw_is_bb_comment: bool) -> None:
        """在 .text 当前函数体内记录由注释推断的循环深度标记（供热点统计）。"""
        if self.section.startswith(".text") and self.cur_func is not None:
            if raw_loop_depth is not None:
                self.functions[self.cur_func].append(("loop_depth", str(raw_loop_depth)))
            elif raw_is_bb_comment:
                self.functions[self.cur_func].append(("loop_depth", "0"))

    def feed_rodata_line(self, line: str) -> None:
        """处理 .rodata 节内一行：标签切换、.LJTI 偏移项累积，或数据指令解码进当前 blob。"""
        m_lbl = re.match(r"^([A-Za-z0-9_.$]+):$", line)
        if m_lbl:
            self.flush_jti()
            self.cur_ro_label = m_lbl.group(1)
            if not self.cur_ro_label.startswith(".LJTI"):
                self.rodata.setdefault(self.cur_ro_label, bytearray())
            return
        if self.cur_ro_label is None:
            return
        if self.cur_ro_label.startswith(".LJTI"):
            m_jti = re.match(
                r"^\.(?:byte|hword|short|2byte|word|long|4byte)\s+\(\s*(\.[A-Za-z0-9_.$]+)\s*-\s*(\.[A-Za-z0-9_.$]+)\s*\)\s*>>\s*2$",
                line,
            )
            if m_jti:
                t_lbl, b_lbl = m_jti.group(1), m_jti.group(2)
                if self.cur_jti_base is None:
                    self.cur_jti_base = b_lbl
                self.cur_jti_targets.append(t_lbl)
            return

        buf = self.rodata[self.cur_ro_label]
        m_dir = re.match(r"^\.(\w+)\s+(.+)$", line)
        if not m_dir:
            return
        dname, dval = m_dir.group(1), m_dir.group(2).strip()
        buf.extend(_decode_rodata_directive(dname, dval, len(buf)))

    def feed_text_line(self, line: str, raw_loop_depth: Optional[int], raw_is_bb_comment: bool) -> None:
        """处理 .text 节内一行：.globl 登记、本地标签/PCALIGN、函数标签切换或指令收集。"""
        m_globl = re.match(r"^\.(?:globl|global)\s+([A-Za-z_][A-Za-z0-9_.$]*)$", line)
        if m_globl:
            self.global_funcs.add(m_globl.group(1))
            return

        if line.startswith("."):
            m_local = re.match(r"^(\.[A-Za-z0-9_.$]+):$", line)
            if m_local and self.cur_func is not None:
                self.functions[self.cur_func].append(("label", m_local.group(1)))
                self.record_loop_depth(raw_loop_depth, raw_is_bb_comment)
            elif self.cur_func is not None:
                m_align = re.match(r"^\.(p2align|balign|align)\s+(\d+)(?:\s*,.*)?$", line)
                if m_align:
                    dname, raw_n = m_align.group(1), int(m_align.group(2))
                    align_bytes = (1 << raw_n) if dname in ("p2align", "align") else raw_n
                    if align_bytes in (16, 32, 64):
                        self.functions[self.cur_func].append(("raw_plan9", f"\tPCALIGN ${align_bytes}"))
                elif line.startswith(".Lfunc_end"):
                    self.cur_func = None
            return

        m_flbl = re.match(r"^([A-Za-z_][A-Za-z0-9_.$]*):$", line)
        if m_flbl:
            lbl = m_flbl.group(1)
            if lbl.startswith(".L"):
                if self.cur_func is not None:
                    self.functions[self.cur_func].append(("label", lbl))
                    if raw_loop_depth is not None:
                        self.functions[self.cur_func].append(("loop_depth", str(raw_loop_depth)))
            else:
                self.cur_func = lbl
                self.functions.setdefault(self.cur_func, [])
            return

        if self.cur_func is not None:
            self.functions[self.cur_func].append(("insn", line))


def parse_clang_asm_unit(asm_text: str, target_func: Optional[str]) -> Dict[str, Any]:
    """把 Clang -S ARM64 汇编解析为函数体、全局符号、.rodata 常量池与 .LJTI 跳表，并选定目标函数。"""
    cur = _AsmUnitCursor()
    for raw in asm_text.splitlines():
        m_lh = re.search(r"//\s*=>\s*This Inner Loop Header:\s*Depth=(\d+)", raw)
        m_il = re.search(r"//\s*in Loop:.*?\bDepth=(\d+)", raw)
        raw_loop_depth: Optional[int] = (
            int(m_lh.group(1)) if m_lh else (int(m_il.group(1)) if m_il else None)
        )
        raw_is_bb_comment = bool(re.match(r"^\s*//\s*%bb\.\d+:", raw))

        line = re.sub(r"//.*$", "", raw).strip()
        if not line:
            cur.record_loop_depth(raw_loop_depth, raw_is_bb_comment)
            continue

        m_sec = re.match(r"^\.section\s+([^,\s]+)", line)
        if m_sec:
            cur.switch_section(m_sec.group(1))
            continue
        if line in (".text", ".rodata", ".data", ".bss"):
            cur.switch_section(line)
            continue

        if cur.section.startswith(".rodata"):
            cur.feed_rodata_line(line)
            continue

        if not cur.section.startswith(".text"):
            continue
        cur.feed_text_line(line, raw_loop_depth, raw_is_bb_comment)

    cur.flush_jti()

    functions = cur.functions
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
            cand_globals = [f for f in functions if f in cur.global_funcs]
            if len(cand_globals) == 1:
                chosen = cand_globals[0]
            else:
                raise TranspileError(
                    f"Multiple functions found ({sorted(functions)}); specify --c-func explicitly"
                )

    return {
        "chosen": chosen,
        "body_items": functions[chosen],
        "rodata_blobs": {k: bytes(v) for k, v in cur.rodata.items() if v},
        "functions": functions,
        "global_funcs": cur.global_funcs,
        "jump_tables": cur.jump_tables,
    }


def _has_paired_reg_spill_restore(body_items: List[Tuple[str, str]], reg_re: re.Pattern) -> bool:
    """检查函数体中目标寄存器是否同时出现基于 sp 的压栈保存与出栈恢复。"""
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
    """当且仅当 Clang 为 fp/x29 生成了成对的栈保存与栈恢复指令时返回 True。"""
    return _has_paired_reg_spill_restore(body_items, FP_REG_RE)


def has_paired_lr_spill_restore(body_items: List[Tuple[str, str]]) -> bool:
    """当且仅当 Clang 为 lr/x30 生成了成对的栈保存与栈恢复指令时返回 True。"""
    return _has_paired_reg_spill_restore(body_items, LR_REG_RE)


def _gpr_num(reg: str) -> Optional[int]:
    """提取通用寄存器编号（0..30，兼容 fp/lr）；非通用寄存器返回 None。"""
    r = reg.lower().strip()
    if r == "fp":
        return 29
    if r == "lr":
        return 30
    m = re.fullmatch(r"[xw](\d+)", r)
    return int(m.group(1)) if m else None


def map_gpr(reg: str) -> str:
    """把 ARM64 通用寄存器名映射为 Go Plan 9 名称（如 x0->R0、sp->RSP、xzr->ZR）。"""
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
    """把 ARM64 控制流指令翻译成原生 Go Plan 9 助记符；非分支指令返回 None。"""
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
    """判断一条 ARM64 指令是否会改写指定编号的通用寄存器（含前/后变址基址写回）。"""
    s = insn.strip()
    parts = s.split(None, 1)
    if not parts:
        return False
    op = parts[0].lower()
    args = parts[1] if len(parts) > 1 else ""
    if op in ("cmp", "cmn", "tst", "prfm", "b", "bl", "br", "blr", "ret", "cbz", "cbnz", "tbz", "tbnz") or op.startswith("b."):
        return False
    if op in ("str", "strb", "strh", "stp", "stur", "stlr", "stlrb", "stlrh"):
        # 仅前/后变址寻址会改写基址 GPR。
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


def _scan_active_jti_regs(
    body_items: List[Tuple[str, str]],
) -> List[Dict[int, Tuple[str, int, int]]]:
    """识别被提升到循环外的 `adrp + add :lo12:.LJTI` 对，跟踪每条指令处持有跳表基址的活跃寄存器。"""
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
    return active_jti_at


def _match_jti_br_site(
    body_items: List[Tuple[str, str]],
    br_idx: int,
    br_reg_n: int,
    active_jti_at: List[Dict[int, Tuple[str, int, int]]],
    remove_indices: Set[int],
) -> Optional[Dict[str, Any]]:
    """从 `br` 处向当前基本块起点回溯，匹配完整的 `adr + ldr(.LJTI) + add <<2` 跳表分发序列。"""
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
        return None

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

    if ldr_idx is None or adr_idx is None or jti_lbl is None or idx_reg_n is None:
        return None
    return {
        "adr_idx": adr_idx,
        "ldr_idx": ldr_idx,
        "add_idx": add_idx,
        "base_reg_n": base_reg_n,
        "idx_reg_n": idx_reg_n,
        "jti_lbl": jti_lbl,
        "base_lbl": base_lbl,
        "jti_def_pair": jti_def_pair,
    }


def rewrite_jump_tables(
    body_items: List[Tuple[str, str]],
    jump_tables: Dict[str, Tuple[str, List[str]]],
    local_labels: Dict[str, str],
    jtbl_prefix: str = "",
) -> List[Tuple[str, str]]:
    """把 Clang `.LJTI` 跳表分发序列替换为位置无关的 4 字节 Plan 9 分支蹦床表。"""
    if not any(kind == "insn" and (".LJTI" in val or re.match(r"^\s*br\s+", val, re.I)) for kind, val in body_items):
        return body_items

    active_jti_at = _scan_active_jti_regs(body_items)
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

        site = _match_jti_br_site(body_items, br_idx, br_reg_n, active_jti_at, remove_indices)
        if site is None or site["jti_lbl"] not in jump_tables:
            continue
        jti_lbl = site["jti_lbl"]
        idx_reg_n = site["idx_reg_n"]
        ldr_idx = site["ldr_idx"]
        base_reg_n = site["base_reg_n"]
        expected_base, targets = jump_tables[jti_lbl]
        if site["base_lbl"] != expected_base or not targets:
            continue
        if any(t not in local_labels for t in targets):
            raise TranspileError(f"Jump table {jti_lbl} contains non-local target(s): {targets}")
        # 确认索引寄存器在加载偏移与间接跳转之间未被改写。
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

        remove_indices.update({site["adr_idx"], ldr_idx, site["add_idx"]})
        if site["jti_def_pair"]:
            remove_indices.update(site["jti_def_pair"])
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
    """经 Clang 批量汇编非分支指令并提取 `(十六进制机器码, 反汇编注释)`；非 arm64 宿主机 objdump 失败时回退直读 ELF .text。"""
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

        # 交叉编译宿主机上的 GNU objdump 可能不支持 AArch64，此时直接从
        # ELF64 .text 逐条读取 32 位小端机器字作为回退。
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
    """为只读常量池生成 Go Plan 9 的 DATA 与 GLOBL RODATA|NOPTR 声明行。"""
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
    """用指定 Go 工具链的 `go tool asm` 校验生成的 Plan 9 .s 汇编（兼容 Go 1.16+）。"""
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
        goroot_str = rc_goroot.stdout.strip()
        if rc_goroot.returncode != 0 or not goroot_str:
            detail = (rc_goroot.stderr or rc_goroot.stdout).strip()
            raise TranspileError(f"`{go_bin} env GOROOT` failed (rc={rc_goroot.returncode}): {detail}")
        inc_dir = Path(goroot_str) / "pkg" / "include"
        if not inc_dir.is_dir():
            raise TranspileError(f"Go include directory missing under GOROOT: {inc_dir}")
        vp = subprocess.run(
            [go_bin, "tool", "asm", "-I", str(inc_dir), "-o", str(test_o), str(test_s)],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, env=env, timeout=600,
        )
        if vp.returncode != 0:
            raise TranspileError(f"Go assembler ({go_bin}) rejected generated .s:\n{vp.stdout}")


def _extract_bl_targets(body_items: List[Tuple[str, str]]) -> List[str]:
    """按出现顺序收集函数体内全部 `bl` 调用目标。"""
    targets: List[str] = []
    for kind, val in body_items:
        if kind != "insn":
            continue
        parts = val.strip().split(None, 1)
        if parts and parts[0].lower() == "bl" and len(parts) > 1:
            targets.append(parts[1].strip())
    return targets


# 热点循环统计用的向量访存 / SVE / NEON 指令识别正则。
_HOT_VEC_MEM_RE = re.compile(
    r"^(?:ld[1-4]|st[1-4]|svld\w*|svst\w*)\b|^(?:ldr|str|ldp|stp|ldur|stur)\s+q\d+",
    re.I,
)
_HOT_SVE_OP_RE = re.compile(
    r"(?:\bz\d+\.[bhsd]\b|\bp\d+/[mz]\b|^(?:whilel[to]|whileh[is]|whilel[s]|ptest|cnt[bhwdp]|brk[abn]\w*|compact|rdvl|inc[bhwd]|dec[bhwd]|add[vp]l|ld1[bhwd]|st1[bhwd]|sv\w+)\b)",
    re.I,
)
_HOT_NEON_VEC_RE = re.compile(
    r"\bv\d+\.(?:16b|8b|8h|4h|4s|2s|2d|1q|1d|4b)\b|^(?:tbl|tbx|pmull|pmull2|aese|aesd|aesmc|aesimc|sha\w+|eor3|bcax|rax1|xar|sdot|udot)\b",
    re.I,
)


@dataclass
class _LowerCtx:
    """单个函数下沉过程中的可变上下文：plan9 操作流、待编码指令、SP 深度与热点循环计数。"""

    func_name: str
    sig_info: Optional[Dict[str, Any]]
    is_local_helper: bool
    helper_scope: str
    allow_local_calls: bool
    has_local_call: bool
    fp_paired: bool
    lr_paired: bool
    stack_arg_alloc: int
    local_labels: Dict[str, str]
    epilogue_label: Optional[str]
    all_functions: Dict[str, List[Tuple[str, str]]]
    rodata_syms: Dict[str, Tuple[str, bytes]]
    callees: List[str]
    leaf_lr_frame: int = 0
    plan9_ops: List[Tuple[str, Any]] = field(default_factory=list)
    raw_insns_to_encode: List[str] = field(default_factory=list)
    used_rodata: Dict[str, Tuple[str, bytes]] = field(default_factory=dict)
    stack_delta_max: int = 0
    sp_depth: int = 0
    sp_allocs: int = 0
    sp_frees: int = 0
    spill_ops: int = 0
    cur_loop_depth: int = 0
    hot_loop_calls: int = 0
    hot_loop_spills: int = 0
    hot_loop_cross_domain: int = 0
    hot_loop_insns: int = 0
    hot_loop_vec_mem: int = 0
    hot_loop_vec_arith: int = 0
    hot_loop_sve_ops: int = 0

    def lower_insn_stream(self, body_items: List[Tuple[str, str]]) -> None:
        """逐条遍历函数体：标签与循环深度直落，普通指令依次过禁止项检查、栈调整、rodata 引用与分支翻译。"""
        i = 0
        n_items = len(body_items)
        # 只越过零长度的标签和循环深度信息。PCALIGN 可能插入指令，必须保留原控制流。
        n_exec = n_items
        while n_exec and body_items[n_exec - 1][0] in ("label", "loop_depth"):
            n_exec -= 1
        while i < n_items:
            kind, val = body_items[i]
            if kind == "loop_depth":
                self.cur_loop_depth = int(val)
                i += 1
                continue
            if kind == "label":
                self.plan9_ops.append(("raw", f"{self.local_labels[val]}:"))
                i += 1
                continue
            if kind == "raw_plan9":
                self.plan9_ops.append(("raw", val))
                i += 1
                continue

            insn = val.strip()
            op = insn.split(None, 1)[0].lower()
            if op == "bl":
                self._handle_bl(insn)
                i += 1
                continue
            self._check_forbidden(insn)
            if (
                self._translate_stack_adjust(insn)
                or self._translate_rodata_ref(insn)
                or self._translate_branch_or_fail(insn, i, n_exec)
            ):
                i += 1
                continue
            self._check_helper_stack_arg(insn, op)
            self._record_metrics(insn, op)
            idx = len(self.raw_insns_to_encode)
            self.raw_insns_to_encode.append(insn)
            self.plan9_ops.append(("word", idx))
            i += 1

    def _handle_bl(self, insn: str) -> None:
        """处理 `bl`：同一翻译单元内的本地辅助调用改写为 Plan 9 CALL，其余一律拒绝。"""
        callee = insn.split(None, 1)[1].strip() if len(insn.split(None, 1)) > 1 else ""
        if self.allow_local_calls and callee in self.all_functions:
            if self.cur_loop_depth >= 1:
                self.hot_loop_calls += 1
            self.plan9_ops.append(("raw", f"\tCALL __c2p9_{self.helper_scope}_{callee}<>(SB)"))
            return
        raise TranspileError(
            f"Forbidden instruction 'bl' in {self.func_name}: {insn!r} "
            "(external BL/BLR calls not allowed in Go Plan 9 kernels)"
        )

    def _check_forbidden(self, insn: str) -> None:
        """拒绝 BL/BLR/PAC 类指令，以及触碰 Go 保留寄存器（x27/x28/x18 与未成对保存的 lr/fp）的指令。"""
        op = insn.split(None, 1)[0].lower()
        if op in FORBIDDEN_OPS:
            raise TranspileError(
                f"Forbidden instruction {op!r} in {self.func_name}: {insn!r} "
                "(no BL/BLR/PAC calls allowed in leaf Go Plan 9 / SVE kernels)"
            )
        if FORBIDDEN_ALWAYS_RE.search(insn):
            raise TranspileError(
                f"Forbidden reserved Go register (x27/REGTMP, x28/g, x18) touched: {insn!r}"
            )
        if LR_REG_RE.search(insn) and not self.lr_paired:
            raise TranspileError(
                f"Forbidden reserved Go register (x30/lr) touched without paired stack spill/restore in {self.func_name}: {insn!r}"
            )
        if FP_REG_RE.search(insn) and not self.fp_paired:
            raise TranspileError(
                f"Frame pointer (x29/fp) modified without paired stack spill/restore in {self.func_name}: {insn!r}"
            )

    def _alloc_stack_bytes(self, imm: int) -> None:
        """累计 SP 分配深度并校验 512B NOSPLIT 预算；超限即抛 TranspileError。"""
        self.sp_depth += imm
        self.sp_allocs += 1
        self.stack_delta_max = max(self.stack_delta_max, self.sp_depth)
        if self.stack_arg_alloc + self.stack_delta_max > 512:
            raise TranspileError(
                f"Stack allocation {self.stack_arg_alloc + self.stack_delta_max}B exceeds safe NOSPLIT budget (512B)"
            )

    def _translate_stack_adjust(self, insn: str) -> bool:
        """把 sub/add sp 与前/后变址的 sp 压栈、弹栈翻译成原生 SUB/ADD $N, RSP；命中返回 True。"""
        m_sub_sp = re.match(r"^sub\s+sp,\s*sp,\s*#(\d+|0x[0-9a-f]+)$", insn, re.I)
        if m_sub_sp:
            imm = int(m_sub_sp.group(1), 0)
            self._alloc_stack_bytes(imm)
            self.plan9_ops.append(("raw", f"\tSUB ${imm}, RSP"))
            return True

        m_add_sp = re.match(r"^add\s+sp,\s*sp,\s*#(\d+|0x[0-9a-f]+)$", insn, re.I)
        if m_add_sp:
            imm = int(m_add_sp.group(1), 0)
            self.sp_depth = max(0, self.sp_depth - imm)
            self.sp_frees += 1
            self.plan9_ops.append(("raw", f"\tADD ${imm}, RSP"))
            return True

        m_pre_sp = re.match(r"^(str|stp)\s+(.+?),\s*\[\s*sp\s*,\s*#-(\d+|0x[0-9a-f]+)\s*\]!$", insn, re.I)
        if m_pre_sp:
            st_op, st_regs, imm_s = m_pre_sp.group(1), m_pre_sp.group(2), m_pre_sp.group(3)
            imm = int(imm_s, 0)
            self._alloc_stack_bytes(imm)
            self.plan9_ops.append(("raw", f"\tSUB ${imm}, RSP"))
            idx = len(self.raw_insns_to_encode)
            self.raw_insns_to_encode.append(f"{st_op} {st_regs}, [sp]")
            self.plan9_ops.append(("word", idx))
            return True

        m_post_sp = re.match(r"^(ldr|ldp)\s+(.+?),\s*\[\s*sp\s*\]\s*,\s*#(\d+|0x[0-9a-f]+)$", insn, re.I)
        if m_post_sp:
            ld_op, ld_regs, imm_s = m_post_sp.group(1), m_post_sp.group(2), m_post_sp.group(3)
            imm = int(imm_s, 0)
            self.sp_depth = max(0, self.sp_depth - imm)
            self.sp_frees += 1
            idx = len(self.raw_insns_to_encode)
            self.raw_insns_to_encode.append(f"{ld_op} {ld_regs}, [sp]")
            self.plan9_ops.append(("word", idx))
            self.plan9_ops.append(("raw", f"\tADD ${imm}, RSP"))
            return True
        return False

    def _translate_rodata_ref(self, insn: str) -> bool:
        """延迟消费 .rodata 引用：adrp 先吞掉，:lo12: 访问落成直接符号操作；命中返回 True。"""
        m_adrp = re.match(r"^adrp\s+(x\d+|fp),\s*([A-Za-z0-9_.$]+)(?:\s*\+\s*(\d+|0x[0-9a-f]+))?$", insn, re.I)
        if m_adrp:
            ro_lbl = m_adrp.group(2)
            if ro_lbl not in self.rodata_syms:
                raise TranspileError(f"Unsupported external symbol in adrp: {insn!r}")
            return True

        if ":lo12:" in insn:
            return self._translate_lo12(insn)

        if ":got:" in insn or "@PAGE" in insn or ".LJTI" in insn:
            raise TranspileError(f"Unsupported relocation expression: {insn!r}")
        return False

    def _translate_lo12(self, insn: str) -> bool:
        """把 `:lo12:` 的 add/ldr 翻成 Plan 9 直接符号访问并登记使用到的 rodata 符号；未识别形式抛错。"""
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
            if ro_lbl not in self.rodata_syms:
                raise TranspileError(f"External rodata symbol in :lo12: add: {insn!r}")
            sym_name, blob = self.rodata_syms[ro_lbl]
            self.used_rodata[ro_lbl] = (sym_name, blob)
            sym_off = int(off_s, 0) if off_s else 0
            sym_ref = f"{sym_name}<>+{sym_off}(SB)" if sym_off else f"{sym_name}<>(SB)"
            self.plan9_ops.append(("raw", f"\tMOVD ${sym_ref}, {map_gpr(dst_x)}"))
            return True
        if m_ldr:
            ld_op, dst, base_x, ro_lbl, off_s = (
                m_ldr.group(1).lower(), m_ldr.group(2).lower(), m_ldr.group(3).lower(), m_ldr.group(4), m_ldr.group(5)
            )
            if ro_lbl not in self.rodata_syms:
                raise TranspileError(f"External rodata symbol in :lo12: ldr: {insn!r}")
            sym_name, blob = self.rodata_syms[ro_lbl]
            self.used_rodata[ro_lbl] = (sym_name, blob)
            sym_off = int(off_s, 0) if off_s else 0
            sym_ref = f"{sym_name}<>+{sym_off}(SB)" if sym_off else f"{sym_name}<>(SB)"
            dst_reg = "R29" if dst == "fp" else (f"R{dst[1:]}" if dst[0] in ("x", "w") else dst[1:])

            # 直接符号装载，避免踩掉共享的 adrp 页基址寄存器。
            if ld_op == "ldr" and dst.startswith("q"):
                p9_base = map_gpr(base_x)
                self.plan9_ops.append(("raw", f"\tMOVD ${sym_ref}, {p9_base}"))
                self.plan9_ops.append(("raw", f"\tVLD1 ({p9_base}), [V{dst[1:]}.B16]"))
            elif ld_op == "ldr" and dst.startswith("d"):
                self.plan9_ops.append(("raw", f"\tFMOVD {sym_ref}, F{dst[1:]}"))
            elif ld_op == "ldr" and dst.startswith("s"):
                self.plan9_ops.append(("raw", f"\tFMOVS {sym_ref}, F{dst[1:]}"))
            elif ld_op == "ldr" and (dst.startswith("x") or dst == "fp"):
                self.plan9_ops.append(("raw", f"\tMOVD {sym_ref}, {dst_reg}"))
            elif ld_op == "ldr" and dst.startswith("w"):
                self.plan9_ops.append(("raw", f"\tMOVWU {sym_ref}, {dst_reg}"))
            elif ld_op == "ldrb":
                self.plan9_ops.append(("raw", f"\tMOVBU {sym_ref}, {dst_reg}"))
            elif ld_op == "ldrh":
                self.plan9_ops.append(("raw", f"\tMOVHU {sym_ref}, {dst_reg}"))
            elif ld_op == "ldrsw":
                self.plan9_ops.append(("raw", f"\tMOVW {sym_ref}, {dst_reg}"))
            elif ld_op == "ldrsh":
                self.plan9_ops.append(("raw", f"\tMOVH {sym_ref}, {dst_reg}"))
            elif ld_op == "ldrsb":
                self.plan9_ops.append(("raw", f"\tMOVB {sym_ref}, {dst_reg}"))
            else:
                raise TranspileError(f"Unsupported :lo12: load form: {insn!r}")
            return True
        raise TranspileError(f"Unsupported :lo12: relocation expression: {insn!r}")

    def _translate_branch_or_fail(self, insn: str, idx: int, n_exec: int) -> bool:
        """翻译分支与 ret；结构性末条返回（其后仅余标签或对齐伪指令）直接吞掉不落行；未识别返回 False。"""
        if insn.split(None, 1)[0].lower() == "br":
            raise TranspileError(f"Indirect branch without validated jump table forbidden: {insn!r}")
        br = try_translate_branch(insn, self.local_labels, self.epilogue_label)
        if br is None:
            return False
        # 只省原始返回，避免显式跳转目标与内部尾声标签同名时被误删。
        if idx == n_exec - 1 and insn.strip().lower() == "ret":
            return True
        self.plan9_ops.append(("raw", br))
        return True

    def _check_helper_stack_arg(self, insn: str, op: str) -> None:
        """非叶本地辅助函数在分配栈帧前不得读取调用方栈参数（Go 会为其追加 16B CALL 帧）。"""
        if (
            self.is_local_helper
            and self.has_local_call
            and self.sp_depth == 0
            and op in ("ldr", "ldp", "ldrb", "ldrh", "ldrsw", "ldrsh", "ldrsb")
            and re.search(r"\[\s*sp(?:\s*,|\s*\])", insn, re.I)
        ):
            raise TranspileError(
                f"Non-leaf local helper {self.func_name} reads caller stack args before frame allocation: {insn!r}"
            )

    def _record_metrics(self, insn: str, op: str) -> None:
        """统计栈溢出访问与内层循环（Depth>=1）中的向量访存、SVE/NEON 运算及跨域搬动计数。"""
        if op in ("ldr", "ldp", "str", "stp") and re.search(r"\[\s*sp(?:\s*,|\s*\])", insn, re.I):
            self.spill_ops += 1
            if self.cur_loop_depth >= 1:
                self.hot_loop_spills += 1
        elif (
            self.cur_loop_depth >= 1
            and op in ("ldrb", "strb", "ldrh", "strh", "ldrsw", "ldur", "stur")
            and re.search(r"\[\s*sp(?:\s*,|\s*\])", insn, re.I)
        ):
            self.hot_loop_spills += 1

        if self.cur_loop_depth >= 1 and re.match(
            r"^(?:fmov\s+[xw]\d+,\s*[ds]\d+|(?:u?mov|smov)\s+[xw]\d+,\s*v\d+\.)", insn, re.I
        ):
            self.hot_loop_cross_domain += 1

        if self.cur_loop_depth >= 1:
            self.hot_loop_insns += 1
            if _HOT_VEC_MEM_RE.search(insn):
                self.hot_loop_vec_mem += 1
            elif _HOT_SVE_OP_RE.search(insn):
                self.hot_loop_sve_ops += 1
            elif op != "mov" and _HOT_NEON_VEC_RE.search(insn):
                self.hot_loop_vec_arith += 1


def _render_lowered_text(ctx: _LowerCtx, encoded: List[Tuple[str, str]], march: str) -> List[str]:
    """把 plan9 操作流与已编码的 WORD 拼装为最终 TEXT 段文本行（含 TEXT 头、序言、尾声与 RET）。"""
    text_lines: List[str] = []
    if ctx.is_local_helper:
        flags = "NOSPLIT" if ctx.has_local_call else "NOSPLIT|NOFRAME"
        text_lines.append(f"// local static helper ({ctx.func_name}, -march={march})")
        text_lines.append(f"TEXT __c2p9_{ctx.helper_scope}_{ctx.func_name}<>(SB), {flags}, $0-0")
    else:
        assert ctx.sig_info is not None
        frame_bytes = 8 if ctx.leaf_lr_frame else 0
        text_lines.append(f"// {ctx.sig_info['signature']} (-march={march}, c_func={ctx.func_name})")
        text_lines.append(f"TEXT ·{ctx.sig_info['go_name']}(SB), NOSPLIT, ${frame_bytes}-{ctx.sig_info['argsize']}")
        if ctx.sig_info["prologue"]:
            text_lines.append("\t// ABI0 prologue (" + "; ".join(ctx.sig_info["c_params_desc"]) + ")")
            text_lines.extend(ctx.sig_info["prologue"])
            text_lines.append("")

    has_epilogue_branch = False
    for kind, val in ctx.plan9_ops:
        if kind == "raw":
            if ctx.epilogue_label and ctx.epilogue_label in val:
                has_epilogue_branch = True
            text_lines.append(val)
        else:
            word_hex, disasm = encoded[val]
            text_lines.append(f"\tWORD $0x{word_hex} // {disasm}")

    if ctx.sig_info is not None:
        if has_epilogue_branch and ctx.epilogue_label:
            text_lines.append(f"{ctx.epilogue_label}:")
        if ctx.sig_info["epilogue"]:
            text_lines.extend(ctx.sig_info["epilogue"])
    text_lines.append("\tRET")
    text_lines.append("")
    return text_lines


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
    """把单个 C 函数体下沉为 Plan 9 文本行：改写跳表、逐条翻译、批量编码并汇总热点指标。"""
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

    ctx = _LowerCtx(
        func_name=func_name,
        sig_info=sig_info,
        is_local_helper=is_local_helper,
        helper_scope=helper_scope,
        allow_local_calls=allow_local_calls,
        has_local_call=has_local_call,
        fp_paired=fp_paired,
        lr_paired=lr_paired,
        stack_arg_alloc=stack_arg_alloc,
        local_labels=local_labels,
        epilogue_label=epilogue_label,
        all_functions=all_functions,
        rodata_syms=rodata_syms,
        callees=callees,
        leaf_lr_frame=leaf_lr_frame,
    )
    ctx.lower_insn_stream(body_items)

    if ctx.sp_allocs > 0 and ctx.sp_frees == 0:
        raise TranspileError(f"Unbalanced stack allocation in {func_name}: SUB SP without matching ADD SP")

    encoded = batch_encode_words(ctx.raw_insns_to_encode, clang_path, objdump_path, march, target)
    text_lines = _render_lowered_text(ctx, encoded, march)

    return {
        "c_func": func_name,
        "helper_sym": f"__c2p9_{helper_scope}_{func_name}" if is_local_helper else func_name,
        "fn_label_prefix": label_prefix,
        "word_count": len(encoded),
        "stack_delta_max": ctx.stack_delta_max,
        "stack_arg_alloc": stack_arg_alloc,
        "leaf_lr_frame": leaf_lr_frame,
        "has_local_call": has_local_call,
        "callees": callees,
        "spill_ops": ctx.spill_ops,
        "hot_loop_calls": ctx.hot_loop_calls,
        "hot_loop_spills": ctx.hot_loop_spills,
        "hot_loop_cross_domain": ctx.hot_loop_cross_domain,
        "hot_loop_insns": ctx.hot_loop_insns,
        "hot_loop_vec_mem": ctx.hot_loop_vec_mem,
        "hot_loop_vec_arith": ctx.hot_loop_vec_arith,
        "hot_loop_sve_ops": ctx.hot_loop_sve_ops,
        "fp_spilled_paired": fp_paired,
        "lr_spilled_paired": lr_paired,
        "used_rodata": ctx.used_rodata,
        "text_lines": text_lines,
    }


def _build_rodata_sym_map(
    rodata_blobs: Dict[str, bytes],
    elf_info: Optional[Dict[str, Any]],
    go_name: str,
    helper_scope: Optional[str],
) -> Dict[str, Tuple[str, bytes]]:
    """合并 ELF 精确 rodata 后，为每个本地常量块分配带 helper 前缀的 Plan 9 符号名。"""
    if elf_info is not None:
        for rname, rbytes in elf_info.get("rodata_symbols", {}).items():
            if rbytes:
                rodata_blobs[rname] = rbytes
    sym_prefix = f"__c2p9_{helper_scope}_" if helper_scope else f"__c2p9_{go_name}_"
    return {
        raw_lbl: (f"{sym_prefix}ro{idx}", blob)
        for idx, (raw_lbl, blob) in enumerate(sorted(rodata_blobs.items()))
    }


def _build_local_call_graph(
    func_name: str,
    all_functions: Dict[str, List[Tuple[str, str]]],
    allow_local_calls: bool,
) -> Tuple[List[str], Dict[str, List[str]]]:
    """按 bl 目标建立可达调用图（BFS 序），拒绝被禁用的本地调用、外部调用与递归环。"""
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

    # 环检测（NOSPLIT 下不允许递归）。
    color: Dict[str, int] = {}

    def _dfs_cycle(node: str) -> None:
        """三色 DFS 检测局部调用环；发现回边即抛 TranspileError。"""
        color[node] = 1
        for nxt in call_graph.get(node, []):
            st = color.get(nxt, 0)
            if st == 1:
                raise TranspileError(f"Recursive local call cycle forbidden in {func_name}: {node} -> {nxt}")
            if st == 0:
                _dfs_cycle(nxt)
        color[node] = 2

    _dfs_cycle(func_name)
    return reachable_order, call_graph


def _lower_reachable_functions(
    reachable_order: List[str],
    all_functions: Dict[str, List[Tuple[str, str]]],
    func_name: str,
    sig_info: Dict[str, Any],
    march: str,
    clang_path: str,
    objdump_path: str,
    rodata_syms: Dict[str, Tuple[str, bytes]],
    jump_tables: Dict[str, Tuple[str, List[str]]],
    scope: str,
    label_prefix: str,
    allow_local_calls: bool,
    allow_jump_tables: bool,
    target: Optional[str],
    emitted_helpers: Optional[Set[str]],
) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, Tuple[str, bytes]], List[str], List[Dict[str, Any]], List[str]]:
    """按可达顺序逐个下沉函数：入口函数带 ABI0 签名，其余生成本地辅助块并登记已发射集合。

    返回 (各函数下沉结果, 合并使用的 rodata, 合并文本行, 辅助块列表, 本轮新发射的辅助函数名)。
    """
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
    return lowered_by_fn, combined_used_rodata, combined_text, helper_blocks, local_helpers_emitted


def _compute_dag_stack_budget(
    lowered_by_fn: Dict[str, Dict[str, Any]],
    call_graph: Dict[str, List[str]],
    func_name: str,
) -> int:
    """计算入口函数加全部本地辅助的联合最坏栈深（含 16B CALL 帧与叶函数 LR 帧预留）。"""
    stack_memo: Dict[str, int] = {}

    def _dag_stack(fn: str) -> int:
        """递归求单函数沿调用 DAG 的栈成本，已算过的节点直接走 memo。"""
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

    return _dag_stack(func_name)


def _filter_new_rodata_syms(
    combined_used_rodata: Dict[str, Tuple[str, bytes]],
    emitted_rodata_syms: Optional[Set[str]],
) -> Dict[str, Tuple[str, bytes]]:
    """按已发射符号集合过滤本次需要落盘的 rodata，并登记新符号避免跨单元重复 GLOBL。"""
    rodata_to_emit: Dict[str, Tuple[str, bytes]] = {}
    for raw_lbl, (sym_name, blob) in combined_used_rodata.items():
        if emitted_rodata_syms is not None:
            if sym_name in emitted_rodata_syms:
                continue
            emitted_rodata_syms.add(sym_name)
        rodata_to_emit[raw_lbl] = (sym_name, blob)
    return rodata_to_emit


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
    slice_result=None,
) -> Dict[str, Any]:
    """把 Clang -S 输出下沉为互相隔离的 Plan 9 rodata 与 TEXT 块（可在单元测试中直接调用）。"""
    sig_info = parse_go_signature(go_sig, slice_mode=slice_mode, slice_result=slice_result)
    parsed = parse_clang_asm_unit(asm_text, c_func)
    func_name = parsed["chosen"]
    all_functions = parsed["functions"]
    jump_tables = parsed["jump_tables"]

    go_name = sig_info["go_name"]
    scope = helper_scope or (f"{label_prefix}{go_name}" if label_prefix else go_name)
    rodata_syms = _build_rodata_sym_map(dict(parsed["rodata_blobs"]), elf_info, go_name, helper_scope)

    reachable_order, call_graph = _build_local_call_graph(func_name, all_functions, allow_local_calls)

    if elf_info is not None:
        validate_elf_relocations(
            elf_info,
            allow_local_calls=allow_local_calls,
            allowed_local_funcs=set(all_functions.keys()),
        )

    (
        lowered_by_fn,
        combined_used_rodata,
        combined_text,
        helper_blocks,
        local_helpers_emitted,
    ) = _lower_reachable_functions(
        reachable_order,
        all_functions,
        func_name,
        sig_info,
        march,
        clang_path,
        objdump_path,
        rodata_syms,
        jump_tables,
        scope,
        label_prefix,
        allow_local_calls,
        allow_jump_tables,
        target,
        emitted_helpers,
    )

    entry_res = lowered_by_fn[func_name]
    total_stack_max = _compute_dag_stack_budget(lowered_by_fn, call_graph, func_name)
    if total_stack_max > 512:
        raise TranspileError(
            f"Combined stack allocation {total_stack_max}B across {func_name} and helpers exceeds safe NOSPLIT budget (512B)"
        )

    rodata_to_emit = _filter_new_rodata_syms(combined_used_rodata, emitted_rodata_syms)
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


def analyze_unit_health(unit: Dict[str, Any], c_source: str = "") -> Dict[str, Any]:
    """对生成的内核做体积、栈与向量化健康检查，返回指标汇总与告警列表。"""
    word_count = int(unit.get("word_count", 0))
    stack_delta_max = int(unit.get("stack_delta_max", 0))
    total_stack_max = int(unit.get("total_stack_max", stack_delta_max))
    effective_stack = max(stack_delta_max, total_stack_max)
    has_always_inline = "always_inline" in (c_source or "")
    warnings = _collect_unit_health_warnings(unit, effective_stack, has_always_inline)
    hot_loop_insns = int(unit.get("hot_loop_insns", 0))
    hot_loop_vec_mem = int(unit.get("hot_loop_vec_mem", 0))
    hot_loop_vec_arith = int(unit.get("hot_loop_vec_arith", 0))
    hot_loop_sve_ops = int(unit.get("hot_loop_sve_ops", 0))
    hot_loop_vec_ratio = round(
        (hot_loop_vec_mem + hot_loop_vec_arith + hot_loop_sve_ops) / max(1, hot_loop_insns), 3
    )
    out_h: Dict[str, Any] = {
        "code_bytes": word_count * 4,
        "spill_ops": int(unit.get("spill_ops", 0)),
        "hot_loop_calls": int(unit.get("hot_loop_calls", 0)),
        "hot_loop_spills": int(unit.get("hot_loop_spills", 0)),
        "hot_loop_cross_domain": int(unit.get("hot_loop_cross_domain", 0)),
        "hot_loop_insns": hot_loop_insns,
        "hot_loop_vec_mem": hot_loop_vec_mem,
        "hot_loop_vec_arith": hot_loop_vec_arith,
        "hot_loop_sve_ops": hot_loop_sve_ops,
        "hot_loop_vec_ratio": hot_loop_vec_ratio,
        "stack_delta_max": stack_delta_max,
        "total_stack_max": total_stack_max,
        "health_warnings": warnings,
    }
    vec_remarks = list(unit.get("vectorize_remarks") or [])
    if vec_remarks:
        out_h["vectorize_remarks"] = vec_remarks
    return out_h


def _collect_unit_health_warnings(
    unit: Dict[str, Any],
    effective_stack: int,
    has_always_inline: bool,
) -> List[Dict[str, Any]]:
    """按代码体积、栈压力与热点循环行为生成结构化健康告警；SIMD 档位检查单独见 _simd_tier_warnings。"""
    word_count = int(unit.get("word_count", 0))
    code_bytes = word_count * 4
    spill_ops = int(unit.get("spill_ops", 0))
    hot_loop_calls = int(unit.get("hot_loop_calls", 0))
    hot_loop_spills = int(unit.get("hot_loop_spills", 0))
    hot_loop_cross_domain = int(unit.get("hot_loop_cross_domain", 0))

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
    warnings.extend(_simd_tier_warnings(unit))
    return warnings


def _simd_tier_warnings(unit: Dict[str, Any]) -> List[Dict[str, Any]]:
    """检查 SIMD/SVE 档位是否真的发出了向量指令，以及 Clang 放弃向量化的具体位置。"""
    march_l = str(unit.get("march", "")).lower()
    no_vec = bool(unit.get("no_vectorize", False))
    vec_remarks = list(unit.get("vectorize_remarks") or [])
    missed_remarks = [r for r in vec_remarks if r.get("status") == "missed"]
    hot_loop_insns = int(unit.get("hot_loop_insns", 0))
    hot_loop_vec_mem = int(unit.get("hot_loop_vec_mem", 0))
    hot_loop_vec_arith = int(unit.get("hot_loop_vec_arith", 0))
    hot_loop_sve_ops = int(unit.get("hot_loop_sve_ops", 0))

    warnings: List[Dict[str, Any]] = []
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
    return warnings


def _check_record_cflags(flags: List[str], march: str, opt_level: str, target: Optional[str]) -> None:
    """按追加顺序核对直接指定的三个目标选项。auto 的每次候选编译均须与记录相符。"""
    expected = {"march": march, "opt_level": opt_level, "target": _target_triple(target)}
    supplied = {}
    args = iter(flags)
    for flag in args:
        if flag in ("-I", "-D", "-U", "-isystem", "-iquote", "-include", "-imacros"):
            next(args, None)  # 路径或宏值即使形似选项也不参与比较。
        elif flag.startswith("-march="):
            supplied["march"] = flag.partition("=")[2]
        elif flag in ("-target", "--target"):
            supplied["target"] = next(args, "")
        elif flag.startswith(("-target=", "--target=")):
            supplied["target"] = flag.partition("=")[2]
        elif re.fullmatch(r"-O(?:[0-9]+|fast|[sgz])?", flag):
            supplied["opt_level"] = flag[1:]
    for key, value in supplied.items():
        if value != expected[key]:
            raise TranspileError(
                f"--build-record: --cflag/cflags overrides {key}={expected[key]!r} with {value!r}. "
                f"Remove the conflicting flag or set {key} directly."
            )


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
    """构造 Clang 编译命令：Go 运行时安全参数、保留寄存器固定、可选 mtune/循环对齐与附加参数。

    reserve_x30 为 None 时按「禁用本地调用即预留」推断；不支持的可选参数经探测后跳过。
    """
    if _BUILD_TRACE is not None and extra_cflags:
        _check_record_cflags(extra_cflags, march, opt_level, target)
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
    """把 C 源码编译成 ARM64 汇编文本；SIMD/SVE 档位需要时顺带收集 loop-vectorize 诊断。"""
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
            remarks_out.extend(parse_clang_vec_remarks(proc.stdout, with_reason=True))
        if _BUILD_TRACE is not None:
            _BUILD_TRACE.append({
                "c_source": str(c_path),
                "c_sha256": _sha256_file(c_path),
                "march": march,
                "opt_level": opt_level,
                "defines": [flag for flag in clang_cmd if flag.startswith("-D")],
                "include_dirs": [flag[2:] for flag in clang_cmd if flag.startswith("-I")],
                "no_vectorize": "-fno-vectorize" in clang_cmd,
                "argv": [flag for flag in clang_cmd if not flag.startswith("-Rpass")],
                "dependencies": _collect_dependencies(clang_cmd, c_path, Path(td)),
            })
        return s_out.read_text(encoding="utf-8")


def _sha256_file(path: Path) -> str:
    """返回文件内容的 SHA-256 十六进制摘要。"""
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


_SYSTEM_ROOTS: Dict[str, Tuple[Path, ...]] = {}


def _system_header_roots(clang: str) -> Tuple[Path, ...]:
    """系统头只能来自固定版本的工具链：clang 的资源目录与系统安装前缀。"""
    if clang not in _SYSTEM_ROOTS:
        roots = [Path("/usr"), Path("/lib"), Path("/lib64"), Path("/opt")]
        try:
            probe = _ORIG_SUBPROCESS_RUN(
                [clang, "-print-resource-dir"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=30
            )
            if probe.returncode == 0 and probe.stdout.strip():
                roots.append(Path(probe.stdout.strip()).resolve())
        except (OSError, subprocess.SubprocessError):
            pass
        _SYSTEM_ROOTS[clang] = tuple(roots)
    return _SYSTEM_ROOTS[clang]


def _classify_header(path: Path, include_dirs: List[str], clang: str = "clang") -> str:
    """按头文件所在位置分类：库原语头、布局头、项目头、系统头，其他来源记为 other。

    系统头只认工具链自带的目录。路径里带 `include` 的项目头或布局头不是系统头，要进依赖清单。
    """
    resolved = path.resolve()
    primitives = (Path(__file__).resolve().parent.parent / "assets" / "plan9-arm64" / "atoms" / "primitives").resolve()
    if resolved.is_relative_to(primitives):
        return "library-header"
    for directory in include_dirs:
        root = Path(directory).resolve()
        if resolved.is_relative_to(root):
            return "layout-header" if "layout" in (root.name + resolved.stem).lower() else "project-header"
    if any(resolved.is_relative_to(root) for root in _system_header_roots(clang)):
        return "system-header"
    return "other-header"


def _dependency_names(body: str) -> List[str]:
    """拆开 make 依赖列表，带空格的路径在依赖文件里写成 `\\ `，按转义还原。"""
    names, current, escaped = [], [], False
    for char in body:
        if escaped:
            current.append(char)
            escaped = False
        elif char == "\\":
            escaped = True
        elif char.isspace():
            if current:
                names.append("".join(current))
                current = []
        else:
            current.append(char)
    if current:
        names.append("".join(current))
    return names


def _collect_dependencies(clang_cmd: List[str], c_path: Path, workdir: Path) -> List[Dict[str, Any]]:
    """用 Clang 的依赖输出列出一次编译实际读取的源与头文件，按来源分类并计算非系统文件的摘要。

    真实工具链下提取失败或结果为空都中止：没有依赖清单的记录无法用来判断布局头、原语头是否变化。
    """
    depfile = workdir / "dependencies.d"
    # 依赖输出只做预处理：去掉汇编输出相关的参数，再追加 -M。
    cmd, skip = [], False
    for flag in clang_cmd:
        if skip:
            skip = False
            continue
        if flag == "-o":
            skip = True
        elif flag not in ("-S", str(c_path)) and not flag.startswith("-Rpass"):
            cmd.append(flag)
    cmd += ["-M", "-MF", str(depfile), str(c_path)]
    proc = _ORIG_SUBPROCESS_RUN(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=600)
    real = _is_real_clang_pipeline()
    if proc.returncode != 0 or not depfile.is_file():
        if real:
            raise TranspileError(f"dependency extraction failed for {c_path}; the build record would not show which headers were read:\n{proc.stdout[-800:]}")
        return []
    _, _, body = depfile.read_text(encoding="utf-8", errors="replace").replace("\\\n ", " ").partition(":")
    names = _dependency_names(body)
    if not names and real:
        raise TranspileError(f"dependency extraction returned nothing for {c_path}; the build record cannot prove which inputs were read")
    dependencies, seen = [], set()
    source = Path(c_path).resolve()
    includes = [flag[2:] for flag in clang_cmd if flag.startswith("-I")]
    for raw in names:
        path = Path(raw)
        if not path.is_file():
            continue
        # Clang 可同时列出公共头及经子目录 ../ 访问的同一头。
        # 两种路径都要相同，避免跨符号链接的 .. 指向另一个文件。
        resolved = path.resolve()
        key = (os.path.normpath(path), resolved)
        if key in seen:
            continue
        seen.add(key)
        kind = "source" if resolved == source else _classify_header(
            path, includes, str(clang_cmd[0]) if clang_cmd else "clang"
        )
        dependencies.append({
            "path": str(path), "kind": kind,
            "sha256": _sha256_file(path) if kind != "system-header" else None,
        })
    return dependencies


def _verified_batch_linkage(manifest_path: Path) -> Optional[Dict[str, Any]]:
    """批次入口核对物化记录：清单摘要、每个生成输入与计划输入都要与物化时一致。

    返回记录链信息；清单旁边没有物化记录时返回 None，表示这是一次独立编译，只能证明生成事实。
    任何不一致都指出变化的对象和应回到的步骤。
    """
    record_path = manifest_path.resolve().parent / "materialize.json"
    if not record_path.is_file():
        return None
    try:
        doc = json.loads(record_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise TranspileError(f"materialize record is unreadable: {record_path}: {exc}; re-run plan9_plan.py materialize")
    if doc.get("schema_version") != 2:
        raise TranspileError(
            f"materialize record {record_path} has schema_version {doc.get('schema_version')!r}; "
            "this compiler verifies version 2 records; re-run plan9_plan.py materialize"
        )
    wanted = manifest_path.resolve()
    outputs = [item for item in doc.get("outputs") or [] if Path(str(item.get("manifest") or "")).resolve() == wanted]
    if len(outputs) != 1:
        raise TranspileError(
            f"materialize record {record_path} lists {len(outputs)} outputs for {manifest_path.name} (expected exactly 1); "
            "re-run plan9_plan.py materialize"
        )
    output = outputs[0]
    # 先核对清单里实际要编译的输入：被替换的输入要点名，再核对清单其余内容与物化的文件。
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise TranspileError(f"batch manifest is unreadable: {manifest_path}: {exc}; re-run plan9_plan.py materialize")
    base = manifest_path.resolve().parent
    known = {str(Path(str(item.get("path") or "")).resolve()) for item in doc.get("files") or []}
    for variant in manifest.get("variants") or []:
        source = Path(str(variant.get("input") or ""))
        source = source if source.is_absolute() else (base / source).resolve()
        if str(source) not in known:
            raise TranspileError(
                f"batch variant input is not one of the materialized files: {source}; "
                "the batch manifest was edited after materialize; re-run plan9_plan.py materialize"
            )
    manifest_sha = _sha256_file(manifest_path)
    if output.get("manifest_sha256") != manifest_sha:
        raise TranspileError(
            f"batch manifest {manifest_path.name} changed after it was materialized "
            f"(recorded {str(output.get('manifest_sha256'))[:12]}, actual {manifest_sha[:12]}); re-run plan9_plan.py materialize"
        )
    for item in doc.get("files") or []:
        path = Path(str(item.get("path") or ""))
        if not path.is_file():
            raise TranspileError(f"materialized input is missing: {path}; restore it or re-run plan9_plan.py materialize")
        actual = _sha256_file(path)
        if actual != item.get("sha256"):
            raise TranspileError(
                f"materialized input changed after materialize: {path} (recorded {str(item.get('sha256'))[:12]}, actual {actual[:12]}); "
                "re-run plan9_plan.py validate and materialize"
            )
    for label, source in (doc.get("sources") or {}).items():
        path = Path(str((source or {}).get("path") or ""))
        actual = _sha256_file(path) if path.is_file() else None
        if actual != (source or {}).get("sha256"):
            raise TranspileError(
                f"{label} changed after the plan was validated: {path}; re-run brief.py and plan9_plan.py validate"
            )
    recorded_registry = str((doc.get("inputs") or {}).get("registry_sha256") or "")
    if recorded_registry:
        import plan9_plan

        try:
            plan9_plan.verify_layout_inputs(doc.get("sources") or {})
        except (OSError, ValueError) as exc:
            raise TranspileError(f"layout inputs changed after materialize: {exc}") from exc
        current = plan9_plan.registry_digest()
        if current != recorded_registry:
            raise TranspileError(
                f"asset library changed since materialize (recorded {recorded_registry[:12]}, actual {current[:12]}); "
                "re-run plan9_plan.py validate and materialize"
            )
    if manifest.get("plan_digest") != doc.get("plan_digest"):
        raise TranspileError(
            f"batch manifest plan_digest does not match materialize record {record_path}; re-run plan9_plan.py materialize"
        )
    return {
        "materialize_record": {"path": str(record_path), "sha256": _sha256_file(record_path)},
        "plan_digest": doc.get("plan_digest"),
        "briefs_digest": (doc.get("inputs") or {}).get("briefs_sha256"),
        "registry_digest": recorded_registry,
        "regions": output.get("regions") or [],
        "entry_sources": output.get("entry_sources") or {},
    }


def _tool_versions(clang_path: str, go_bin: Optional[str]) -> Dict[str, Optional[str]]:
    """采集工具链版本行：Clang 与 Go，取不到时记为 None。"""
    versions: Dict[str, Optional[str]] = {"clang": None, "go": None}
    for key, command in (("clang", [clang_path, "--version"]), ("go", [go_bin, "version"] if go_bin else None)):
        if not command:
            continue
        try:
            proc = _ORIG_SUBPROCESS_RUN(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=60)
        except (OSError, subprocess.SubprocessError):
            continue
        lines = (proc.stdout or "").splitlines()
        if proc.returncode == 0 and lines:
            versions[key] = lines[0]
    return versions


def _publish_build_record(
    path: Path,
    args: argparse.Namespace,
    result: Dict[str, Any],
    mode: str,
    entries: List[Dict[str, Any]],
    clang_path: str,
    objdump_path: str,
) -> None:
    """把一次成功生成的来源、依赖与产物摘要写成生成记录；任一输出失败时不会走到这里。"""
    output = Path(result.get("output") or "")
    inputs: Dict[str, Any] = {}
    # compiles 会保留 auto 的所有尝试。只有已选中的入口能代表最终汇编。
    target = {"build_tags": result.get("build_tags", args.build_tags)}
    for key in ("march", "opt_level", "target_triple"):
        values = {entry[key] for entry in entries}
        target[key] = next(iter(values)) if len(values) == 1 else "mixed"
    if mode == "batch":
        go_decl = result["output_go"]
        inputs["batch_manifest"] = {"path": str(Path(args.batch).resolve()), "sha256": _sha256_file(Path(args.batch))}
        # 计划摘要只从核对过的物化记录取得；清单里手写的计划摘要不能进入构建记录。
        linkage = result.get("linkage") or {}
        for key in ("plan_digest", "briefs_digest", "registry_digest", "forward_template_sha256"):
            if linkage.get(key):
                inputs[key] = linkage[key]
        if linkage.get("materialize_record"):
            inputs["materialize_record"] = linkage["materialize_record"]
    else:
        go_decl = str(args.emit_go_decl) if args.emit_go_decl else None
        inputs["source"] = {"path": str(args.input), "sha256": _sha256_file(Path(args.input))}
    versions = _tool_versions(clang_path, args.go_bin)
    record = {
        "schema_version": 1,
        "generator": {
            "script": "c2plan9.py", "script_sha256": _sha256_file(Path(__file__)),
            "clang": versions["clang"], "clang_path": clang_path, "go": versions["go"], "objdump": objdump_path,
        },
        "mode": mode,
        "target": target,
        "output": {
            "asm": str(output), "sha256": _sha256_file(output),
            "go_decl": go_decl,
        },
        "inputs": inputs,
        "entries": entries,
        "compiles": _BUILD_TRACE or [],
    }
    linkage = result.get("linkage") or {}
    if mode == "batch" and linkage.get("materialize_record"):
        # 区域状态只到编译引用；是否有效复用由验证回执关联计算，构建记录不自行升级。
        record["regions"] = linkage.get("regions") or []
        record["entry_sources"] = linkage.get("entry_sources") or {}
        if go_decl and any("word_view" in item or "slice_result" in item
                           for group in record["entry_sources"].values() for item in group):
            record["output"].update(go_decl=str(Path(go_decl).resolve()), go_decl_sha256=_sha256_file(Path(go_decl)))
    elif mode == "batch":
        record["plan_link"] = "none"
        record["regions"] = []
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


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
    """把 C 源码编译成可重定位 ELF64 目标文件，用于精确的 .rodata 内容与重定位校验。"""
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
    """判断当前是否为未经 mock 的真实 Clang 流水线；测试打桩环境下跳过依赖真实工具链的逻辑。"""
    return compile_c_to_asm is _ORIG_COMPILE_C_TO_ASM and subprocess.run is _ORIG_SUBPROCESS_RUN


def _should_reserve_x30_for_c(
    clang_path: str,
    allow_local_calls: bool,
    target: Optional[str],
    protos: Dict[str, Dict[str, Any]],
) -> bool:
    """当 Clang 支持 `-ffixed-x30` 且 C 单元像叶函数（无非内联静态辅助）时返回 True。"""
    if not _is_real_clang_pipeline():
        return False
    target_args = tuple(resolve_target_args(target))
    if not _clang_supports_fixed_x30(clang_path, target_args):
        return False
    if not allow_local_calls:
        return True
    has_noninline_static = any(p["is_static"] and not p["is_inline"] for p in protos.values())
    return not has_noninline_static


def _check_pair_layout(sig_info: Dict[str, Any], proto: Dict[str, Any],
                       c_path: Path, flags: List[str]) -> None:
    """逐字段核实目标布局，不能仅凭结构体总长分配寄存器。"""
    record = proto["return_raw"]
    checks = ["__BYTE_ORDER__ == __ORDER_LITTLE_ENDIAN__", "sizeof(void *) == 8"]
    slots = _go_result_slots(sig_info["go_results"])
    for (field, _), (_, (_, bits), off, _) in zip(proto["return_fields"], slots):
        checks.extend([f"__builtin_offsetof({record}, {field}) == {off}",
                       f"sizeof((({record} *)0)->{field}) == {bits // 8}"])
    alignment = max(slot[1][1] // 8 for slot in slots)
    size = align_up(slots[-1][2] + slots[-1][1][1] // 8, alignment)
    checks.extend([f"sizeof({record}) == {size}", f"__alignof__({record}) == {alignment}"])
    code = "\n".join(f'_Static_assert({condition}, "unexpected C result layout");' for condition in checks)
    cmd = [*flags, "-fsyntax-only", "-include", str(c_path.resolve()), "-x", "c", "-"]
    proc = _ORIG_SUBPROCESS_RUN(cmd, input=code + "\n", capture_output=True, text=True, timeout=600)
    if proc.returncode:
        raise TranspileError(f"Cannot verify two-result layout for {proto['name']}: {proc.stderr}")


def _resolve_c_proto_and_go_sig(
    c_path: Path,
    go_sig: Optional[str],
    c_func: Optional[str],
    slice_mode: str,
    check_c_proto: bool,
    protos: Dict[str, Dict[str, Any]],
    flags: List[str],
    slice_result=None,
) -> Tuple[str, Optional[str]]:
    """按当前优化档实际可见的 C 定义推导或核对 Go 签名。"""
    _require_slice_mode(slice_mode)
    pointers = slice_mode == "ptr-only"
    if pointers and (not go_sig or not check_c_proto or not _is_real_clang_pipeline()):
        raise TranspileError("ptr-only requires --go-sig and Clang C prototype checks")
    if slice_result is not None and (not go_sig or not c_func or not check_c_proto
                                     or not _is_real_clang_pipeline() or c_func not in protos):
        raise TranspileError("slice prefix requires the verified C prototype")
    info = parse_go_signature(go_sig, slice_mode=slice_mode, slice_result=slice_result) if go_sig else None
    has_complex = info is not None and any(
        typ in GO_COMPLEX_COMPONENTS for _, typ in info["go_params"])
    if has_complex and not check_c_proto:
        raise TranspileError(
            "complex parameters require the Clang C prototype check; --no-check-c-proto cannot skip it"
        )
    if pointers and not any(typ.startswith("[]") for _, typ in info["go_params"]):
        raise TranspileError("ptr-only requires at least one Go slice parameter")

    pair = info is not None and len(info["go_results"]) == 2
    if pair and (not check_c_proto or not _is_real_clang_pipeline()):
        raise TranspileError("Two-result signatures require Clang layout checks; enable C prototype checking")
    if not _is_real_clang_pipeline():
        if not go_sig:
            raise TranspileError("--go-sig is required when Clang AST inspection is mocked")
        if has_complex:
            raise TranspileError("complex parameters require the real Clang prototype check")
        return go_sig, c_func
    if not check_c_proto and go_sig:
        return go_sig, c_func

    if not protos:
        if not go_sig or pair or pointers or has_complex:
            raise TranspileError(f"No function definitions found in {c_path}")
        return go_sig, c_func

    chosen_c = c_func
    if chosen_c is None:
        non_static = [name for name, p in protos.items() if not p["is_static"]]
        if len(non_static) == 1:
            chosen_c = non_static[0]
        elif len(protos) == 1:
            chosen_c = next(iter(protos))
        elif not go_sig or pair or pointers or has_complex:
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
        sig_info = info or parse_go_signature(resolved_sig, slice_mode=slice_mode)
        validate_go_c_signature(sig_info, protos[chosen_c], slice_mode=slice_mode)
        if len(sig_info["go_results"]) == 2:
            _check_pair_layout(sig_info, protos[chosen_c], c_path, flags)
    if has_complex and not (chosen_c and chosen_c in protos):
        raise TranspileError(
            "complex parameters require a resolved C definition; specify --c-func"
        )

    return resolved_sig, chosen_c


def _effective_stack(unit: Dict[str, Any]) -> int:
    """取 stack_delta_max 与 total_stack_max 的较大值作为有效栈帧字节数。"""
    return max(
        int(unit.get("stack_delta_max", 0)),
        int(unit.get("total_stack_max", unit.get("stack_delta_max", 0))),
    )


def _select_best_opt_level(
    run_one: Callable[[str], Tuple[Dict[str, Any], Dict[str, Any]]],
) -> Tuple[str, Dict[str, Any], Dict[str, Any], Dict[str, Any]]:
    """auto 档择优：先试 O3，命中体积/栈/热点溢出告警时再试 O2/Os，按有效栈、溢出与字数选最优。

    返回 (选定档位, 单元, 健康结果, opt_comparison 说明)；O3 直接达标时也给出 tried 记录。
    """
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
                    "effective_stack": _effective_stack(o3_unit),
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
    o3_stack = _effective_stack(o3_unit)
    o3_spill = int(o3_unit.get("spill_ops", 0))
    o3_hot_spills = int(o3_unit.get("hot_loop_spills", 0))
    o3_words = int(o3_unit.get("word_count", 0))
    for lvl in ("O2", "Os"):
        if lvl not in candidates:
            continue
        cu, ch = candidates[lvl]
        cu_stack = _effective_stack(cu)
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
        qualifying.sort(key=lambda item: (_effective_stack(item[1]), int(item[1].get("spill_ops", 0)), item[1]["word_count"]))
        best_lvl = qualifying[0][0]
    best_unit, best_health = candidates[best_lvl]
    return best_lvl, best_unit, best_health, {
        "mode": "auto",
        "selected": best_lvl,
        "tried": {
            lvl: {
                "word_count": u["word_count"],
                "stack_delta_max": u["stack_delta_max"],
                "effective_stack": _effective_stack(u),
                "spill_ops": int(u.get("spill_ops", 0)),
                "hot_loop_spills": int(u.get("hot_loop_spills", 0)),
            }
            for lvl, (u, _) in candidates.items()
        },
    }


def _compile_and_lower_with_opt(
    c_path: Path,
    go_sig: Optional[str],
    march: str,
    clang_path: str,
    objdump_path: str,
    c_func: Optional[str],
    slice_mode: str,
    extra_cflags: Optional[List[str]],
    opt_level: str,
    check_c_proto: bool,
    variant_idx: Optional[int] = None,
    allow_local_calls: bool = True,
    allow_jump_tables: bool = False,
    target: Optional[str] = None,
    mtune: str = "auto",
    align_loops: int = 64,
    slice_result=None,
) -> Tuple[str, Dict[str, Any], Dict[str, Any], Optional[Dict[str, Any]]]:
    """按指定优化档位（或 auto 择优）编译并下沉 C 函数，返回 (档位, 单元, 健康结果, opt_comparison)。

    run_one 会按 mock 环境探测 compile_c_to_asm 实际接受的参数，避免把新参数传给被替换的实现。
    """
    c_src = c_path.read_text(encoding="utf-8", errors="ignore") if c_path.is_file() else ""
    real_pipeline = _is_real_clang_pipeline()
    accepted_params = set(inspect.signature(compile_c_to_asm).parameters.keys())

    def run_one(lvl: str) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        """按单一优化档位编译、解析 ELF 并下沉一次；-ffixed-x30 编译失败时降级重试。"""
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
        # 优化档可改变预处理分支、函数原型和窄化位置。不得按文件路径跨变体复用。
        flags, protos, narrow = [], {}, {}
        if real_pipeline:
            flags = _build_clang_base_cmd(
                clang_path, march, lvl, extra_cflags, allow_local_calls, allow_jump_tables,
                target, None, mtune, align_loops,
            )
            protos, narrow = _inspect_c_source(c_path, flags, c_src)
        resolved_sig, resolved_func = _resolve_c_proto_and_go_sig(
            c_path, go_sig, c_func, slice_mode, check_c_proto, protos, flags, slice_result=slice_result,
        )
        label_prefix = ""
        if variant_idx is not None:
            name = resolved_func or resolved_sig.split("(")[0].split()[-1]
            label_prefix = f"v{variant_idx}_{sanitize_label(name)}_"
        eff_reserve_x30 = _should_reserve_x30_for_c(clang_path, allow_local_calls, target, protos)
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
            go_sig=resolved_sig,
            march=march,
            clang_path=clang_path,
            objdump_path=objdump_path,
            c_func=resolved_func,
            slice_mode=slice_mode,
            label_prefix=label_prefix,
            allow_local_calls=allow_local_calls,
            allow_jump_tables=allow_jump_tables,
            target=target,
            elf_info=elf_info, slice_result=slice_result,
        )
        u["vectorize_remarks"] = vec_remarks
        u["no_vectorize"] = ("-fno-vectorize" in (extra_cflags or []))
        health = analyze_unit_health(u, c_src)
        health["health_warnings"].extend(narrow_cast_health_warnings(narrow, u["c_func"]))
        return u, health

    if opt_level != "auto":
        unit, health = run_one(opt_level)
        return opt_level, unit, health, None
    return _select_best_opt_level(run_one)


def _format_go_decls_file(
    header_comment: str,
    build_tags: str,
    pkg_name: str,
    go_sigs: List[str],
    abi_signatures=None,
) -> str:
    """生成配套的 `*_arm64.go` 声明文件内容：双构建标签、按需导入 unsafe，指针结果保留逃逸分析。"""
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
        # 读出的指针可能来自入参指向的槽。无逃逸承诺会让返回对象留在调用方的栈帧。
        abi = (abi_signatures or {}).get(s, s)
        results = _go_fields(abi)[2]
        if not any(typ.startswith("[]") for _, typ in results) and not any(
                kind == "ptr" for _, (kind, _), _, _ in _go_result_slots(results)):
            lines.append("//go:noescape")
        lines.append(s.strip())
        lines.append("")
    return "\n".join(lines)


def _assemble_transpile_asm(
    c_path: Path,
    clang_path: str,
    march: str,
    chosen_opt: str,
    build_tags: str,
    unit: Dict[str, Any],
) -> str:
    """拼装单文件模式生成 .s 的头部（生成器标记、双构建标签、textflag.h）与 rodata/TEXT 行。"""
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
    return "\n".join(out_lines)


def _build_transpile_result(
    unit: Dict[str, Any],
    health: Dict[str, Any],
    chosen_opt: str,
    march: str,
    asm_output: str,
    go_asm_verified: bool,
    opt_cmp: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    """汇总单文件转译的对外结果字段；asm 全文放在 `asm` 键，运行指标取自健康检查结果。"""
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
    """单文件转译主流程：解析原型、决定 x30 预留、按优化档编译下沉、补窄化告警并可选校验。"""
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
        check_c_proto=check_c_proto,
        allow_local_calls=allow_local_calls,
        allow_jump_tables=allow_jump_tables,
        target=target,
        mtune=mtune,
        align_loops=align_loops,
    )
    asm_output = _assemble_transpile_asm(c_path, clang_path, march, chosen_opt, build_tags, unit)
    go_asm_verified = False
    if go_bin:
        verify_go_asm(asm_output, go_bin)
        go_asm_verified = True
    return _build_transpile_result(unit, health, chosen_opt, march, asm_output, go_asm_verified, opt_cmp)


def _compile_export_all_asm(
    c_path: Path,
    protos: Dict[str, Dict[str, Any]],
    march: str,
    clang_path: str,
    extra_cflags: Optional[List[str]],
    chosen_opt: str,
    allow_local_calls: bool,
    allow_jump_tables: bool,
    target: Optional[str],
    mtune: str,
    align_loops: int,
) -> Tuple[str, bytes]:
    """编译 export-all 模式所需的汇编文本与目标文件；`-ffixed-x30` 编译失败时降级重试一次。"""
    reserve_x30 = _should_reserve_x30_for_c(clang_path, allow_local_calls, target, protos)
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
    return asm_text, o_bytes


def _lower_exported_functions(
    exported: List[Dict[str, Any]],
    asm_text: str,
    elf_info: Dict[str, Any],
    scope: str,
    march: str,
    clang_path: str,
    objdump_path: str,
    allow_local_calls: bool,
    allow_jump_tables: bool,
    target: Optional[str],
    c_src: str,
    narrow_scans: Dict[str, List[Dict[str, Any]]],
) -> Tuple[List[str], List[str], List[str], List[Dict[str, Any]]]:
    """逐个下沉导出函数并合并 rodata/TEXT 行；辅助块与 rodata 符号按发射集合去重。

    返回 (rodata_all, text_all, go_sigs, summaries)。
    """
    emitted_helpers: Set[str] = set()
    emitted_rodata_syms: Set[str] = set()
    rodata_all: List[str] = []
    text_all: List[str] = []
    go_sigs: List[str] = []
    summaries: List[Dict[str, Any]] = []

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
    return rodata_all, text_all, go_sigs, summaries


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
    """把单个 C 文件编译一次，并将全部非静态函数导出合并进一个 Plan 9 .s。"""
    chosen_opt = "O3" if opt_level == "auto" else opt_level
    flags = _build_clang_base_cmd(
        clang_path, march, chosen_opt, extra_cflags, allow_local_calls, allow_jump_tables,
        target, None, mtune, align_loops,
    )
    c_src = c_path.read_text(encoding="utf-8", errors="ignore")
    protos, narrow_scans = _inspect_c_source(c_path, flags, c_src)
    exported = [p for p in protos.values() if not p["is_static"]]
    if not exported:
        raise TranspileError(f"No non-static exported functions found in {c_path}")

    asm_text, o_bytes = _compile_export_all_asm(
        c_path=c_path,
        protos=protos,
        march=march,
        clang_path=clang_path,
        extra_cflags=extra_cflags,
        chosen_opt=chosen_opt,
        allow_local_calls=allow_local_calls,
        allow_jump_tables=allow_jump_tables,
        target=target,
        mtune=mtune,
        align_loops=align_loops,
    )
    elf_info = parse_elf64_aarch64(o_bytes)

    scope = sanitize_label(c_path.stem)
    rodata_all, text_all, go_sigs, summaries = _lower_exported_functions(
        exported=exported,
        asm_text=asm_text,
        elf_info=elf_info,
        scope=scope,
        march=march,
        clang_path=clang_path,
        objdump_path=objdump_path,
        allow_local_calls=allow_local_calls,
        allow_jump_tables=allow_jump_tables,
        target=target,
        c_src=c_src,
        narrow_scans=narrow_scans,
    )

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
    """按 old->new 映射改写文本行中的 CALL 辅助符号；映射为空时原样返回。"""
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
    """对辅助块做符号归一化后的 SHA-256 指纹；含 rodata 符号引用的块返回 None（不可安全去重）。"""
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


def _variant_cflags(shared_cflags: List[str], v: Dict[str, Any]) -> List[str]:
    """合并共享编译参数与单个变体的 defines/cflags；no_vectorize 追加禁用自动向量化的开关。"""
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


def _variant_opt_level(v: Dict[str, Any], manifest: Dict[str, Any], cli_opt_level: str) -> str:
    """解析变体优化档位：变体字段优先，其次 manifest，再次 CLI，最后回退 auto。"""
    return v.get("opt_level") or manifest.get("opt_level") or cli_opt_level or "auto"


def _include_flags(directories, flags=()):
    """物化和批次编译共用头文件搜索顺序，归档回放不追加工具自带路径。"""
    includes = [f"-I{directory}" for directory in directories]
    default = _default_primitives_cflag()
    if default and default not in flags and default not in includes:
        includes.append(default)
    return includes


def verify_direct_inputs(spec, source_digest, dependencies):
    """只接受登记的适配 C 与项目无关的固定头；与原始路径无关，可用于隔离重建。"""
    expected = spec.get("headers")
    headers = [(Path(d["path"]).name, d.get("sha256")) for d in dependencies
               if d.get("kind") not in ("source", "system-header")]
    if (not isinstance(expected, dict) or (not expected and not spec.get("kernel"))
            or not source_digest or source_digest != spec.get("c_sha256")
            or len(headers) != len(expected) or dict(headers) != expected):
        raise ValueError(f"direct entry {spec.get('go_name')}: C source or registered header dependencies changed")


def _load_batch_manifest(
    manifest_path: Path,
    cli_include_dirs: Optional[List[Path]],
    cli_cflags: Optional[List[str]],
) -> Tuple[Dict[str, Any], Callable[[str], Path], List[str]]:
    """读取 batch manifest 并组装共享编译参数；返回 (manifest, 路径锚定函数, shared_cflags)。"""
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    base_dir = manifest_path.resolve().parent

    def res_path(p_str: str) -> Path:
        """把 manifest 内的相对路径锚定到 manifest 所在目录。"""
        p = Path(p_str)
        return p if p.is_absolute() else (base_dir / p).resolve()

    shared_cflags: List[str] = list(manifest.get("cflags") or []) + list(cli_cflags or [])
    directories = [res_path(inc) for inc in manifest.get("include_dirs") or []]
    shared_cflags.extend(_include_flags(directories + list(cli_include_dirs or []), shared_cflags))
    return manifest, res_path, shared_cflags


def _validate_batch_variants(
    variants: List[Dict[str, Any]],
    res_path: Callable[[str], Path],
    shared_cflags: List[str],
    manifest: Dict[str, Any],
    cli_opt_level: str,
    default_local_calls: bool,
    default_jump_tables: bool,
) -> None:
    """预检 batch 变体清单：编译指纹完全相同的变体禁止重复（可用 allow_duplicate 显式放行）。"""
    seen_fingerprints: Dict[Tuple[Any, ...], str] = {}
    for v in variants:
        c_path = res_path(v["input"])
        go_sig = v.get("go_sig") or ""
        march = v.get("march") or "armv8-a+sve"
        c_func = v.get("c_func")
        slice_mode = v.get("slice_mode", "ptr-len")
        _require_slice_mode(slice_mode)
        v_opt = _variant_opt_level(v, manifest, cli_opt_level)
        v_local = v.get("allow_local_calls", default_local_calls)
        v_jt = v.get("allow_jump_tables", default_jump_tables)
        vcflags = _variant_cflags(shared_cflags, v)
        fp_key = (str(c_path), c_func or "", march, v_opt, tuple(sorted(vcflags)), slice_mode, bool(v_local), bool(v_jt))
        desc_sig = go_sig or (c_func or c_path.name)
        if fp_key in seen_fingerprints and not v.get("allow_duplicate"):
            raise TranspileError(
                f"Duplicate identical variant in batch manifest ({desc_sig} duplicates {seen_fingerprints[fp_key]}); "
                "share a single .s symbol from Go wrappers to avoid I-cache bloat, or set allow_duplicate: true"
            )
        seen_fingerprints.setdefault(fp_key, desc_sig)


def _lower_batch_variant(
    idx: int,
    v: Dict[str, Any],
    c_path: Path,
    manifest: Dict[str, Any],
    cli_opt_level: str,
    shared_cflags: List[str],
    default_local_calls: bool,
    default_jump_tables: bool,
    default_check_proto: bool,
    v_target: Optional[str],
    clang_path: str,
    objdump_path: str,
    mtune: str,
    align_loops: int,
) -> Tuple[Dict[str, Any], Dict[str, Any], str, Optional[Dict[str, Any]], str]:
    """按该变体的源文件和编译选项完成一次转译。"""
    march = v.get("march") or "armv8-a+sve"
    c_func = v.get("c_func")
    slice_mode = v.get("slice_mode", "ptr-len")
    v_opt = _variant_opt_level(v, manifest, cli_opt_level)
    v_local = bool(v.get("allow_local_calls", default_local_calls))
    v_jt = bool(v.get("allow_jump_tables", default_jump_tables))
    v_check_proto = bool(v.get("check_c_proto", default_check_proto))
    vcflags = _variant_cflags(shared_cflags, v)
    if "direct_entry" in v:
        cmd = _build_clang_base_cmd(clang_path, march, "O3", vcflags, target=v_target,
                                    mtune=mtune, align_loops=align_loops)
        with tempfile.TemporaryDirectory(prefix="direct-headers-") as tmp:
            deps = _collect_dependencies(cmd, c_path, Path(tmp))
        try:
            verify_direct_inputs(v["direct_entry"], _sha256_file(c_path), deps)
        except ValueError as exc:
            raise TranspileError(str(exc)) from exc

    chosen_opt, unit, health, opt_cmp = _compile_and_lower_with_opt(
        c_path=c_path,
        go_sig=v.get("go_sig"),
        march=march,
        clang_path=clang_path,
        objdump_path=objdump_path,
        c_func=c_func,
        slice_mode=slice_mode,
        extra_cflags=vcflags,
        opt_level=v_opt,
        check_c_proto=v_check_proto,
        variant_idx=idx,
        slice_result=((v.get("direct_entry") or {}).get("origin") or {}).get("slice_result"),
        allow_local_calls=v_local,
        allow_jump_tables=v_jt,
        target=v_target,
        mtune=mtune,
        align_loops=align_loops,
    )
    return unit, health, chosen_opt, opt_cmp, march


def _dedupe_batch_helpers(
    unit: Dict[str, Any],
    emitted_helpers_by_fp: Dict[str, str],
) -> Tuple[List[str], int]:
    """按指纹去重跨变体重复的本地辅助块，并把被去重符号的 CALL 改写到入口行。

    返回 (该变体应并入合并文本的行, 去重掉的辅助块数)；emitted_helpers_by_fp 就地更新。
    """
    hblocks = unit.get("helper_blocks") or []
    if not hblocks:
        return list(unit["text_lines"]), 0

    sym_rewrites: Dict[str, str] = {}
    # 按可达 BFS 顺序先处理被调者（靠后）再处理调用者，保证 CALL 改写链完整。
    kept_rev: List[List[str]] = []
    deduped = 0
    for hb in reversed(hblocks):
        hlines = _apply_helper_sym_rewrites(hb["lines"], sym_rewrites)
        fp = _fingerprint_helper_block(hb["sym"], hb["label_prefix"], hlines)
        if fp is not None and fp in emitted_helpers_by_fp:
            sym_rewrites[hb["sym"]] = emitted_helpers_by_fp[fp]
            deduped += 1
        else:
            if fp is not None:
                emitted_helpers_by_fp[fp] = hb["sym"]
            kept_rev.append(hlines)
    kept_helper_lines: List[str] = []
    for hlines in reversed(kept_rev):
        kept_helper_lines.extend(hlines)
    entry_lines = _apply_helper_sym_rewrites(unit["entry_text_lines"], sym_rewrites)
    return entry_lines + kept_helper_lines, deduped


def _build_batch_variant_summary(
    unit: Dict[str, Any],
    health: Dict[str, Any],
    chosen_opt: str,
    march: str,
    opt_cmp: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    """把单个 batch 变体的下沉结果、健康指标与窄化告警打包为汇总条目。"""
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
        "health_warnings": health["health_warnings"],
    }
    if health.get("vectorize_remarks"):
        v_summary["vectorize_remarks"] = health["vectorize_remarks"]
    if opt_cmp is not None:
        v_summary["opt_comparison"] = opt_cmp
    return v_summary


def _emit_batch_output(
    manifest_path: Path,
    clang_path: str,
    variant_count: int,
    build_tags: str,
    rodata_all: List[str],
    text_all: List[str],
    output_s: Path,
    output_go: Optional[Path],
    pkg_name: Optional[str],
    go_decls: List[str],
    go_bin: Optional[str],
    abi_signatures=None,
) -> bool:
    """拼装 batch 头部、可选预校验后落盘 .s 与 .go 声明；返回是否已通过 `go tool asm` 校验。"""
    legacy_tags = to_legacy_build_tags(build_tags)
    header: List[str] = [
        f"// Code generated by c2plan9.py (batch) from {manifest_path.name}; DO NOT EDIT.",
        f"// Clang: {clang_path} | variants={variant_count}",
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
        go_src = _format_go_decls_file("Code generated by c2plan9.py (batch); DO NOT EDIT.", build_tags, pkg_name, go_decls, abi_signatures)
        output_go.parent.mkdir(parents=True, exist_ok=True)
        output_go.write_text(go_src, encoding="utf-8")
    return go_asm_verified


def slice_origins(manifest):
    """按实际签名逐个核对会从原参数写回切片的入口。"""
    origins = {}
    for variant in manifest.get("variants") or []:
        spec = variant.get("direct_entry") or {}
        origin = spec.get("origin") or {}
        if not isinstance(origin, dict):
            raise TranspileError("invalid direct entry origin")
        if "slice_result" not in origin:
            continue
        if not isinstance(variant.get("go_sig"), str):
            raise TranspileError("missing slice result declaration")
        name = parse_variant_signature(variant)["go_name"]
        if (not spec.get("kernel") or "word_view" in origin or "forwarders" in variant
                or not origin["slice_result"] or origin.get("symbol") != name
                or spec.get("go_name") != name or name in origins):
            raise TranspileError(f"invalid slice prefix origin for {name}")
        origins[name] = [origin]
    return origins


def _verify_direct_origins(manifest, linkage, output_go, origins, replay, field, label):
    """来源必须双向一致。导出后仅能以归档内的原声明重建汇编。"""
    if linkage and linkage.get("plan_digest"):
        sources = linkage.get("entry_sources", {})
        if (not isinstance(sources, dict)
                or any(not isinstance(values, list) or not all(isinstance(item, dict) for item in values)
                       for values in sources.values())):
            raise TranspileError("invalid entry_sources in materialize records")
        expected = {name: values for name, values in sources.items()
                    if any(field in origin for origin in values)}
        if replay in manifest or origins != expected:
            raise TranspileError(f"{label} origin changed after materialize")
    elif origins or replay in manifest:
        if (not origins or os.environ.get("C2PLAN9_NO_DEFAULT_INCLUDES") != "1"
                or output_go or manifest.get(replay) != origins):
            raise TranspileError(f"{label} requires materialize records or an exported assembly replay")


def _check_slice_results(manifest, linkage, output_go):
    _verify_direct_origins(manifest, linkage, output_go, slice_origins(manifest),
                           "slice_replay", "slice_result", "slice result")


def _batch_word_signatures(manifest, linkage, package, output_go):
    """只在物化直调或已导出批次中使用布局证据，保留原始声明与记录。"""
    signatures, origins = {}, {}
    for variant in manifest["variants"]:
        entry = variant.get("direct_entry") or {}
        origin = entry.get("origin") or {}
        if "word_view" not in origin:
            continue
        view = origin["word_view"]
        sig = variant["go_sig"].strip()
        name, _, _ = _go_fields(sig)
        if (not isinstance(view, dict) or view.get("package") != package or name in origins
                or not entry.get("kernel") or "forwarders" in variant
                or entry.get("go_name") != name or origin.get("symbol") != name):
            raise TranspileError(f"invalid unsigned word entry for {name}")
        signatures[sig] = variant_abi_signature(variant)
        origins[name] = [origin]
    _verify_direct_origins(manifest, linkage, output_go, origins,
                           "word_replay", "word_view", "unsigned word ABI")
    return signatures


def _emit_batch_forwarders(manifest, linkage, summaries, text_all, go_decls):
    """一个编译主体可有独立的 ABI0 跳转和取址入口，不重复编译或重复计入 C 性能指标。"""
    if not any("forwarders" in v for v in manifest["variants"]):
        return []
    import plan9_plan

    template = manifest.get("forward_template")
    try:
        if linkage and linkage.get("plan_digest"):
            if "forward_replay" in manifest or template != plan9_plan.forward_templates(manifest["variants"]):
                raise TranspileError("forwarder template changed after materialize")
            sources = linkage["entry_sources"]
            linkage["forward_template_sha256"] = plan9_plan.forward_template_sha256(template)
        else:
            # 归档只含重建证据，不签发原任务的计划摘要。独立批次不能自报来源。
            replay = manifest.get("forward_replay")
            if (os.environ.get("C2PLAN9_NO_DEFAULT_INCLUDES") != "1" or not replay
                    or plan9_plan.forward_snapshot(manifest, replay) != replay):
                raise TranspileError("forwarders require verified materialize records or an exported replay batch")
            sources = replay["entry_sources"]
        rows = plan9_plan.forward_entries(manifest["variants"], sources)
    except (AttributeError, KeyError, OSError, TypeError, ValueError) as exc:
        raise TranspileError(f"invalid forwarder evidence: {exc}") from exc

    compiled = {s["go_name"]: s for s in summaries}
    for row in rows:
        kind = "address" if "address_of" in row else "jump"
        body = compiled[row.get("address_of") or row["forward_to"]]
        source = template[kind] if isinstance(template, dict) else template
        text = source.replace("{{FUNCTION}}", row["go_name"]).replace("{{TARGET}}", body["go_name"])
        text_all.extend(text.replace("{{ARGSIZE}}", str(body["argsize"])).split("\n"))
        go_decls.append(row["go_sig"])
        # 取同包符号地址的 MOVD 展开为 ADRP、ADD，另有返回槽写与 RET。
        row.update(word_count=4 if kind == "address" else 1, march=body["march"], opt_level=body["opt_level"], target_triple=body["target_triple"])
    return rows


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
    """把 manifest 里的多个 C/宏变体编译并合并为一个 `*_arm64.s` 与可选的 `*_arm64.go` 声明。"""
    # 编译之前先核对这份清单与它的物化记录：输入被替换、被改动或资产库变了，都不能继续编译。
    linkage = _verified_batch_linkage(manifest_path)
    manifest, res_path, shared_cflags = _load_batch_manifest(manifest_path, cli_include_dirs, cli_cflags)
    if "slice_mode" in manifest:
        raise TranspileError("Set slice_mode on individual batch variants")

    build_tags = manifest.get("build_tags") or "arm64 && !noasmtest"
    pkg_name = cli_package or manifest.get("package")
    output_s = cli_output or (res_path(manifest["output_s"]) if manifest.get("output_s") else None)
    output_go = cli_emit_go or (res_path(manifest["output_go"]) if manifest.get("output_go") else None)
    if not output_s:
        raise TranspileError("Batch manifest must set `output_s` or pass --output")

    variants = manifest.get("variants") or []
    if not variants:
        raise TranspileError("Batch manifest `variants` must be a non-empty array")

    default_local_calls = manifest.get("allow_local_calls", True) if cli_allow_local_calls is None else cli_allow_local_calls
    default_jump_tables = manifest.get("allow_jump_tables", False) if cli_allow_jump_tables is None else cli_allow_jump_tables
    default_check_proto = manifest.get("check_c_proto", True) if cli_check_c_proto is None else cli_check_c_proto
    default_target = cli_target if cli_target is not None else manifest.get("target")

    if cli_cflags and any("direct_entry" in v for v in variants):
        raise TranspileError("direct entry: additional compiler flags may change the selected implementation")
    _validate_batch_variants(
        variants, res_path, shared_cflags, manifest, cli_opt_level,
        default_local_calls, default_jump_tables,
    )

    rodata_all: List[str] = []
    text_all: List[str] = []
    go_decls: List[str] = []
    summaries: List[Dict[str, Any]] = []
    emitted_helpers_by_fp: Dict[str, str] = {}
    deduped_helpers = 0
    seen_go_names: Dict[str, int] = {}

    _check_slice_results(manifest, linkage, output_go)
    abi_signatures = _batch_word_signatures(manifest, linkage, pkg_name, output_go)
    for idx, v in enumerate(variants):
        c_path = res_path(v["input"])
        signature = (v.get("go_sig") or "").strip()
        if signature in abi_signatures:
            v = {**v, "go_sig": abi_signatures[signature]}
        v_target = v.get("target", default_target)
        trace_start = len(_BUILD_TRACE) if _BUILD_TRACE is not None else 0
        unit, health, chosen_opt, opt_cmp, march = _lower_batch_variant(
            idx, v, c_path, manifest, cli_opt_level, shared_cflags,
            default_local_calls, default_jump_tables, default_check_proto, v_target,
            clang_path, objdump_path, cli_mtune, cli_align_loops,
        )
        # 同名 TEXT/GLOBL 只会在用户 `go build` 时才炸（--go 校验是可选的），这里提前硬失败。
        go_name = unit["go_name"]
        if go_name in seen_go_names:
            raise TranspileError(
                f"Batch manifest has duplicate Go symbol {go_name!r} (variants {seen_go_names[go_name]} and {idx}); "
                "give each variant a distinct go_sig so the combined .s does not redeclare TEXT/GLOBL"
            )
        seen_go_names[go_name] = idx
        if _BUILD_TRACE is not None:
            # 同一个 C 源可生成多个入口。auto 的各档尝试和回退重试都归到已核对的唯一 Go 符号。
            for item in _BUILD_TRACE[trace_start:]:
                item["go_name"] = go_name
        rodata_all.extend(unit["rodata_lines"])
        text_lines, deduped = _dedupe_batch_helpers(unit, emitted_helpers_by_fp)
        text_all.extend(text_lines)
        deduped_helpers += deduped
        declaration = signature if signature in abi_signatures else unit["signature"]
        go_decls.append(declaration)
        summaries.append({
            **_build_batch_variant_summary(unit, health, chosen_opt, march, opt_cmp),
            "slice_mode": v.get("slice_mode", "ptr-len"),
            "go_sig": declaration, "c_source": str(c_path), "target_triple": _target_triple(v_target),
        })

    forwarders = _emit_batch_forwarders(manifest, linkage, summaries, text_all, go_decls)
    go_asm_verified = _emit_batch_output(
        manifest_path=manifest_path,
        clang_path=clang_path,
        variant_count=len(variants),
        build_tags=build_tags,
        rodata_all=rodata_all,
        text_all=text_all,
        output_s=output_s,
        output_go=output_go,
        pkg_name=pkg_name,
        go_decls=go_decls,
        abi_signatures=abi_signatures,
        go_bin=go_bin,
    )

    res = {
        "mode": "batch",
        "output": str(output_s),
        "output_go": str(output_go) if output_go else None,
        "build_tags": build_tags,
        "linkage": linkage,
        "variant_count": len(variants),
        "deduped_helpers": deduped_helpers,
        "total_words": sum(s["word_count"] for s in summaries) + sum(r["word_count"] for r in forwarders),
        "go_asm_verified": go_asm_verified,
        "variants": summaries,
    }
    if forwarders:
        # 转发入口记录仅在存在时输出；原有 variants 数与 C 指标不变。
        res["forwarders"] = forwarders
    return res


def _build_parser() -> argparse.ArgumentParser:
    """注册 c2plan9 的全部命令行参数；描述文本取模块 docstring。"""
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--batch", type=Path, help="Batch manifest JSON to compile & merge multiple variants")
    ap.add_argument("--input", type=Path, help="Input freestanding C file (single-variant / --export-all mode)")
    ap.add_argument("--output", type=Path, help="Output Go Plan 9 *_arm64.s file")
    ap.add_argument("--go-sig", help='Go function signature, e.g. "func SumU64(a []uint64) uint64" (optional when derivable from C)')
    ap.add_argument("--c-func", help="C function name (optional when C file defines one exported function)")
    ap.add_argument("--export-all", action="store_true", help="Export all non-static C functions from --input into one *_arm64.s")
    ap.add_argument("--march", default="armv8-a+sve", help="Clang -march value (default: armv8-a+sve)")
    ap.add_argument("--opt-level", choices=list(VALID_OPT_LEVELS), default="auto", help="Clang optimization level (default: auto; tries O2/Os only on CODE_BLOAT/REG_SPILL)")
    ap.add_argument("--slice-mode", choices=list(C_SLICE_MODES), default="ptr-len",
                    help="C arguments per slice in single-file mode. Set slice_mode per variant for batches.")

    ap.add_argument("--build-tags", default="arm64 && !noasmtest")
    ap.add_argument("--clang", help="Explicit clang executable path")
    ap.add_argument("--objdump", help="Explicit objdump/llvm-objdump path")
    ap.add_argument("--go", dest="go_bin", help="Verify generated .s with this Go binary's `go tool asm`")
    ap.add_argument("--target", help="Explicit Clang --target triple (auto-cross-compiles on non-aarch64 hosts)")
    ap.add_argument("-I", "--include-dir", action="append", type=Path, help="Header include directory (repeatable)")
    ap.add_argument("--cflag", action="append", help="Extra Clang compiler flag (repeatable; use --cflag=...)")
    ap.add_argument("--no-vectorize", action="store_true", help="Disable Clang auto-vectorization (true scalar tier)")
    ap.add_argument("--no-check-c-proto", action="store_true", help="Skip Clang AST Go/C signature consistency check (unavailable for two-result signatures, ptr-only or complex parameters)")
    ap.add_argument("--forbid-local-calls", action="store_true", help="Reject same-TU static helper BL calls")
    ap.add_argument("--allow-jump-tables", action="store_true", help="Allow Clang .LJTI jump tables via 4B branch trampolines")
    ap.add_argument("--mtune", default="auto", help="Clang -mtune target (default: auto -> tsv110 when supported, or pass 'none')")
    ap.add_argument("--align-loops", type=int, default=64, choices=[0, 16, 32, 64], help="Inner-loop alignment bytes (default: 64)")
    ap.add_argument("--emit-go-decl", type=Path, help="Optional: also emit matching *_arm64.go declaration file")
    ap.add_argument("--package", help="Go package name (required with --emit-go-decl)")
    ap.add_argument(
        "--build-record", type=Path,
        help="After a successful run, write a JSON build record here: entries, compile configuration, "
             "toolchain versions and every source/header actually read",
    )
    return ap


def _prepare_extra_cflags(args: argparse.Namespace) -> List[str]:
    """组装 CLI 附加编译参数：include 目录、内置原语头目录与可选的禁用向量化开关。"""
    extra_cflags = list(args.cflag or [])
    directories = list(args.include_dir or [])
    if not args.batch:
        directories.extend(d for d in _kernel_includes(args.input) if d not in directories)
    extra_cflags.extend(_include_flags(directories, extra_cflags))
    if args.no_vectorize:
        extra_cflags.extend(["-fno-vectorize", "-fno-slp-vectorize"])
    return extra_cflags


def _emit_transpile_outputs(
    asm_text: str,
    output: Path,
    go_decl_path: Optional[Path],
    package: Optional[str],
    build_tags: str,
    header_comment: str,
    go_sigs: List[str],
) -> None:
    """落盘生成的 .s 与可选的 Go 声明文件；--emit-go-decl 必须与 --package 同时给出。"""
    if go_decl_path is not None and not package:
        raise TranspileError("--package is required with --emit-go-decl")
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(asm_text, encoding="utf-8")
    if go_decl_path is not None:
        go_src = _format_go_decls_file(header_comment, build_tags, package, go_sigs)
        go_decl_path.parent.mkdir(parents=True, exist_ok=True)
        go_decl_path.write_text(go_src, encoding="utf-8")


def main() -> int:
    """CLI 入口：定位工具链并分发 batch/export-all/单文件三条路径；可诊断错误写 stderr 并返回 1。"""
    global _BUILD_TRACE
    args = _build_parser().parse_args()

    try:
        if args.go_sig and (args.batch or args.export_all):
            raise TranspileError("--go-sig cannot be combined with --batch or --export-all")
        # 在调用 Clang 之前先拒绝缺 --package 的 --emit-go-decl，避免编译完才发现参数不完整。
        if args.emit_go_decl and not args.package and not args.batch:
            raise TranspileError("--package is required with --emit-go-decl")
        clang_path = find_executable(args.clang, DEFAULT_CLANG_CANDIDATES, ("clang",))
        objdump_path = find_executable(args.objdump, DEFAULT_OBJDUMP_CANDIDATES, ("objdump",))
        extra_cflags = _prepare_extra_cflags(args)

        allow_local_calls = not args.forbid_local_calls
        allow_jump_tables = bool(args.allow_jump_tables)
        check_c_proto = not args.no_check_c_proto
        if args.build_record:
            _BUILD_TRACE = []
        publish = lambda result, mode, entries: _publish_build_record(  # noqa: E731
            args.build_record, args, result, mode, entries, clang_path, objdump_path
        ) if args.build_record else None
        batch_entries = lambda result: [  # noqa: E731
            {key: item.get(key) for key in (
                "go_name", "go_sig", "c_func", "c_source", "march", "opt_level", "target_triple", "local_helpers", "word_count", "slice_mode",
            )}
            for item in result.get("variants") or []
        ] + list(result.get("forwarders") or [])

        if args.batch:
            if args.slice_mode != "ptr-len":
                raise TranspileError("Set slice_mode on individual batch variants")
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
            publish(res, "batch", batch_entries(res))
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0

        if args.export_all:
            if not args.input or not args.output:
                raise TranspileError("--export-all requires --input and --output")
            if args.slice_mode == "ptr-only":
                raise TranspileError(
                    "slice_mode 'ptr-only' requires an explicit Go signature; --export-all "
                    "derives signatures from C prototypes and would silently ignore it"
                )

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
            _emit_transpile_outputs(
                res["asm"], args.output, args.emit_go_decl, args.package, args.build_tags,
                f"Code generated by c2plan9.py (export-all) from {args.input.name}; DO NOT EDIT.",
                res["go_sigs"],
            )
            summary = {k: v for k, v in res.items() if k != "asm"}
            summary["output"] = str(args.output)
            publish({**res, "output": str(args.output)}, "export-all", [
                {
                    "go_name": item.get("go_name"), "go_sig": item.get("go_sig") or item.get("signature"),
                    "c_func": item.get("c_func"), "c_source": str(args.input), "march": args.march,
                    "opt_level": res["opt_level"], "target_triple": _target_triple(args.target),
                    "local_helpers": item.get("local_helpers"),
                    "word_count": item.get("word_count"),
                }
                for item in res.get("functions") or []
            ])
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
        _emit_transpile_outputs(
            res["asm"], args.output, args.emit_go_decl, args.package, args.build_tags,
            "Code generated by c2plan9.py; DO NOT EDIT.",
            [res["go_sig"]],
        )
        summary = {k: v for k, v in res.items() if k != "asm"}
        summary["output"] = str(args.output)
        summary["slice_mode"] = args.slice_mode
        publish({**res, "output": str(args.output)}, "single", [{
            "go_name": res["go_name"], "go_sig": res["go_sig"], "c_func": res["c_func"], "c_source": str(args.input),
            "march": res["march"], "opt_level": res["opt_level"], "target_triple": _target_triple(args.target),
            "local_helpers": res.get("local_helpers"),
            "word_count": res["word_count"], "slice_mode": args.slice_mode,
        }])
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0
    except (TranspileError, OSError, ValueError, struct.error, subprocess.TimeoutExpired) as exc:
        sys.stderr.write(f"c2plan9: ERROR: {exc}\n")
        return 1
    finally:
        _BUILD_TRACE = None


if __name__ == "__main__":
    raise SystemExit(main())
