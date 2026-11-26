"""Fixed-width crypto/bit operations for register forms in the migration corpus.

All geometry here is part of the x86 operation. Bytes of a 128-bit source
group retain their order regardless of the vector length on the target.
"""

from functools import partial

from plan9_atoms_wide import commit, lane, result, scratch

SIMD = "asimd_available upper_state_contract"
FLAGS = SIMD + " outputs_contract virtual_flags"


def gf_mul(x, y):
    out = 0
    for _ in range(8):
        if y & 1:
            out ^= x
        x = ((x << 1) ^ (0x11B if x & 0x80 else 0)) & 255
        y >>= 1
    return out


def inverse(x):
    t = x
    value = 1
    for bit in range(8):
        if 254 & (1 << bit):
            value = gf_mul(value, t)
        t = gf_mul(t, t)
    return value


def rot8(x, n):
    return ((x << n) | (x >> (8 - n))) & 255


INV = [inverse(i) for i in range(256)]
SBOX = [x ^ rot8(x, 1) ^ rot8(x, 2) ^ rot8(x, 3) ^ rot8(x, 4) ^ 0x63 for x in INV]
ISBOX = [SBOX.index(i) for i in range(256)]


def vector_constant(reg, values):
    out = []
    for half in range(2):
        value = int.from_bytes(bytes(values[8 * half : 8 * half + 8]), "little")
        out += [f"MOVD $0x{value:016x}, {{tmp}}", f"VMOV {{tmp}}, {reg}.D[{half}]"]
    return out


def lookup(source, table):
    """16 public register tables; no load address depends on input data. Output is vec5."""
    out = ["VEOR {vec5}.B16, {vec5}.B16, {vec5}.B16"]
    for base in range(0, 256, 16):
        out += [f"VMOVI ${base}, {{vec6}}.B16", f"VSUB {{vec6}}.B16, {source}.B16, {{vec6}}.B16"]
        out += vector_constant("{vec7}", table[base : base + 16])
        out += ["VTBL {vec6}.B16, [{vec7}.B16], {vec8}.B16", "VORR {vec8}.B16, {vec5}.B16, {vec5}.B16"]
    return out


def mixed_columns(input_vector, inv):
    coefficients = (14, 11, 13, 9) if inv else (2, 3, 1, 1)
    out = []
    for column in range(4):
        for row in range(4):
            out.append("MOVD ZR, {tmp4}")
            for k in range(4):
                factor = coefficients[(k - row) % 4]
                out.append(f"VMOV {input_vector}.B[{4 * column + k}], {{tmp2}}")
                for bit in range(factor.bit_length()):
                    if factor >> bit & 1:
                        out.append("EOR {tmp2}, {tmp4}, {tmp4}")
                    if factor >> (bit + 1):
                        out += [
                            "LSR $7, {tmp2}, {tmp3}",
                            "NEG {tmp3}, {tmp3}",
                            "AND $0x1b, {tmp3}, {tmp3}",
                            "LSL $1, {tmp2}, {tmp2}",
                            "AND $255, {tmp2}, {tmp2}",
                            "EOR {tmp3}, {tmp2}, {tmp2}",
                        ]
            out.append(f"VMOV {{tmp4}}, {{vec}}.B[{4 * column + row}]")
    return out


def aes_round(src, key, dst, inv, last):
    # SubBytes commutes with ShiftRows.
    out = lookup(src, ISBOX if inv else SBOX)
    rotation = [4 * ((c + (-r if inv else r)) % 4) + r for c in range(4) for r in range(4)]
    out += vector_constant("{vec7}", rotation)
    out += ["VTBL {vec7}.B16, [{vec5}.B16], {vec6}.B16"]
    if last:
        state = "{vec6}"
    else:
        out += mixed_columns("{vec6}", inv)
        state = "{vec}"
    out.append(f"VEOR {key}.B16, {state}.B16, {dst}.B16")
    return out


def keygen(imm):
    out = lookup("{b0}", SBOX)
    for pair, word in enumerate((1, 3)):
        out += [
            f"VMOV {{vec5}}.S[{word}], {{tmp}}",
            f"VMOV {{tmp}}, {{vec}}.S[{pair * 2}]",
            "RORW $8, {tmp}, {tmp}",
        ]
        if imm:
            out.append(f"EORW ${imm}, {{tmp}}, {{tmp}}")
        out.append(f"VMOV {{tmp}}, {{vec}}.S[{pair * 2 + 1}]")
    return out + commit("c", 1)


