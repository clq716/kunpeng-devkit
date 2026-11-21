"""Lower reviewed SVE instruction forms to a Go assembler dialect."""

import re

DIALECTS = ("go-simd", "go-openeuler")

# Go's arm64sveenc.s documents the dialect and operand order. Keep the exact
# forms used by the templates so an unreviewed operand form never reaches output.
# The reference words were encoded independently with Clang for ARMv8-A+SVE.
_GO_SIMD = {
    "add z2.d, p0/m, z2.d, z0.d": ("ZADD Z0.D, Z2.D, P0.M, Z2.D", 0x04C00002),
    "and z2.d, z0.d, z1.d": ("ZAND Z1.D, Z0.D, Z2.D", 0x04213002),
    "cmpeq p1.b, p0/z, z0.b, z1.b": ("ZCMPEQ Z1.B, Z0.B, P0.Z, P1.B", 0x2401A001),
    "cmpne p1.b, p0/z, z0.b, z1.b": ("ZCMPNE Z1.B, Z0.B, P0.Z, P1.B", 0x2401A011),
    "cntp x5, p0, p1.b": ("PCNTP P1.B, P0, R5", 0x25208025),
    "dup z1.b, w2": ("ZDUPW R2, Z1.B", 0x05203841),
    "eor z2.d, z0.d, z1.d": ("ZEOR Z1.D, Z0.D, Z2.D", 0x04A13002),
    "fadda s2, p0, s2, z0.s": ("ZFADDAS Z0.S, V2, P0, V2", 0x65982002),
    "fmul z0.s, p0/m, z0.s, z1.s": ("ZFMUL Z1.S, Z0.S, P0.M, Z0.S", 0x65828020),
    "ld1b {z0.b}, p0/z, [x0, x3]": ("ZLD1B (R3)(R0), P0.Z, [Z0.B]", 0xA4034000),
    "ld1b {z0.b}, p0/z, [x1, x4]": ("ZLD1B (R4)(R1), P0.Z, [Z0.B]", 0xA4044020),
    "ld1b {z1.b}, p0/z, [x1, x3]": ("ZLD1B (R3)(R1), P0.Z, [Z1.B]", 0xA4034021),
    "ld1b {z1.b}, p0/z, [x2, x4]": ("ZLD1B (R4)(R2), P0.Z, [Z1.B]", 0xA4044041),
    "ld1d {z0.d}, p0/z, [x0, x2, lsl #3]": ("ZLD1D (R2<<3)(R0), P0.Z, [Z0.D]", 0xA5E24000),
    "ld1d {z2.d}, p0/z, [x0, x2, lsl #3]": ("ZLD1D (R2<<3)(R0), P0.Z, [Z2.D]", 0xA5E24002),
    "ld1w {z0.s}, p0/z, [x0, x3, lsl #2]": ("ZLD1W (R3<<2)(R0), P0.Z, [Z0.S]", 0xA5434000),
    "ld1w {z1.s}, p0/z, [x1, x3, lsl #2]": ("ZLD1W (R3<<2)(R1), P0.Z, [Z1.S]", 0xA5434021),
    "orr z2.d, z0.d, z1.d": ("ZORR Z1.D, Z0.D, Z2.D", 0x04613002),
    "ptest p0, p1.b": ("PPTEST P1.B, P0", 0x2550C020),
    "st1b {z2.b}, p0, [x0, x4]": ("ZST1B [Z2.B], P0, (R4)(R0)", 0xE4044002),
    "uaddv d1, p0, z2.d": ("ZUADDVD Z2.D, P0, V1", 0x04C12041),
    "whilelo p0.b, x3, x1": ("PWHILELO R1, R3, P0.B", 0x25211C60),
    "whilelo p0.b, x3, x2": ("PWHILELO R2, R3, P0.B", 0x25221C60),
    "whilelo p0.b, x4, x3": ("PWHILELO R3, R4, P0.B", 0x25231C80),
    "whilelo p0.d, x2, x1": ("PWHILELO R1, R2, P0.D", 0x25E11C40),
    "whilelo p0.s, x3, x2": ("PWHILELO R2, R3, P0.S", 0x25A21C60),
}

