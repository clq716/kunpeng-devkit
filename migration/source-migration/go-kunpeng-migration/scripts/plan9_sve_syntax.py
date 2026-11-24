"""Lower reviewed SVE instruction forms to Go's upstream assembler dialect."""

import re

# Only the upstream dialect is supported. The openEuler Golang branch is out
# of scope (no real project deploys on it), and any assembler without these
# mnemonics already falls back to WORD in plan9_emit.
DIALECTS = ("go-simd",)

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
# spot-encoding; re-verify with the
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



def lower_inline_form(key, dialect):
    """Return a reviewed spelling and a reference needing independent encoding."""
    for pattern, spelling, reference in _INLINE_FORMS:
        match = re.fullmatch(pattern, key)
        if match:
            operands = match.groupdict()
            return spelling.format(**operands), reference.format(**operands), None
    return None


def known_spelling(instruction, dialect):
    """Return (Plan 9, reference GNU syntax, reference word), or None.

    A None reference word requests independent encoding after parameter binding.
    """
    key = " ".join(instruction.lower().split())
    if form := shift_formula(key):
        return form
    if match := re.fullmatch(_TBL_ONE, key):
        kind = match["kind"].upper()
        out, table, indices = (match[name] for name in ("out", "table", "indices"))
        # Go's arm64sveenc.s gives the table-list form. The probe checks the
        # actual dialect's result against the independently encoded row.
        return f"ZTBL Z{indices}.{kind}, [Z{table}.{kind}], Z{out}.{kind}", key, None
    if key in _GO_SIMD_EQUIVALENTS:
        return _GO_SIMD_EQUIVALENTS[key]
    if key in _GO_SIMD:
        plan9, word = _GO_SIMD[key]
        return plan9, key, word
    if form := packing_spelling(key):
        return form, key, None
    return lower_inline_form(key, dialect)


def unsupported_sve_form(instruction, dialect):
    """Return a probe spelling for a required form absent from the dialect."""
    key = " ".join(instruction.lower().split())
    if key == "ptrue p0.d":
        # Go 1.27's PPTRUE form takes a predicate-as-counter (PN), which
        # does not encode this SVE1 PTRUE on an ordinary predicate (P).
        return "PPTRUE P0.D"
    return None


def packing_spelling(key):
    """Unpredicated dword-lane forms used by the packing operators.

    Each bound spelling is probed again against the project assembler.
    """
    z = rf"z({_ZREG})"
    if m := re.fullmatch(rf"(lsl|lsr) {z}\.s, {z}\.s, #(\d+)", key):
        op, out, src, count = m.groups()
        if 0 < int(count) < 32:
            return f"Z{op.upper()} ${count}, Z{src}.S, Z{out}.S"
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
            return f"ZAND $0x{mask:x}, Z{out}.S, Z{out}.S"


def lower_sve(instruction, dialect):
    if dialect not in DIALECTS:
        return None
    known = known_spelling(instruction, dialect)
    if known:
        return known
    key = " ".join(instruction.lower().split())
    spelling = unsupported_sve_form(key, dialect)
    if match := re.fullmatch(rf"(fadd|fmul) z({_ZREG})\.([sd]), p({_PREG})/m, z\2\.\3, z({_ZREG})\.\3", key):
        op, out, lane, pred, rhs = match.groups()
        lane = lane.upper()
        spelling = f"Z{op.upper()} Z{rhs}.{lane}, Z{out}.{lane}, P{pred}.M, Z{out}.{lane}"
    elif match := re.fullmatch(rf"(and|orr|eor) z({_ZREG})\.d, z({_ZREG})\.d, z({_ZREG})\.d", key):
        op, out, lhs, rhs = match.groups()
        spelling = f"Z{op.upper()} Z{rhs}.D, Z{lhs}.D, Z{out}.D"
    elif match := re.fullmatch(rf"dup z({_ZREG})\.([bhsd]), ([wx])({_GPR})", key):
        out, lane, width, gp = match.groups()
        op = "ZDUPW" if width == "w" else "ZDUP"
        spelling = f"{op} R{gp}, Z{out}.{lane.upper()}"
    elif match := re.fullmatch(
        rf"st1([bwd]) \{{z({_ZREG})\.([bsd])\}}, p({_PREG}), "
        rf"\[x({_GPR}), x({_GPR})(?:, lsl #([23]))?\]",
        key,
    ):
        op, src, lane, pred, base, index, shift = match.groups()
        idx = f"R{index}" + ("<<" + shift if shift else "")
        spelling = f"ZST1{op.upper()} [Z{src}.{lane.upper()}], P{pred}, ({idx})(R{base})"
    return (spelling, key, None) if spelling else None