def clmul(imm, groups, dest):
    out = []
    for g in range(groups):
        left = lane("c", 2 * g + (imm & 1), 64)
        right = lane("b", 2 * g + ((imm >> 4) & 1), 64)
        out += [f"VMOV {left}, {{tmp2}}", f"VMOV {right}, {{tmp}}", "MOVD ZR, {tmp4}", "MOVD ZR, {tmp5}"]
        for i in range(64):
            out += [
                "AND $1, {tmp}, {tmp3}",
                "NEG {tmp3}, {tmp3}",
                f"LSL ${i}, {{tmp2}}, {{tmp6}}",
                "AND {tmp3}, {tmp6}, {tmp6}",
                "EOR {tmp6}, {tmp4}, {tmp4}",
            ]
            if i:
                out += [
                    f"LSR ${64 - i}, {{tmp2}}, {{tmp6}}",
                    "AND {tmp3}, {tmp6}, {tmp6}",
                    "EOR {tmp6}, {tmp5}, {tmp5}",
                ]
            out += ["LSR $1, {tmp}, {tmp}"]
        out += [f"VMOV {{tmp4}}, {result(2 * g, 64)}", f"VMOV {{tmp5}}, {result(2 * g + 1, 64)}"]
    return out + commit(dest, groups)


def sha_rounds():
    # Keep both old vectors intact until all four words of each new vector are formed.
    out = ["VMOV {b0}.B16, {vec}.B16", "VMOV {c0}.B16, {vec2}.B16"]
    for rnd in range(2):
        # tmp = Σ1(E)+Ch(E,F,G)+H+WK.
        out += [
            "VMOV {vec}.S[1], {tmp2}",
            "RORW $6, {tmp2}, {tmp}",
            "RORW $11, {tmp2}, {tmp3}",
            "EORW {tmp3}, {tmp}, {tmp}",
            "RORW $25, {tmp2}, {tmp3}",
            "EORW {tmp3}, {tmp}, {tmp}",
            "VMOV {vec}.S[0], {tmp3}",
            "VMOV {vec2}.S[1], {tmp4}",
            "EORW {tmp4}, {tmp3}, {tmp3}",
            "ANDW {tmp2}, {tmp3}, {tmp3}",
            "EORW {tmp4}, {tmp3}, {tmp3}",
            "ADDW {tmp3}, {tmp}, {tmp}",
            "VMOV {vec2}.S[0], {tmp3}",
            "ADDW {tmp3}, {tmp}, {tmp}",
            f"VMOV {{a0}}.S[{rnd}], {{tmp3}}",
            "ADDW {tmp3}, {tmp}, {tmp}",
            # new F,E,B
            "VMOV {vec}.S[1], {vec3}.S[0]",
            "VMOV {vec2}.S[2], {tmp2}",
            "ADDW {tmp}, {tmp2}, {tmp2}",
            "VMOV {tmp2}, {vec3}.S[1]",
            "VMOV {vec}.S[3], {vec3}.S[2]",
        ]
        # Maj(A,B,C) = (A&B) XOR ((A XOR B)&C).
        out += [
            "VMOV {vec}.S[3], {tmp2}",
            "VMOV {vec}.S[2], {tmp3}",
            "VMOV {vec2}.S[3], {tmp4}",
            "EORW {tmp2}, {tmp3}, {tmp5}",
            "ANDW {tmp4}, {tmp5}, {tmp5}",
            "ANDW {tmp2}, {tmp3}, {tmp3}",
            "EORW {tmp3}, {tmp5}, {tmp5}",
            "RORW $2, {tmp2}, {tmp3}",
            "RORW $13, {tmp2}, {tmp4}",
            "EORW {tmp3}, {tmp4}, {tmp4}",
            "RORW $22, {tmp2}, {tmp3}",
            "EORW {tmp3}, {tmp4}, {tmp4}",
            "ADDW {tmp5}, {tmp4}, {tmp4}",
            "ADDW {tmp}, {tmp4}, {tmp4}",
            "VMOV {tmp4}, {vec3}.S[3]",
            "VMOV {vec2}.S[1], {vec4}.S[0]",
            "VMOV {vec}.S[0], {vec4}.S[1]",
            "VMOV {vec2}.S[3], {vec4}.S[2]",
            "VMOV {vec}.S[2], {vec4}.S[3]",
            "VMOV {vec3}.B16, {vec}.B16",
            "VMOV {vec4}.B16, {vec2}.B16",
        ]
    return out + commit("c", 1)