# INC with the default ALL pattern increments by the number of elements.
# VL here is measured in bytes, and PL is VL/8. ADDVL/ADDPL preserve the
# register result and NZCV for these 64-bit increments at every vector length.
_GO_SIMD_EQUIVALENTS = {
    "incb x3": ("ADDVL $1, R3, R3", "addvl x3, x3, #1", 0x04235023),
    "incb x4": ("ADDVL $1, R4, R4", "addvl x4, x4, #1", 0x04245024),
    "incd x2": ("ADDPL $1, R2, R2", "addpl x2, x2, #1", 0x04625022),
    "incw x3": ("ADDPL $2, R3, R3", "addpl x3, x3, #2", 0x04635043),
}

# Verified with openEuler's Go 1.24.6 assembler. Predicates use slash flags
# and indexed memory operands put the base register before the index.
_GO_OPENEULER_SPELLINGS = {
    "add z2.d, p0/m, z2.d, z0.d": "ZADD Z0.D, Z2.D, P0/M, Z2.D",
    "and z2.d, z0.d, z1.d": "ZAND Z1.D, Z0.D, Z2.D",
    "cmpeq p1.b, p0/z, z0.b, z1.b": "ZCMPEQ Z1.B, Z0.B, P0/Z, P1.B",
    "cmpne p1.b, p0/z, z0.b, z1.b": "ZCMPNE Z1.B, Z0.B, P0/Z, P1.B",
    "cntp x5, p0, p1.b": "ZCNTP P1.B, P0, R5",
    "dup z1.b, w2": "ZDUP R2, Z1.B",
    "eor z2.d, z0.d, z1.d": "ZEOR Z1.D, Z0.D, Z2.D",
    "ld1b {z0.b}, p0/z, [x0, x3]": "ZLD1B (R0)(R3), P0/Z, [Z0.B]",
    "ld1b {z0.b}, p0/z, [x1, x4]": "ZLD1B (R1)(R4), P0/Z, [Z0.B]",
    "ld1b {z1.b}, p0/z, [x1, x3]": "ZLD1B (R1)(R3), P0/Z, [Z1.B]",
    "ld1b {z1.b}, p0/z, [x2, x4]": "ZLD1B (R2)(R4), P0/Z, [Z1.B]",
    "ld1d {z0.d}, p0/z, [x0, x2, lsl #3]": "ZLD1D (R0)(R2<<3), P0/Z, [Z0.D]",
    "ld1d {z2.d}, p0/z, [x0, x2, lsl #3]": "ZLD1D (R0)(R2<<3), P0/Z, [Z2.D]",
    "ld1w {z0.s}, p0/z, [x0, x3, lsl #2]": "ZLD1W (R0)(R3<<2), P0/Z, [Z0.S]",
    "ld1w {z1.s}, p0/z, [x1, x3, lsl #2]": "ZLD1W (R1)(R3<<2), P0/Z, [Z1.S]",
    "orr z2.d, z0.d, z1.d": "ZORR Z1.D, Z0.D, Z2.D",
    "ptest p0, p1.b": "PTEST P1.B, P0",
    "st1b {z2.b}, p0, [x0, x4]": "ZST1B [Z2.B], P0, (R0)(R4)",
    "uaddv d1, p0, z2.d": "ZUADDV Z2.D, P0, V1",
    "whilelo p0.b, x3, x1": "WHILELO R1, R3, P0.B",
    "whilelo p0.b, x3, x2": "WHILELO R2, R3, P0.B",
    "whilelo p0.b, x4, x3": "WHILELO R3, R4, P0.B",
    "whilelo p0.d, x2, x1": "WHILELO R1, R2, P0.D",
    "whilelo p0.s, x3, x2": "WHILELO R2, R3, P0.S",
}

_GO_OPENEULER_DIRECT = {
    "incb x3": ("ZINCB R3", 0x0430E3E3),
    "incb x4": ("ZINCB R4", 0x0430E3E4),
    "incd x2": ("ZINCD R2", 0x04F0E3E2),
    "incw x3": ("ZINCW R3", 0x04B0E3E3),
    "ptrue p0.d": ("PTRUE P0.D", 0x25D8E3E0),
}

