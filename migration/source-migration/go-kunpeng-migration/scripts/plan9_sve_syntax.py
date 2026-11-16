"""Lower reviewed SVE instruction forms to a Go assembler dialect."""

DIALECTS = ("go-simd", "go-openeuler")

# Go's arm64sveenc.s documents the dialect and operand order. Keep the exact
# forms used by the templates so an unreviewed operand form never reaches output.
# The reference words were encoded independently with Clang for ARMv8-A+SVE.
_GO_SIMD = {
    "add z2.d, p0/m, z2.d, z0.d": ("ZADD Z0.D, Z2.D, P0.M, Z2.D", 0x04c00002),
    "and z2.d, z0.d, z1.d": ("ZAND Z1.D, Z0.D, Z2.D", 0x04213002),
    "cmpeq p1.b, p0/z, z0.b, z1.b": ("ZCMPEQ Z1.B, Z0.B, P0.Z, P1.B", 0x2401a001),
    "cmpne p1.b, p0/z, z0.b, z1.b": ("ZCMPNE Z1.B, Z0.B, P0.Z, P1.B", 0x2401a011),
    "cntp x5, p0, p1.b": ("PCNTP P1.B, P0, R5", 0x25208025),
    "dup z1.b, w2": ("ZDUPW R2, Z1.B", 0x05203841),
    "eor z2.d, z0.d, z1.d": ("ZEOR Z1.D, Z0.D, Z2.D", 0x04a13002),
    "fadda s2, p0, s2, z0.s": ("ZFADDAS Z0.S, V2, P0, V2", 0x65982002),
    "fmul z0.s, p0/m, z0.s, z1.s": ("ZFMUL Z1.S, Z0.S, P0.M, Z0.S", 0x65828020),
    "ld1b {z0.b}, p0/z, [x0, x3]": ("ZLD1B (R3)(R0), P0.Z, [Z0.B]", 0xa4034000),
    "ld1b {z0.b}, p0/z, [x1, x4]": ("ZLD1B (R4)(R1), P0.Z, [Z0.B]", 0xa4044020),
    "ld1b {z1.b}, p0/z, [x1, x3]": ("ZLD1B (R3)(R1), P0.Z, [Z1.B]", 0xa4034021),
    "ld1b {z1.b}, p0/z, [x2, x4]": ("ZLD1B (R4)(R2), P0.Z, [Z1.B]", 0xa4044041),
    "ld1d {z0.d}, p0/z, [x0, x2, lsl #3]": ("ZLD1D (R2<<3)(R0), P0.Z, [Z0.D]", 0xa5e24000),
    "ld1d {z2.d}, p0/z, [x0, x2, lsl #3]": ("ZLD1D (R2<<3)(R0), P0.Z, [Z2.D]", 0xa5e24002),
    "ld1w {z0.s}, p0/z, [x0, x3, lsl #2]": ("ZLD1W (R3<<2)(R0), P0.Z, [Z0.S]", 0xa5434000),
    "ld1w {z1.s}, p0/z, [x1, x3, lsl #2]": ("ZLD1W (R3<<2)(R1), P0.Z, [Z1.S]", 0xa5434021),
    "orr z2.d, z0.d, z1.d": ("ZORR Z1.D, Z0.D, Z2.D", 0x04613002),
    "ptest p0, p1.b": ("PPTEST P1.B, P0", 0x2550c020),
    "st1b {z2.b}, p0, [x0, x4]": ("ZST1B [Z2.B], P0, (R4)(R0)", 0xe4044002),
    "uaddv d1, p0, z2.d": ("ZUADDVD Z2.D, P0, V1", 0x04c12041),
    "whilelo p0.b, x3, x1": ("PWHILELO R1, R3, P0.B", 0x25211c60),
    "whilelo p0.b, x3, x2": ("PWHILELO R2, R3, P0.B", 0x25221c60),
    "whilelo p0.b, x4, x3": ("PWHILELO R3, R4, P0.B", 0x25231c80),
    "whilelo p0.d, x2, x1": ("PWHILELO R1, R2, P0.D", 0x25e11c40),
    "whilelo p0.s, x3, x2": ("PWHILELO R2, R3, P0.S", 0x25a21c60),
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
    "incb x3": ("ZINCB R3", 0x0430e3e3),
    "incb x4": ("ZINCB R4", 0x0430e3e4),
    "incd x2": ("ZINCD R2", 0x04f0e3e2),
    "incw x3": ("ZINCW R3", 0x04b0e3e3),
    "ptrue p0.d": ("PTRUE P0.D", 0x25d8e3e0),
}

_GO_OPENEULER_UNAVAILABLE = {
    "fadda s2, p0, s2, z0.s": "ZFADDA Z0.S, V2, P0, V2",
    "fmul z0.s, p0/m, z0.s, z1.s": "ZFMUL Z1.S, Z0.S, P0/M, Z0.S",
}


def lower_sve(instruction, dialect):
    """Return (Plan 9, reference GNU syntax, instruction word), or None."""
    key = " ".join(instruction.lower().split())
    if dialect == "go-openeuler":
        if key in _GO_OPENEULER_DIRECT:
            plan9, word = _GO_OPENEULER_DIRECT[key]
            return plan9, key, word
        if key in _GO_OPENEULER_SPELLINGS:
            return _GO_OPENEULER_SPELLINGS[key], key, _GO_SIMD[key][1]
        return None
    if dialect != "go-simd":
        return None
    if key in _GO_SIMD_EQUIVALENTS:
        return _GO_SIMD_EQUIVALENTS[key]
    if key in _GO_SIMD:
        plan9, word = _GO_SIMD[key]
        return plan9, key, word
    return None


def unsupported_sve_form(instruction, dialect):
    """Return a probe spelling for a required form absent from the dialect."""
    key = " ".join(instruction.lower().split())
    if dialect == "go-openeuler":
        return _GO_OPENEULER_UNAVAILABLE.get(key)
    if dialect == "go-simd" and key == "ptrue p0.d":
        # Go 1.27's PPTRUE form takes a predicate-as-counter (PN), which
        # does not encode this SVE1 PTRUE on an ordinary predicate (P).
        return "PPTRUE P0.D"
    return None