def lengths(explicit):
    out = []
    for vec, reg, length in (("c", "AX", "tmp"), ("b", "DX", "tmp2")):
        if explicit:
            out += [
                f"MOVW {{{reg}}}, {{{length}}}",
                f"NEG {{{length}}}, {{tmp4}}",
                f"CMP $0, {{{length}}}",
                f"CSEL LT, {{tmp4}}, {{{length}}}, {{{length}}}",
                "MOVD $16, {tmp4}",
                f"CMP $16, {{{length}}}",
                f"CSEL HI, {{tmp4}}, {{{length}}}, {{{length}}}",
            ]
        else:
            out.append(f"MOVD $16, {{{length}}}")
            for i in reversed(range(16)):
                out += [
                    f"VMOV {lane(vec, i, 8)}, {{tmp3}}",
                    f"MOVD ${i}, {{tmp4}}",
                    "CMP $0, {tmp3}",
                    f"CSEL EQ, {{tmp4}}, {{{length}}}, {{{length}}}",
                ]
    return out


def equal_any(imm, explicit, output_index):
    out = lengths(explicit)
    out += ["MOVD ZR, {tmp3}"]
    for j in range(16):
        out += [f"VMOV {lane('b', j, 8)}, {{tmp4}}", "MOVD ZR, {tmp5}"]
        for i in range(16):
            out += [
                f"VMOV {lane('c', i, 8)}, {{tmp6}}",
                "CMP {tmp4}, {tmp6}",
                "CSET EQ, {tmp6}",
                f"CMP ${i}, {{tmp}}",
                "CSEL HI, {tmp6}, ZR, {tmp6}",
                "ORR {tmp6}, {tmp5}, {tmp5}",
            ]
        out += [
            f"CMP ${j}, {{tmp2}}",
            "CSEL HI, {tmp5}, ZR, {tmp5}",
            f"ORR {{tmp5}}<<{j}, {{tmp3}}, {{tmp3}}",
        ]
    out += [
        "CMP $0, {tmp3}",
        "CSET NE, {CF}",
        "CMP $16, {tmp2}",
        "CSET LO, {ZF}",
        "CMP $16, {tmp}",
        "CSET LO, {SF}",
        "AND $1, {tmp3}, {OF}",
        "MOVD ZR, {AF}",
        "MOVD ZR, {PF}",
    ]
    if output_index:
        if imm == 0:
            out += ["RBITW {tmp3}, {tmp4}", "CLZW {tmp4}, {tmp4}"]
        else:
            out += ["CLZW {tmp3}, {tmp4}", "MOVD $31, {tmp5}", "SUBW {tmp4}, {tmp5}, {tmp4}"]
        out += ["MOVD $16, {tmp5}", "CMP $0, {tmp3}", "CSEL EQ, {tmp5}, {tmp4}, {CX}"]
    elif imm == 0:
        out += ["VEOR {X0}.B16, {X0}.B16, {X0}.B16", "VMOV {tmp3}, {X0}.H[0]"]
    else:
        for i in range(16):
            out += [
                f"UBFX ${i}, {{tmp3}}, $1, {{tmp4}}",
                "NEG {tmp4}, {tmp4}",
                f"VMOV {{tmp4}}, {{X0}}.B[{i}]",
            ]
    return out