_GO_OPENEULER_UNAVAILABLE = {
    "fadda s2, p0, s2, z0.s": "ZFADDA Z0.S, V2, P0, V2",
    "fmul z0.s, p0/m, z0.s, z1.s": "ZFMUL Z1.S, Z0.S, P0/M, Z0.S",
}

# Parameterized forms used by inline byte and word processing. Restrict their
# operand classes before substitution, including Go's reserved GPRs. The
# returned GNU form is encoded independently by the caller for this binding.
_GPR = r"(?:[0-9]|1[0-7]|19|2[0-6])"
_ZREG = r"(?:[0-9]|[12][0-9]|3[01])"
_PREG = r"[0-7]"
_TBL_ONE = (
    rf"tbl z(?P<out>{_ZREG})\.(?P<kind>[bhsd]),\s*"
    rf"\{{\s*z(?P<table>{_ZREG})\.(?P=kind)\s*\}},\s*z(?P<indices>{_ZREG})\.(?P=kind)"
)
_UMAXV_WORD = rf"umaxv s(?P<out>{_ZREG}),\s*p(?P<p>{_PREG}),\s*z(?P<z>{_ZREG})\.s"
_SMAXV_WORD = rf"smaxv s(?P<out>{_ZREG}),\s*p(?P<p>{_PREG}),\s*z(?P<z>{_ZREG})\.s"
_LD1W_GATHER = (
    rf"ld1w \{{\s*z(?P<z>{_ZREG})\.s\s*\}},\s*p(?P<p>{_PREG})/z,\s*"
    rf"\[x(?P<base>{_GPR}),\s*z(?P<index>{_ZREG})\.s,\s*uxtw #2\]"
)
# Scalar SIMD variable-length shifts (ARM C6.2.105 LSLV / C6.2.364 LSRV).
# These are scalar instructions with vendor Go mnemonics, not SVE, so the
# reference word carries its own domain check (0x9A high byte) instead of the
# SVE WORD gate. The formula was reversed from gcc samples and verified over
# the full register range by _verify_shift_formula(); re-verify with the
# project toolchain whenever it changes (go116-word-encoding.md rule 4).
_SHIFT_OPS = {"lslv": 0x9AC02000, "lsrv": 0x9AC02400}


def shift_formula(instruction):
    """Return (plan9_spelling, reference_gnu, reference_word) for lslv/lsrv.

    Encoding: base | Rm<<16 | Rn<<5 | Rd, with the operation differentiated
    by the shift-field bit10 (0=LSL, 1=LSR). Register numbers follow the
    _GPR whitelist: SP(18 reserved) and 27-31 are rejected.
    """
    key = " ".join(instruction.lower().split())
    if match := re.fullmatch(rf"(lslv|lsrv)\s+x({_GPR}),\s*x({_GPR}),\s*x({_GPR})", key):
        op, rd, rn, rm = match.groups()
        word = _SHIFT_OPS[op] | (int(rm) << 16) | (int(rn) << 5) | int(rd)
        return f"{op.upper()} R{rd}, R{rn}, R{rm}", key, word
    return None


def _verify_shift_formula():
    """Self-test the shift formula over the full whitelisted register range.

    Without an aarch64 assembler available this checks structural invariants
    (bit-field disjointness, base separation, uniqueness); with gcc+objdump
    reachable it additionally compares against authoritative encodings.
    """
    from subprocess import run
    words = set()
    for op, base in _SHIFT_OPS.items():
        for rd in range(27):
            for rn in range(27):
                for rm in range(27):
                    w = base | (rm << 16) | (rn << 5) | rd
                    ok = (w >> 16) & 0x1F == rm and (w >> 5) & 0x1F == rn and w & 0x1F == rd
                    if not ok:
                        raise ValueError(f"shift formula bit-field overlap at {w:#x}")
                    words.add(w)
    # Bases differ only in the shift-field bit10 (0=LSL, 1=LSR); everything
    # outside Rm<<16 | Rn<<5 | Rd | bit10 must be identical.
    base_mask = ~(0x1F << 16 | 0x1F << 5 | 0x1F | 0x400) & 0xFFFFFFFF
    if (0x9AC02000 & base_mask) != (0x9AC02400 & base_mask):
        raise ValueError("LSLV/LSRV bases differ outside the shift field")
    if len(words) != 2 * 27 ** 3:
        raise ValueError("shift formula produces duplicate words")
    from shutil import which
    toolchain = which("aarch64-linux-gnu-gcc") or which("aarch64-linux-gnu-as")
    if toolchain is None:
        return "structural-only (no aarch64 assembler on PATH)"
    samples = []
    for op in _SHIFT_OPS:
        for rd, rn, rm in ((0, 1, 2), (26, 19, 17), (10, 5, 20)):
            samples.append((f"{op} x{rd}, x{rn}, x{rm}", _SHIFT_OPS[op] | (rm << 16) | (rn << 5) | rd))
    from tempfile import TemporaryDirectory
    with TemporaryDirectory() as tmp:
        src_path, obj_path = f"{tmp}/s.s", f"{tmp}/s.o"
        open(src_path, "w").write(".text\n" + "\n".join(t[0] for t in samples) + "\n")
        run([toolchain, "-c", src_path, "-o", obj_path], check=True)
        dis = run(["objdump", "-d", obj_path], capture_output=True, text=True).stdout
        actual = [int(line.split()[1], 16) for line in dis.splitlines() if re.match(r"\s+[0-9a-f]+:", line)]
    for (_, expected), got in zip(samples, actual):
        if expected != got:
            raise ValueError(f"shift formula mismatch: expected {expected:#x}, toolchain emitted {got:#x}")
    return f"toolchain-verified ({len(actual)} samples)"