def affine(imm, groups, *, inv, mask, zero, broadcast):
    out = ["MOVD {b}, {tmp6}"] if broadcast else []
    dst = "e" if mask else "d"
    for g in range(groups):
        src = "{c" + str(g) + "}"
        if inv:
            out += lookup(src, INV)
            src = "{vec5}"
        for j in range(16):
            absolute = 16 * g + j
            out += [f"VMOV {src}.B[{j}], {{tmp}}", f"MOVD ${imm}, {{tmp2}}"]
            for i in range(8):
                row = 7 - i
                if broadcast:
                    out += [f"UBFX ${row * 8}, {{tmp6}}, $8, {{tmp3}}"]
                else:
                    matrix_byte = 8 * (absolute // 8) + row
                    out += [f"VMOV {lane('b', matrix_byte, 8)}, {{tmp3}}"]
                out += ["AND {tmp}, {tmp3}, {tmp3}"]
                for shift in (4, 2, 1):
                    out += [f"EOR {{tmp3}}>>{shift}, {{tmp3}}, {{tmp3}}"]
                out += ["AND $1, {tmp3}, {tmp3}", f"EOR {{tmp3}}<<{i}, {{tmp2}}, {{tmp2}}"]
            if mask:
                old = "ZR"
                if not zero:
                    out += [f"VMOV {lane(dst, absolute, 8)}, {{tmp4}}"]
                    old = "{tmp4}"
                out += [
                    f"UBFX ${absolute}, {{d}}, $1, {{tmp3}}",
                    "CMP $0, {tmp3}",
                    f"CSEL EQ, {old}, {{tmp2}}, {{tmp2}}",
                ]
            out += [f"VMOV {{tmp2}}, {result(absolute, 8)}"]
    return out + commit(dst, groups)


def add_bit_forms(add):
    for prefix in ("", "V"):
        add("V99 V69", prefix + "AESKEYGENASSIST", "u8 x x", keygen, SIMD)
    for op in ("AESENC", "AESENCLAST", "AESDEC", "AESDECLAST"):
        inv = "DEC" in op
        last = "LAST" in op
        add("V98", op, "x x", aes_round("{b0}", "{a0}", "{b0}", inv, last), SIMD)
        add("V98", "V" + op, "x x x", aes_round("{b0}", "{a0}", "{c0}", inv, last), SIMD)
    for op in ("AESIMC", "VAESIMC"):
        add("V98", op, "x x", mixed_columns("{a0}", True) + commit("b", 1), SIMD)
    for width, groups in (("x", 1), ("y", 2), ("z", 4)):
        if groups < 4:
            for vex in (False, True) if groups == 1 else (True,):
                op = ("V" if vex else "") + "PSHUFB"
                dst = "c" if vex else "b"
                out = []
                for g in range(groups):
                    table = "{b" + str(g) + "}"
                    ctrl = "{a" + str(g) + "}"
                    v = scratch(g)
                    out += [
                        "VMOVI $143, {vec5}.B16",
                        f"VAND {{vec5}}.B16, {ctrl}.B16, {{vec5}}.B16",
                        f"VTBL {{vec5}}.B16, [{table}.B16], {v}.B16",
                    ]
                add("V96", op, " ".join([width] * (3 if vex else 2)), out + commit(dst, groups), SIMD)
        for vex in (False, True) if groups == 1 else (True,):
            op = ("V" if vex else "") + "PCLMULQDQ"
            dst = "d" if vex else "c"
            add(
                "V97",
                op,
                "u8 " + " ".join([width] * (3 if vex else 2)),
                partial(clmul, groups=groups, dest=dst),
                SIMD,
            )
        shape = "e" + width
        for inverse_first in (False, True):
            opcode = "VGF2P8AFFINE" + ("INV" if inverse_first else "") + "QB"
            ident = "V104" if inverse_first else "V103"
            for mask, zero in ((False, False), (True, False), (True, True)):
                args = f"u8 {shape} {shape} " + ("kx " if mask else "") + shape
                add(
                    ident,
                    opcode + (".Z" if zero else ""),
                    args,
                    partial(affine, groups=groups, inv=inverse_first, mask=mask, zero=zero, broadcast=False),
                    SIMD + (" outputs_contract" if mask else ""),
                )
        add(
            "V133",
            "VGF2P8AFFINEQB.BCST",
            f"u8 mem {shape} {shape}",
            partial(affine, groups=groups, inv=False, mask=False, zero=False, broadcast=True),
            SIMD + " ordinary_memory",
        )
    add("V100", "SHA256RNDS2", "x0 x x", sha_rounds(), SIMD)
    for explicit in (True, False):
        for index in (True, False):
            opcode = ("PCMPESTR" if explicit else "PCMPISTR") + ("I" if index else "M")
            for prefix in ("", "V"):
                add(
                    "V101" if explicit else "V102",
                    prefix + opcode,
                    "strimm x x",
                    partial(equal_any, explicit=explicit, output_index=index),
                    FLAGS,
                )