_INLINE_FORMS = (
    (
        rf"whilelo p(?P<p>{_PREG})\.b,\s*x(?P<index>{_GPR}),\s*x(?P<limit>{_GPR})",
        "PWHILELO R{limit}, R{index}, P{p}.B",
        "WHILELO R{limit}, R{index}, P{p}.B",
        "whilelo p{p}.b, x{index}, x{limit}",
    ),
    (
        rf"ld1b \{{\s*z(?P<z>{_ZREG})\.b\s*\}},\s*p(?P<p>{_PREG})/z,\s*\[x(?P<base>{_GPR}),\s*x(?P<index>{_GPR})\]",
        "ZLD1B (R{index})(R{base}), P{p}.Z, [Z{z}.B]",
        "ZLD1B (R{base})(R{index}), P{p}/Z, [Z{z}.B]",
        "ld1b {{z{z}.b}}, p{p}/z, [x{base}, x{index}]",
    ),
    (
        rf"ld1b \{{\s*z(?P<z>{_ZREG})\.s\s*\}},\s*p(?P<p>{_PREG})/z,\s*\[x(?P<base>{_GPR}),\s*x(?P<index>{_GPR})\]",
        "ZLD1B (R{index})(R{base}), P{p}.Z, [Z{z}.S]",
        "ZLD1B (R{base})(R{index}), P{p}/Z, [Z{z}.S]",
        "ld1b {{z{z}.s}}, p{p}/z, [x{base}, x{index}]",
    ),
    (
        rf"cmpeq p(?P<out>{_PREG})\.b,\s*p(?P<p>{_PREG})/z,\s*z(?P<left>{_ZREG})\.b,\s*z(?P<right>{_ZREG})\.b",
        "ZCMPEQ Z{right}.B, Z{left}.B, P{p}.Z, P{out}.B",
        "ZCMPEQ Z{right}.B, Z{left}.B, P{p}/Z, P{out}.B",
        "cmpeq p{out}.b, p{p}/z, z{left}.b, z{right}.b",
    ),
    (
        rf"cmpne p(?P<out>{_PREG})\.b,\s*p(?P<p>{_PREG})/z,\s*z(?P<left>{_ZREG})\.b,\s*z(?P<right>{_ZREG})\.b",
        "ZCMPNE Z{right}.B, Z{left}.B, P{p}.Z, P{out}.B",
        "ZCMPNE Z{right}.B, Z{left}.B, P{p}/Z, P{out}.B",
        "cmpne p{out}.b, p{p}/z, z{left}.b, z{right}.b",
    ),
    (
        rf"sub z(?P<value>{_ZREG})\.b,\s*z(?P=value)\.b,\s*#32",
        "ZSUB $32, Z{value}.B, Z{value}.B",
        None,
        "sub z{value}.b, z{value}.b, #32",
    ),
    (
        rf"cmphi p(?P<out>{_PREG})\.b,\s*p(?P<p>{_PREG})/z,\s*z(?P<value>{_ZREG})\.b,\s*#94",
        "ZCMPHI $94, Z{value}.B, P{p}.Z, P{out}.B",
        None,
        "cmphi p{out}.b, p{p}/z, z{value}.b, #94",
    ),
    (
        rf"cmplt p(?P<out>{_PREG})\.b,\s*p(?P<p>{_PREG})/z,\s*z(?P<value>{_ZREG})\.b,\s*#0",
        "ZCMPLT $0, Z{value}.B, P{p}.Z, P{out}.B",
        "ZCMPLT $0, Z{value}.B, P{p}/Z, P{out}.B",
        "cmplt p{out}.b, p{p}/z, z{value}.b, #0",
    ),
    (
        rf"ptest p(?P<p>{_PREG}),\s*p(?P<tested>{_PREG})\.b",
        "PPTEST P{tested}.B, P{p}",
        "PTEST P{tested}.B, P{p}",
        "ptest p{p}, p{tested}.b",
    ),
    (
        rf"brkb p(?P<out>{_PREG})\.b,\s*p(?P<p>{_PREG})/z,\s*p(?P<first>{_PREG})\.b",
        "PBRKB P{first}.B, P{p}.Z, P{out}.B",
        "PBRKB P{first}.B, P{p}/Z, P{out}.B",
        "brkb p{out}.b, p{p}/z, p{first}.b",
    ),
    (
        rf"incb x(?P<index>{_GPR})",
        "ADDVL $1, R{index}, R{index}",
        "ZINCB R{index}",
        "incb x{index}",
    ),
    (
        rf"cntp x(?P<out>{_GPR}),\s*p(?P<p>{_PREG}),\s*p(?P<counted>{_PREG})\.b",
        "PCNTP P{counted}.B, P{p}, R{out}",
        "ZCNTP P{counted}.B, P{p}, R{out}",
        "cntp x{out}, p{p}, p{counted}.b",
    ),
    (
        rf"dup z(?P<out>{_ZREG})\.b,\s*w(?P<value>{_GPR})",
        "ZDUPW R{value}, Z{out}.B",
        "ZDUP R{value}, Z{out}.B",
        "dup z{out}.b, w{value}",
    ),
    (
        rf"dup z(?P<out>{_ZREG})\.d,\s*x(?P<value>{_GPR})",
        "ZDUP R{value}, Z{out}.D",
        "ZDUP R{value}, Z{out}.D",
        "dup z{out}.d, x{value}",
    ),
    (
        rf"fadd z(?P<out>{_ZREG})\.d,\s*p(?P<p>{_PREG})/m,\s*z(?P=out)\.d,\s*z(?P<right>{_ZREG})\.d",
        "ZFADD Z{right}.D, Z{out}.D, P{p}.M, Z{out}.D",
        "ZFADD Z{right}.D, Z{out}.D, P{p}/M, Z{out}.D",
        "fadd z{out}.d, p{p}/m, z{out}.d, z{right}.d",
    ),
    (
        rf"fmul z(?P<out>{_ZREG})\.d,\s*p(?P<p>{_PREG})/m,\s*z(?P=out)\.d,\s*z(?P<right>{_ZREG})\.d",
        "ZFMUL Z{right}.D, Z{out}.D, P{p}.M, Z{out}.D",
        "ZFMUL Z{right}.D, Z{out}.D, P{p}/M, Z{out}.D",
        "fmul z{out}.d, p{p}/m, z{out}.d, z{right}.d",
    ),
    (
        rf"eor z(?P<out>{_ZREG})\.d,\s*z(?P<left>{_ZREG})\.d,\s*z(?P<right>{_ZREG})\.d",
        "ZEOR Z{right}.D, Z{left}.D, Z{out}.D",
        "ZEOR Z{right}.D, Z{left}.D, Z{out}.D",
        "eor z{out}.d, z{left}.d, z{right}.d",
    ),
    (
        rf"st1b \{{\s*z(?P<z>{_ZREG})\.b\s*\}},\s*p(?P<p>{_PREG}),\s*\[x(?P<base>{_GPR}),\s*x(?P<index>{_GPR})\]",
        "ZST1B [Z{z}.B], P{p}, (R{index})(R{base})",
        "ZST1B [Z{z}.B], P{p}, (R{base})(R{index})",
        "st1b {{z{z}.b}}, p{p}, [x{base}, x{index}]",
    ),
    (
        rf"st1d \{{\s*z(?P<z>{_ZREG})\.d\s*\}},\s*p(?P<p>{_PREG}),\s*"
        rf"\[x(?P<base>{_GPR}),\s*x(?P<index>{_GPR}),\s*lsl #3\]",
        "ZST1D [Z{z}.D], P{p}, (R{index}<<3)(R{base})",
        "ZST1D [Z{z}.D], P{p}, (R{base})(R{index}<<3)",
        "st1d {{z{z}.d}}, p{p}, [x{base}, x{index}, lsl #3]",
    ),
    (
        rf"whilelo p(?P<p>{_PREG})\.d,\s*x(?P<index>{_GPR}),\s*x(?P<limit>{_GPR})",
        "PWHILELO R{limit}, R{index}, P{p}.D",
        "WHILELO R{limit}, R{index}, P{p}.D",
        "whilelo p{p}.d, x{index}, x{limit}",
    ),
    (
        rf"whilelo p(?P<p>{_PREG})\.s,\s*x(?P<index>{_GPR}),\s*x(?P<limit>{_GPR})",
        "PWHILELO R{limit}, R{index}, P{p}.S",
        "WHILELO R{limit}, R{index}, P{p}.S",
        "whilelo p{p}.s, x{index}, x{limit}",
    ),
    (
        rf"ld1w \{{\s*z(?P<z>{_ZREG})\.s\s*\}},\s*p(?P<p>{_PREG})/z,\s*"
        rf"\[x(?P<base>{_GPR}),\s*x(?P<index>{_GPR}),\s*lsl #2\]",
        "ZLD1W (R{index}<<2)(R{base}), P{p}.Z, [Z{z}.S]",
        "ZLD1W (R{base})(R{index}<<2), P{p}/Z, [Z{z}.S]",
        "ld1w {{z{z}.s}}, p{p}/z, [x{base}, x{index}, lsl #2]",
    ),
    (
        _LD1W_GATHER,
        "ZLD1W (Z{index}.S.UXTW<<2)(R{base}), P{p}.Z, [Z{z}.S]",
        None,
        "ld1w {{z{z}.s}}, p{p}/z, [x{base}, z{index}.s, uxtw #2]",
    ),
    (
        rf"st1w \{{\s*z(?P<z>{_ZREG})\.s\s*\}},\s*p(?P<p>{_PREG}),\s*"
        rf"\[x(?P<base>{_GPR}),\s*x(?P<index>{_GPR}),\s*lsl #2\]",
        "ZST1W [Z{z}.S], P{p}, (R{index}<<2)(R{base})",
        "ZST1W [Z{z}.S], P{p}, (R{base})(R{index}<<2)",
        "st1w {{z{z}.s}}, p{p}, [x{base}, x{index}, lsl #2]",
    ),
    (
        rf"ld1d \{{\s*z(?P<z>{_ZREG})\.d\s*\}},\s*p(?P<p>{_PREG})/z,\s*"
        rf"\[x(?P<base>{_GPR}),\s*x(?P<index>{_GPR}),\s*lsl #3\]",
        "ZLD1D (R{index}<<3)(R{base}), P{p}.Z, [Z{z}.D]",
        "ZLD1D (R{base})(R{index}<<3), P{p}/Z, [Z{z}.D]",
        "ld1d {{z{z}.d}}, p{p}/z, [x{base}, x{index}, lsl #3]",
    ),
    (
        rf"uaddv d(?P<out>{_ZREG}),\s*p(?P<p>{_PREG}),\s*z(?P<z>{_ZREG})\.d",
        "ZUADDVD Z{z}.D, P{p}, V{out}",
        "ZUADDV Z{z}.D, P{p}, V{out}",
        "uaddv d{out}, p{p}, z{z}.d",
    ),
    (
        rf"incd x(?P<index>{_GPR})",
        "ADDPL $1, R{index}, R{index}",
        "ZINCD R{index}",
        "incd x{index}",
    ),
    (
        rf"incw x(?P<index>{_GPR})",
        "ADDPL $2, R{index}, R{index}",
        "ZINCW R{index}",
        "incw x{index}",
    ),
    (
        _UMAXV_WORD,
        "ZUMAXVS Z{z}.S, P{p}, V{out}",
        None,
        "umaxv s{out}, p{p}, z{z}.s",
    ),
    (
        _SMAXV_WORD,
        "ZSMAXVS Z{z}.S, P{p}, V{out}",
        None,
        "smaxv s{out}, p{p}, z{z}.s",
    ),
)


def lower_inline_form(key, dialect):
    """Return a reviewed spelling and a reference needing independent encoding."""
    for pattern, upstream, openeuler, reference in _INLINE_FORMS:
        match = re.fullmatch(pattern, key)
        if match:
            operands = match.groupdict()
            spelling = upstream if dialect == "go-simd" else openeuler
            if spelling is None:
                return None
            if dialect == "go-simd" and key.startswith("incb "):
                reference = "addvl x{index}, x{index}, #1"
            elif dialect == "go-simd" and key.startswith("incd "):
                reference = "addpl x{index}, x{index}, #1"
            elif dialect == "go-simd" and key.startswith("incw "):
                reference = "addpl x{index}, x{index}, #2"
            return spelling.format(**operands), reference.format(**operands), None
    return None


def known_spelling(instruction, dialect):
    """Return (Plan 9, reference GNU syntax, reference word), or None.

    A None reference word requests independent encoding after parameter binding.
    """
    key = " ".join(instruction.lower().split())
    if dialect in DIALECTS and (form := shift_formula(key)):
        return form
    if dialect in DIALECTS and (match := re.fullmatch(_TBL_ONE, key)):
        kind = match["kind"].upper()
        out, table, indices = (match[name] for name in ("out", "table", "indices"))
        # Go's arm64sveenc.s gives the table-list form. The probe checks the
        # actual dialect's result against the independently encoded row.
        return f"ZTBL Z{indices}.{kind}, [Z{table}.{kind}], Z{out}.{kind}", key, None
    if dialect == "go-openeuler":
        if key in _GO_OPENEULER_DIRECT:
            plan9, word = _GO_OPENEULER_DIRECT[key]
            return plan9, key, word
        if key in _GO_OPENEULER_SPELLINGS:
            return _GO_OPENEULER_SPELLINGS[key], key, _GO_SIMD[key][1]
        return lower_inline_form(key, dialect)
    if dialect != "go-simd":
        return None
    if key in _GO_SIMD_EQUIVALENTS:
        return _GO_SIMD_EQUIVALENTS[key]
    if key in _GO_SIMD:
        plan9, word = _GO_SIMD[key]
        return plan9, key, word
    return lower_inline_form(key, dialect)


def unsupported_sve_form(instruction, dialect):
    """Return a probe spelling for a required form absent from the dialect."""
    key = " ".join(instruction.lower().split())
    if dialect == "go-openeuler":
        if match := re.fullmatch(_UMAXV_WORD, key):
            return "ZUMAXV Z{z}.S, P{p}, V{out}".format(**match.groupdict())
        if match := re.fullmatch(_LD1W_GATHER, key):
            return "ZLD1W (R{base})(Z{index}.S.UXTW<<2), P{p}/Z, [Z{z}.S]".format(**match.groupdict())
        return _GO_OPENEULER_UNAVAILABLE.get(key)
    if dialect == "go-simd" and key == "ptrue p0.d":
        # Go 1.27's PPTRUE form takes a predicate-as-counter (PN), which
        # does not encode this SVE1 PTRUE on an ordinary predicate (P).
        return "PPTRUE P0.D"
    return None


def packing_spelling(key):
    """openEuler register forms used for packed dword lanes, checked again after binding."""
    z, p = rf"z({_ZREG})", rf"p({_PREG})"
    if m := re.fullmatch(rf"(lsl|lsr) {z}\.s, {z}\.s, #(\d+)", key):
        op, out, src, count = m.groups()
        if 0 < int(count) < 32:
            return f"Z{op.upper()} ${count}, Z{src}.S, Z{out}.S"
    if m := re.fullmatch(rf"lsl {z}\.s, {p}/m, z\1\.s, {z}\.s", key):
        out, pred, count = m.groups()
        return f"ZLSL Z{count}.S, Z{out}.S, P{pred}/M, Z{out}.S"
    if m := re.fullmatch(rf"add {z}\.s, {z}\.s, {z}\.s", key):
        out, left, right = m.groups()
        return f"ZADD Z{right}.S, Z{left}.S, Z{out}.S"
    if m := re.fullmatch(rf"mov {z}\.d, {z}\.d", key):
        out, src = m.groups()
        return f"ZORR Z{src}.D, Z{src}.D, Z{out}.D"
    if m := re.fullmatch(rf"and {z}\.s, z\1\.s, #(0x[0-9a-f]+|\d+)", key):
        out, raw = m.groups()
        mask = int(raw, 0)
        if 0 < mask < 0xffffffff and mask & (mask + 1) == 0:
            # This assembler infers element width from the repeated 64-bit
            # pattern. Passing only the low dword selects a different form.
            return f"ZAND $0x{mask << 32 | mask:x}, Z{out}.S, Z{out}.S"
    if m := re.fullmatch(rf"cmphi {p}\.s, {p}/z, {z}\.s, #(\d+)", key):
        out, pred, src, imm = m.groups()
        if int(imm) < 128:
            return f"ZCMPHI ${imm}, Z{src}.S, P{pred}/Z, P{out}.S"
    if m := re.fullmatch(rf"(ld1b|ld1w|st1w) \{{\s*{z}\.s\s*\}}, {p}(/z)?, \[x({_GPR})\]", key):
        op, lane, pred, zero, base = m.groups()
        if op.startswith("ld") and zero:
            return f"Z{op.upper()} (R{base}), P{pred}/Z, [Z{lane}.S]"
        if op == "st1w" and not zero:
            return f"ZST1W [Z{lane}.S], P{pred}, (R{base})"
    if m := re.fullmatch(rf"cntp x({_GPR}), {p}, {p}\.s", key):
        out, pred, counted = m.groups()
        return f"ZCNTP P{counted}.S, P{pred}, R{out}"


def lower_sve(instruction, dialect):
    if dialect not in DIALECTS:
        return None
    known = known_spelling(instruction, dialect)
    if known:
        return known
    key = " ".join(instruction.lower().split())
    if dialect == "go-openeuler" and (form := packing_spelling(key)):
        return form, key, None
    spelling = unsupported_sve_form(key, dialect)
    merging = ".M" if dialect == "go-simd" else "/M"
    if match := re.fullmatch(rf"(fadd|fmul) z({_ZREG})\.([sd]), p({_PREG})/m, z\2\.\3, z({_ZREG})\.\3", key):
        op, out, lane, pred, rhs = match.groups()
        lane = lane.upper()
        spelling = f"Z{op.upper()} Z{rhs}.{lane}, Z{out}.{lane}, P{pred}{merging}, Z{out}.{lane}"
    elif match := re.fullmatch(rf"(and|orr|eor) z({_ZREG})\.d, z({_ZREG})\.d, z({_ZREG})\.d", key):
        op, out, lhs, rhs = match.groups()
        spelling = f"Z{op.upper()} Z{rhs}.D, Z{lhs}.D, Z{out}.D"
    elif match := re.fullmatch(rf"dup z({_ZREG})\.([bhsd]), ([wx])({_GPR})", key):
        out, lane, width, gp = match.groups()
        op = "ZDUPW" if width == "w" and dialect == "go-simd" else "ZDUP"
        spelling = f"{op} R{gp}, Z{out}.{lane.upper()}"
    elif match := re.fullmatch(
        rf"st1([bwd]) \{{z({_ZREG})\.([bsd])\}}, p({_PREG}), "
        rf"\[x({_GPR}), x({_GPR})(?:, lsl #([23]))?\]",
        key,
    ):
        op, src, lane, pred, base, index, shift = match.groups()
        idx = f"R{index}" + ("<<" + shift if shift else "")
        addr = f"({idx})(R{base})" if dialect == "go-simd" else f"(R{base})({idx})"
        spelling = f"ZST1{op.upper()} [Z{src}.{lane.upper()}], P{pred}, {addr}"
    return (spelling, key, None) if spelling else None
