"""Portable fixed-width expansions. Each logical X/Y/Z is bound in 128-bit groups."""

SIMD = "asimd_available upper_state_contract"
FP = SIMD + " fp_environment_contract"
SOFT = SIMD + " outputs_contract"


def lane(operand, number, bits):
    chunk, index = divmod(number, 128 // bits)
    return "{" + operand + str(chunk) + "}." + {8: "B", 16: "H", 32: "S", 64: "D"}[bits] + f"[{index}]"


def scratch(i):
    return "{vec" + (str(i + 1) if i else "") + "}"


def result(n, bits):
    return (
        scratch(n // (128 // bits))
        + "."
        + {8: "B", 16: "H", 32: "S", 64: "D"}[bits]
        + f"[{n % (128 // bits)}]"
    )


def commit(dst, chunks):
    return [f"VMOV {scratch(i)}.B16, {{{dst}{i}}}.B16" for i in range(chunks)]


def all_lanes(groups, bits, body, dst):
    out = []
    for i in range(128 * groups // bits):
        out.extend(body(i))
    return out + commit(dst, groups)


def fp_move(src, dst, bits):
    return ("FMOVS" if bits == 32 else "FMOVD") + " " + src + ", " + dst


def fp_pair(groups, bits, body, dst="b", x="a", y="b"):
    def iteration(i):
        return (
            [
                f"VMOV {lane(x, i, bits)}, {{tmp}}",
                fp_move("{tmp}", "{fp}", bits),
                f"VMOV {lane(y, i, bits)}, {{tmp}}",
                fp_move("{tmp}", "{fp2}", bits),
            ]
            + body(i)
            + [fp_move("{fp3}", "{tmp}", bits), f"VMOV {{tmp}}, {result(i, bits)}"]
        )

    return all_lanes(groups, bits, iteration, dst)


def add_fp(add):
    for bits, suffix, ft, arr in ((32, "PS", "S", "S4"), (64, "PD", "D", "D2")):
        for shape, groups in (("x", 1), ("y", 2)):
            for name, opcode in (("HADD", "FADD"), ("HSUB", "FSUB")):
                for vex in (False, True) if groups == 1 else (True,):
                    sources = ("b", "a") if not vex else ("b", "a")
                    dest = "c" if vex else "b"

                    def hlane(i):
                        size = 128 // bits
                        start = i // size * size
                        src = sources[(i % size) // (size // 2)]
                        first = start + (2 * i) % size
                        return [
                            f"VMOV {lane(src, first, bits)}, {{tmp}}",
                            fp_move("{tmp}", "{fp}", bits),
                            f"VMOV {lane(src, first + 1, bits)}, {{tmp}}",
                            fp_move("{tmp}", "{fp2}", bits),
                            f"{opcode}{ft} {{fp2}}, {{fp}}, {{fp3}}",
                            fp_move("{fp3}", "{tmp}", bits),
                            f"VMOV {{tmp}}, {result(i, bits)}",
                        ]

                    add(
                        "V114",
                        ("V" if vex else "") + name + suffix,
                        " ".join([shape] * (3 if vex else 2)),
                        all_lanes(groups, bits, hlane, dest),
                        FP,
                    )
            for vex in (False, True) if groups == 1 else (True,):
                n = 3 if vex else 2
                dst = "c" if vex else "b"
                args = " ".join([shape] * n)
                prefix = "V" if vex else ""
                add(
                    "V113",
                    prefix + "ADDSUB" + suffix,
                    args,
                    fp_pair(
                        groups,
                        bits,
                        lambda i: [("FADD" if i % 2 else "FSUB") + ft + " {fp}, {fp2}, {fp3}"],
                        dst,
                    ),
                    FP,
                )
                for name, cond in (("MIN", "MI"), ("MAX", "GT")):
                    # Unordered and equal (including opposite signed zero) select SRC2, bit for bit.
                    add(
                        "V107",
                        prefix + name + suffix,
                        args,
                        fp_pair(
                            groups,
                            bits,
                            lambda i: [
                                "FCMP" + ft + " {fp}, {fp2}",
                                "FCSEL" + ft + " " + cond + ", {fp2}, {fp}, {fp3}",
                            ],
                            dst,
                        ),
                        FP + " outputs_contract",
                    )
                for form, a, b, c in (("132", dst, "a", "b"), ("213", dst, "b", "a"), ("231", "b", "a", dst)):
                    if not vex:
                        continue

                    def fma(i):
                        regs = ("{fp}", "{fp2}", "{fp3}")
                        seq = []
                        for src, reg in zip((a, b, c), regs):
                            seq += [f"VMOV {lane(src, i, bits)}, {{tmp}}", fp_move("{tmp}", reg, bits)]
                        # FMADD Fm, Fa, Fn, Fd computes Fa + Fn*Fm.
                        return seq + [
                            "FMADD" + ft + " {fp}, {fp3}, {fp2}, {fp3}",
                            fp_move("{fp3}", "{tmp}", bits),
                            f"VMOV {{tmp}}, {result(i, bits)}",
                        ]

                    add("V106", "VFMADD" + form + suffix, args, all_lanes(groups, bits, fma, dst), FP)
            for vex in (False, True) if groups == 1 else (True,):
                prefix = "V" if vex else ""
                args = "parimm " + " ".join([shape] * (3 if vex else 2))
                dst = "d" if vex else "c"

                def cmp_imm(n, g=groups, bits=bits, ft=ft, dst=dst):
                    def it(i):
                        # Plan 9 CMPPS imm, src, dst and VCMPPS imm, src2, src1, dst.
                        a, b = "b", "c"
                        pred = ("EQ", "MI", "LS", "VS", "NE", "PL", "HI", "VC")[n]
                        return [
                            f"VMOV {lane(a, i, bits)}, {{tmp}}",
                            fp_move("{tmp}", "{fp}", bits),
                            f"VMOV {lane(b, i, bits)}, {{tmp}}",
                            fp_move("{tmp}", "{fp2}", bits),
                            f"FCMP{ft} {{fp}}, {{fp2}}",
                            f"CSET {pred}, {{tmp}}",
                            "NEG {tmp}, {tmp}",
                            f"VMOV {{tmp}}, {result(i, bits)}",
                        ]

                    return all_lanes(g, bits, it, dst)

                add("V108", prefix + "CMP" + suffix, args, cmp_imm, FP + " outputs_contract")

                def round_imm(n, g=groups, bits=bits, ft=ft):
                    mode = ("N", "M", "P", "Z")[n & 3]

                    def it(i):
                        return [
                            f"VMOV {lane('b', i, bits)}, {{tmp}}",
                            fp_move("{tmp}", "{fp}", bits),
                            f"FRINT{mode}{ft} {{fp}}, {{fp}}",
                            fp_move("{fp}", "{tmp}", bits),
                            f"VMOV {{tmp}}, {result(i, bits)}",
                        ]

                    return all_lanes(g, bits, it, "c")

                add("V112", prefix + "ROUND" + suffix, "roundimm " + shape + " " + shape, round_imm, FP)

                def dot_imm(n, g=groups, bits=bits, ft=ft, dst=dst):
                    seq = []
                    lanes = 128 // bits
                    for h in range(g):
                        fregs = ("{fp}", "{fp2}", "{fp3}", "{fp4}")
                        for j in range(lanes):
                            i = h * lanes + j
                            reg = fregs[j]
                            if n & (1 << (j + 4)):
                                seq += [
                                    f"VMOV {lane('b', i, bits)}, {{tmp}}",
                                    fp_move("{tmp}", reg, bits),
                                    f"VMOV {lane('c', i, bits)}, {{tmp}}",
                                    fp_move("{tmp}", "{fp5}", bits),
                                    f"FMUL{ft} {{fp5}}, {reg}, {reg}",
                                ]
                            else:
                                seq += ["MOVD ZR, {tmp}", fp_move("{tmp}", reg, bits)]
                        seq += [f"FADD{ft} {{fp2}}, {{fp}}, {{fp}}"]
                        if lanes == 4:
                            seq += [
                                f"FADD{ft} {{fp4}}, {{fp3}}, {{fp3}}",
                                f"FADD{ft} {{fp3}}, {{fp}}, {{fp}}",
                            ]
                        seq += [fp_move("{fp}", "{tmp}", bits)]
                        for j in range(lanes):
                            seq.append(
                                "VMOV "
                                + ("{tmp}" if n & (1 << j) else "ZR")
                                + ", "
                                + result(h * lanes + j, bits)
                            )
                    return seq + commit(dst, g)

                if suffix == "PS" or groups == 1:
                    add(
                        "V115",
                        prefix + "DP" + suffix,
                        "u8 " + " ".join([shape] * (3 if vex else 2)),
                        dot_imm,
                        FP,
                    )
        precision = "SS" if bits == 32 else "SD"
        for src in ("COMI", "UCOMI"):
            seq = [
                f"VMOV {lane('a', 0, bits)}, {{tmp}}",
                fp_move("{tmp}", "{fp}", bits),
                f"VMOV {lane('b', 0, bits)}, {{tmp}}",
                fp_move("{tmp}", "{fp2}", bits),
                f"FCMP{ft} {{fp}}, {{fp2}}",
                "CSET VS, {PF}",
                "CSET EQ, {ZF}",
                "ORR {PF}, {ZF}, {ZF}",
                "CSET MI, {CF}",
                "ORR {PF}, {CF}, {CF}",
                "MOVD ZR, {OF}",
                "MOVD ZR, {SF}",
                "MOVD ZR, {AF}",
            ]
            add("V109", src + precision, "x x", seq, FP + " virtual_flags outputs_contract")
        for dest, iw in (("SL", 32), ("SQ", 64)):
            add(
                "V110",
                "CVTT" + precision + "2" + dest,
                "x g",
                [
                    f"VMOV {lane('a', 0, bits)}, {{tmp}}",
                    fp_move("{tmp}", "{fp}", bits),
                    f"FCVTZS{ft}" + ("W" if iw == 32 else "") + " {fp}, {b}",
                ],
                FP,
            )
            add(
                "V111",
                "CVT" + dest + "2" + precision,
                "g x",
                [
                    "SCVTF" + ("W" if iw == 32 else "") + ft + " {a}, {fp}",
                    fp_move("{fp}", "{tmp}", bits),
                    f"VMOV {{tmp}}, {lane('b', 0, bits)}",
                ],
                FP,
            )


def masks(add):
    for bits, suffix, clear in ((8, "B", "MOVBU"), (16, "W", "MOVHU"), (32, "D", "MOVWU"), (64, "Q", "MOVD")):
        for shape in ("k g", "g k", "k k", "mem k", "k mem"):
            target = (
                {"B": "MOVB", "W": "MOVH", "D": "MOVW", "Q": "MOVD"}[suffix] if shape == "k mem" else clear
            )
            add(
                "V77",
                "KMOV" + suffix,
                shape,
                target + " {a}, {b}",
                "mask_registers" + (" ordinary_memory" if "mem" in shape else ""),
            )
        for op, arm in (
            ("ADD", "ADD"),
            ("AND", "AND"),
            ("ANDN", "BIC"),
            ("OR", "ORR"),
            ("XOR", "EOR"),
            ("XNOR", "EON"),
        ):
            args = "{b}, {a}" if op == "ANDN" else "{a}, {b}"
            add(
                "V77",
                "K" + op + suffix,
                "k k k",
                [arm + " " + args + ", {tmp}", clear + " {tmp}, {c}"],
                "mask_registers",
            )
        add("V77", "KNOT" + suffix, "k k", ["MVN {a}, {tmp}", clear + " {tmp}, {b}"], "mask_registers")
        for op, arm in (("L", "LSL"), ("R", "LSR")):

            def body(imm, bits=bits, arm=arm, clear=clear):
                return (
                    ["MOVD ZR, {c}"]
                    if imm >= bits
                    else [f"{clear} {{b}}, {{tmp}}", f"{arm} ${imm}, {{tmp}}, {{tmp}}", clear + " {tmp}, {c}"]
                )

            add("V77", "KSHIFT" + op + suffix, "u8 k k", body, "mask_registers")
        for op in ("KTEST", "KORTEST"):
            if op == "KTEST":
                seq = [
                    "AND {a}, {b}, {tmp}",
                    clear + " {tmp}, {tmp}",
                    "CMP $0, {tmp}",
                    "CSET EQ, {ZF}",
                    "BIC {b}, {a}, {tmp}",
                    clear + " {tmp}, {tmp}",
                    "CMP $0, {tmp}",
                    "CSET EQ, {CF}",
                ]
            else:
                seq = [
                    "ORR {a}, {b}, {tmp}",
                    clear + " {tmp}, {tmp}",
                    "CMP $0, {tmp}",
                    "CSET EQ, {ZF}",
                    "MVN {tmp}, {tmp}",
                    clear + " {tmp}, {tmp}",
                    "CMP $0, {tmp}",
                    "CSET EQ, {CF}",
                ]
            add(
                "V78",
                op + suffix,
                "k k",
                seq + ["MOVD ZR, {PF}", "MOVD ZR, {SF}", "MOVD ZR, {OF}", "MOVD ZR, {AF}"],
                "mask_registers virtual_flags outputs_contract",
            )


def add_wide_forms(add):
    add_fp(add)
    add_fp_classification(add)
    add_masked_moves(add)
    masks(add)
    for shape, groups in (("ex", 1), ("ey", 2), ("ez", 4)):
        for bits, suffix in ((32, "D"), (64, "Q")):
            count = groups * 128 // bits
            for name in ("VPOPCNT", "VPLZCNT"):

                def body(i):
                    start = [f"VMOV {lane('a', i, bits)}, {{tmp}}"]
                    if name == "VPLZCNT":
                        start.append(("CLZW" if bits == 32 else "CLZ") + " {tmp}, {tmp}")
                    else:
                        start += [
                            "VEOR {vec5}.B16, {vec5}.B16, {vec5}.B16",
                            "VMOV {tmp}, {vec5}.D[0]",
                            "VCNT {vec5}.B16, {vec5}.B16",
                            "VUADDLV {vec5}.B16, {vec5}",
                            "VMOV {vec5}.H[0], {tmp}",
                        ]
                    return start + [f"VMOV {{tmp}}, {result(i, bits)}"]

                add("V84", name + suffix, shape + " " + shape, all_lanes(groups, bits, body, "b"), SIMD)

            # Intel VPTERNLOG first truth-table index bit is old destination.
            def ternary(imm, g=groups):
                seq = []
                for h in range(g):
                    dst = scratch(h) + ".B16"
                    seq.append(f"VEOR {dst}, {dst}, {dst}")
                    for truth in range(8):
                        if not imm & (1 << truth):
                            continue
                        temp = "{vec5}.B16"
                        r = ["{" + v + str(h) + "}.B16" for v in "bcd"]
                        src = r[0]
                        seq.append(("VMOV " if truth & 1 else "VNOT ") + src + ", " + temp)
                        for k in (1, 2):
                            seq.append(
                                ("VAND " if truth & (1 << k) else "VBIC ") + r[k] + ", " + temp + ", " + temp
                            )
                        seq.append("VORR " + temp + ", " + dst + ", " + dst)
                return seq + commit("d", g)

            add("V82", "VPTERNLOG" + suffix, "u8 " + " ".join([shape] * 3), ternary, SIMD)

            def conflicts(i):
                out = [f"VMOV {lane('a', i, bits)}, {{tmp}}", "MOVD ZR, {tmp3}"]
                for j in range(i):
                    out += [
                        f"VMOV {lane('a', j, bits)}, {{tmp2}}",
                        "CMP {tmp2}, {tmp}",
                        "CSET EQ, {tmp2}",
                        f"ORR {{tmp2}}<<{j}, {{tmp3}}, {{tmp3}}",
                    ]
                return out + [f"VMOV {{tmp3}}, {result(i, bits)}"]

            add(
                "V83",
                "VPCONFLICT" + suffix,
                shape + " " + shape,
                all_lanes(groups, bits, conflicts, "b"),
                SOFT,
            )
        for op, name in (("VMOVDQU32", "S4"), ("VMOVDQU64", "D2")):
            add(
                "V116",
                op,
                shape + " " + shape,
                [f"VMOV {{a{i}}}.{name}, {{b{i}}}.{name}" for i in range(groups)],
                SIMD,
            )
        for src in ("VPDPBUSD", "VPDPBUSDS", "VPDPWSSD", "VPDPWSSDS"):

            def dp(i):
                byte = "B" in src
                bits = 8 if byte else 16
                lanes = 32 // bits
                out = [f"VMOV {lane('c', i, 32)}, {{tmp3}}", "MOVW {tmp3}, {tmp3}"]
                for j in range(lanes):
                    k = i * lanes + j
                    out += [
                        f"VMOV {lane('a', k, bits)}, {{tmp}}",
                        f"VMOV {lane('b', k, bits)}, {{tmp2}}",
                        ("MOVB" if byte else "MOVH") + " {tmp}, {tmp}",
                    ]
                    if not byte:
                        out.append("MOVH {tmp2}, {tmp2}")
                    out += ["MADD {tmp}, {tmp3}, {tmp2}, {tmp3}"]
                if src in ("VPDPBUSDS", "VPDPWSSDS"):
                    out += [
                        "MOVD $2147483647, {tmp}",
                        "CMP {tmp}, {tmp3}",
                        "CSEL GT, {tmp}, {tmp3}, {tmp3}",
                        "MOVD $-2147483648, {tmp}",
                        "CMP {tmp}, {tmp3}",
                        "CSEL LT, {tmp}, {tmp3}, {tmp3}",
                    ]
                return out + [f"VMOV {{tmp3}}, {result(i, 32)}"]

            add("V86", src, " ".join([shape] * 3), all_lanes(groups, 32, dp, "c"), SOFT)
        for src in ("VPMADD52HUQ", "VPMADD52LUQ"):

            def madd(i):
                out = [
                    f"VMOV {lane('a', i, 64)}, {{tmp}}",
                    f"VMOV {lane('b', i, 64)}, {{tmp2}}",
                    "UBFX $0, {tmp}, $52, {tmp}",
                    "UBFX $0, {tmp2}, $52, {tmp2}",
                    "MUL {tmp}, {tmp2}, {tmp3}",
                ]
                if "HUQ" in src:
                    out += [
                        "UMULH {tmp}, {tmp2}, {tmp}",
                        "LSR $52, {tmp3}, {tmp3}",
                        "ORR {tmp}<<12, {tmp3}, {tmp3}",
                    ]
                else:
                    out += ["UBFX $0, {tmp3}, $52, {tmp3}"]
                return out + [
                    f"VMOV {lane('c', i, 64)}, {{tmp}}",
                    "ADD {tmp}, {tmp3}, {tmp}",
                    f"VMOV {{tmp}}, {result(i, 64)}",
                ]

            add("V87", src, " ".join([shape] * 3), all_lanes(groups, 64, madd, "c"), SIMD)


def classify(i, bits, selection, src, reg, prefix):
    """Return boolean for an Intel VFPCLASS bit set, with source DAZ normalized explicitly."""
    f = 23 if bits == 32 else 52
    expbits = 8 if bits == 32 else 11
    maxexp = (1 << expbits) - 1
    # The eight category bits are qNaN,+0,-0,+Inf,-Inf,subnormal,negative finite,sNaN.
    dest = "{label}_" + prefix + str(i)

    def choose(bit):
        return f"MOVD ${(selection >> bit) & 1}, {reg}"

    return [
        f"VMOV {lane(src, i, bits)}, {{tmp}}",
        f"UBFX ${f}, {{tmp}}, ${expbits}, {{tmp2}}",
        f"UBFX $0, {{tmp}}, ${f}, {{tmp3}}",
        f"LSR ${bits - 1}, {{tmp}}, {{tmp4}}",
        f"CBZ {{tmp2}}, {dest}_zeroexp",
        f"CMP ${maxexp}, {{tmp2}}",
        f"BEQ {dest}_special",
        choose(6),
        f"AND {{tmp4}}, {reg}, {reg}",
        f"B {dest}_end",
        dest + "_zeroexp:",
        f"CBZ {{tmp3}}, {dest}_zero",
        f"CBNZ {{DAZ}}, {dest}_zero",
        choose(6),
        f"AND {{tmp4}}, {reg}, {reg}",
        f"ORR ${(selection >> 5) & 1}, {reg}, {reg}" if selection & 32 else "NOP",
        f"B {dest}_end",
        dest + "_zero:",
        f"CBNZ {{tmp4}}, {dest}_negzero",
        choose(1),
        f"B {dest}_end",
        dest + "_negzero:",
        choose(2),
        f"B {dest}_end",
        dest + "_special:",
        f"CBNZ {{tmp3}}, {dest}_nan",
        f"CBNZ {{tmp4}}, {dest}_neginf",
        choose(3),
        f"B {dest}_end",
        dest + "_neginf:",
        choose(4),
        f"B {dest}_end",
        dest + "_nan:",
        f"TBNZ ${f - 1}, {{tmp3}}, {dest}_quiet",
        choose(7),
        f"B {dest}_end",
        dest + "_quiet:",
        choose(0),
        dest + "_end:",
    ]


def round_grid(i, n, bits, reduce):
    """Implement RNDSCALE/REDUCE on finite normals/zero using integer significands."""
    f, b, bias = (23, 8, 127) if bits == 32 else (52, 11, 1023)
    scale = n >> 4
    label = "{label}_grid" + str(i)
    target = label + "_done"
    # tmp retains original input. tmp2=d=F-e-M. tmp3=integer significand.
    out = [
        f"UBFX ${f}, {{tmp}}, ${b}, {{tmp2}}",
        f"CBZ {{tmp2}}, {label}_zero",
        f"MOVD ${f + bias - scale}, {{tmp3}}",
        "SUB {tmp2}, {tmp3}, {tmp2}",
        f"CMP $0, {{tmp2}}",
        f"BLE {label}_aligned",
        f"CMP ${f + 1}, {{tmp2}}",
        f"BGT {label}_tiny",
        f"UBFX $0, {{tmp}}, ${f}, {{tmp3}}",
        f"ORR ${1 << f}, {{tmp3}}, {{tmp3}}",
        "LSR {tmp2}, {tmp3}, {tmp4}",
        "LSL {tmp2}, {tmp4}, {tmp5}",
        "SUB {tmp5}, {tmp3}, {tmp5}",
        "SUB $1, {tmp2}, {tmp6}",
        "MOVD $1, {tmp3}",
        "LSL {tmp6}, {tmp3}, {tmp6}",
    ]
    mode = n & 3
    if mode == 0:
        out += [
            "CMP {tmp6}, {tmp5}",
            f"BHI {label}_up",
            f"BLO {label}_down",
            f"TBNZ $0, {{tmp4}}, {label}_up",
            f"B {label}_down",
        ]
    elif mode in (1, 2):
        out += [
            f"CBZ {{tmp5}}, {label}_down",
            ("TBNZ" if mode == 1 else "TBZ") + f" ${bits - 1}, {{tmp}}, {label}_up",
            f"B {label}_down",
        ]
    else:
        out += [f"B {label}_down"]
    out += [label + "_up:"]
    if reduce:
        out += [
            "LSL $1, {tmp6}, {tmp3}",
            "SUB {tmp5}, {tmp3}, {tmp5}",
            f"EOR ${1 << (bits - 1)}, {{tmp}}, {{tmp}}",
        ]
    else:
        out += ["ADD $1, {tmp4}, {tmp4}"]
    out.append(label + "_down:")
    mag = "{tmp5}" if reduce else "{tmp4}"
    out += [
        f"CBZ {mag}, {label}_zero",
        f"CLZ {mag}, {{tmp3}}",
        f"LSL {{tmp3}}, {mag}, {mag}",
        f"LSR ${63 - f}, {mag}, {mag}",
        f"UBFX $0, {mag}, ${f}, {mag}",
    ]
    # magnitude's top bit is at 63-clz. Adjust its exponent by e-F or -M.
    if reduce:
        out += [f"UBFX ${f}, {{tmp}}, ${b}, {{tmp2}}", f"ADD ${63 - f}, {{tmp2}}, {{tmp2}}"]
    else:
        out += [f"MOVD ${63 + bias - scale}, {{tmp2}}"]
    out += [
        "SUB {tmp3}, {tmp2}, {tmp2}",
        f"ORR {{tmp2}}<<{f}, {mag}, {mag}",
        f"AND ${1 << (bits - 1)}, {{tmp}}, {{tmp}}",
        f"ORR {mag}, {{tmp}}, {{tmp}}",
        f"B {target}",
        label + "_aligned:",
    ]
    out += (["MOVD ZR, {tmp}"] if reduce else []) + [f"B {target}", label + "_tiny:"]
    if not reduce:
        out += [f"AND ${1 << (bits - 1)}, {{tmp}}, {{tmp}}"]
        if mode in (1, 2):
            out += [
                ("CBZ" if mode == 1 else "CBNZ") + f" {{tmp}}, {target}",
                f"MOVD ${(bias - scale) << f}, {{tmp2}}",
                "ORR {tmp2}, {tmp}, {tmp}",
            ]
    out += [
        f"B {target}",
        label + "_zero:",
        ("MOVD ZR, {tmp}" if reduce else f"AND ${1 << (bits - 1)}, {{tmp}}, {{tmp}}"),
        target + ":",
    ]
    return out


def add_fp_classification(add):
    for shape, groups in (("ex", 1), ("ey", 2), ("ez", 4)):
        for bits, suffix, ft in ((32, "PS", "S"), (64, "PD", "D")):
            f, b, bias = (23, 8, 127) if bits == 32 else (52, 11, 1023)
            nelem = 128 * groups // bits
            state = SOFT + " source_fp_mode"
            for masked in (False, True):

                def classop(n, bits=bits, g=groups, masked=masked):
                    out = ["MOVD ZR, {tmp6}"]
                    for i in range(128 * g // bits):
                        out += classify(i, bits, n, "b", "{tmp5}", "cls")
                        out.append(f"ORR {{tmp5}}<<{i}, {{tmp6}}, {{tmp6}}")
                    out += ["AND {c}, {tmp6}, {d}"] if masked else ["MOVD {tmp6}, {c}"]
                    return out

                add(
                    "V119",
                    "VFPCLASS" + suffix + {"ex": "X", "ey": "Y", "ez": "Z"}[shape],
                    "u8 " + shape + (" kx k" if masked else " k"),
                    classop,
                    state + " source_daz_bit mask_registers",
                )

            for opname, rule, imkind, nsrc in (
                ("VGETEXP", "V121", "", 1),
                ("VGETMANT", "V122", "parimm ", 1),
                ("VRANGE", "V123", "nibble ", 2),
                ("VRNDSCALE", "V124", "scaleimm ", 1),
                ("VREDUCE", "V125", "reduceimm ", 1),
                ("VFIXUPIMM", "V120", "zero ", 2),
            ):
                if opname == "VFIXUPIMM" and bits != 32:
                    continue
                for masked, zeroing in ((False, False), (True, False), (True, True)):
                    inputs = imkind + " ".join([shape] * nsrc) + (" kx " if masked else " ") + shape
                    # Slots b,c,... after an immediate, otherwise a,b,...
                    idx = 1 if imkind else 0
                    data = "abcde"[idx]
                    second = "abcde"[idx + 1]
                    maskreg = "abcde"[idx + nsrc]
                    dst = "abcde"[idx + nsrc + int(masked)]

                    def code(
                        n,
                        g=groups,
                        bits=bits,
                        f=f,
                        b=b,
                        bias=bias,
                        ft=ft,
                        op=opname,
                        dst=dst,
                        data=data,
                        second=second,
                        masked=masked,
                        zeroing=zeroing,
                        maskreg=maskreg,
                    ):
                        out = []
                        for i in range(g * 128 // bits):
                            end = "{label}_out" + str(i)
                            active = "{label}_active" + str(i)
                            if masked:
                                out += [
                                    f"TBNZ ${i}, {{{maskreg}}}, {active}",
                                    "MOVD ZR, {tmp}" if zeroing else f"VMOV {lane(dst, i, bits)}, {{tmp}}",
                                    f"B {end}",
                                    active + ":",
                                ]
                            out += [f"VMOV {lane(data, i, bits)}, {{tmp}}"]
                            if op == "VGETEXP":
                                out += [
                                    f"UBFX ${f}, {{tmp}}, ${b}, {{tmp}}",
                                    f"SUB ${bias}, {{tmp}}, {{tmp}}",
                                    f"SCVTF{ft} {{tmp}}, {{fp}}",
                                    fp_move("{fp}", "{tmp}", bits),
                                ]
                            elif op == "VGETMANT":
                                out += [f"MOVD ${bias}, {{tmp2}}"]
                                if n & 3 == 1:
                                    out += [
                                        f"UBFX ${f}, {{tmp}}, $1, {{tmp3}}",
                                        "EOR $1, {tmp3}, {tmp3}",
                                        "SUB {tmp3}, {tmp2}, {tmp2}",
                                    ]
                                elif n & 3 == 2:
                                    out += ["SUB $1, {tmp2}, {tmp2}"]
                                elif n & 3 == 3:
                                    out += [
                                        f"UBFX ${f - 1}, {{tmp}}, $1, {{tmp3}}",
                                        "SUB {tmp3}, {tmp2}, {tmp2}",
                                    ]
                                out += [f"BFI ${f}, {{tmp2}}, ${b}, {{tmp}}"]
                                if n & 4:
                                    out += [f"UBFX $0, {{tmp}}, ${bits - 1}, {{tmp}}"]
                            elif op == "VRANGE":
                                out += [
                                    f"VMOV {lane(second, i, bits)}, {{tmp2}}",
                                    f"UBFX $0, {{tmp}}, ${bits - 1}, {{tmp3}}",
                                    f"UBFX $0, {{tmp2}}, ${bits - 1}, {{tmp4}}",
                                ]
                                if n & 3 < 2:
                                    out += [
                                        fp_move("{tmp}", "{fp}", bits),
                                        fp_move("{tmp2}", "{fp2}", bits),
                                        f"FCMP{ft} {{fp}}, {{fp2}}",
                                    ]
                                    cond = "GT" if n & 1 else "MI"
                                else:
                                    out += ["CMP {tmp3}, {tmp4}"]
                                    cond = "HI" if n & 1 else "LO"
                                out += [f"CSEL {cond}, {{tmp2}}, {{tmp}}, {{tmp}}"]
                                mode = (n >> 2) & 3
                                if mode != 1:
                                    out += [f"UBFX $0, {{tmp}}, ${bits - 1}, {{tmp}}"]
                                    if mode == 0:
                                        out += [
                                            f"AND ${1 << (bits - 1)}, {{tmp2}}, {{tmp2}}",
                                            "ORR {tmp2}, {tmp}, {tmp}",
                                        ]
                                    if mode == 3:
                                        out += [f"ORR ${1 << (bits - 1)}, {{tmp}}, {{tmp}}"]
                            elif op == "VFIXUPIMM":
                                # Determine the class of X using exponent/fraction/sign without FP exceptions.
                                lab = "{label}_fix" + str(i)
                                out += [
                                    "MOVD {tmp}, {tmp4}",
                                    f"VMOV {lane(second, i, 32)}, {{tmp}}",
                                    "UBFX $0, {tmp}, $31, {tmp2}",
                                    "MOVD $2139095040, {tmp3}",
                                    "CMP {tmp3}, {tmp2}",
                                    f"BHI {lab}_nan",
                                    f"BEQ {lab}_inf",
                                    f"CBZ {{tmp2}}, {lab}_zero",
                                    "MOVD $1065353216, {tmp3}",
                                    "CMP {tmp3}, {tmp}",
                                    f"BEQ {lab}_one",
                                    "MOVD $7, {tmp3}",
                                    f"TBZ $31, {{tmp}}, {lab}_lut",
                                    "MOVD $6, {tmp3}",
                                    f"B {lab}_lut",
                                    lab + "_nan:",
                                    "MOVD $0, {tmp3}",
                                    f"TBNZ $22, {{tmp}}, {lab}_lut",
                                    "MOVD $1, {tmp3}",
                                    f"B {lab}_lut",
                                    lab + "_inf:",
                                    "MOVD $5, {tmp3}",
                                    f"TBZ $31, {{tmp}}, {lab}_lut",
                                    "MOVD $4, {tmp3}",
                                    f"B {lab}_lut",
                                    lab + "_zero:",
                                    "MOVD $2, {tmp3}",
                                    f"B {lab}_lut",
                                    lab + "_one:",
                                    "MOVD $3, {tmp3}",
                                    lab + "_lut:",
                                    "LSL $2, {tmp3}, {tmp3}",
                                    "LSR {tmp3}, {tmp4}, {tmp3}",
                                    "AND $15, {tmp3}, {tmp3}",
                                    f"CBNZ {{tmp3}}, {lab}_nonzero",
                                    f"VMOV {lane(dst, i, 32)}, {{tmp}}",
                                    f"B {end}",
                                    lab + "_nonzero:",
                                    "CMP $1, {tmp3}",
                                    f"BEQ {end}",
                                    "CMP $6, {tmp3}",
                                    f"BNE {lab}_const",
                                    "AND $2147483648, {tmp}, {tmp}",
                                    "ORR $2139095040, {tmp}, {tmp}",
                                    f"B {end}",
                                    lab + "_const:",
                                ]
                                for response, k in {
                                    4: 0xFF800000,
                                    5: 0x7F800000,
                                    7: 0x80000000,
                                    8: 0,
                                    9: 0xBF800000,
                                    10: 0x3F800000,
                                    11: 0x3F000000,
                                    12: 0x42B40000,
                                    14: 0x7F7FFFFF,
                                    15: 0xFF7FFFFF,
                                }.items():
                                    out += [
                                        f"CMP ${response}, {{tmp3}}",
                                        f"MOVD ${k}, {{tmp2}}",
                                        "CSEL EQ, {tmp2}, {tmp}, {tmp}",
                                    ]
                            else:
                                out += round_grid(i, n, bits, op == "VREDUCE")
                            out += [end + ":", f"VMOV {{tmp}}, {result(i, bits)}"]
                        return out + commit(dst, g)

                    name = opname + suffix + (".Z" if zeroing else "")
                    add(rule, name, inputs, code, state + (" mask_registers" if masked else ""))


def portable_go_vectors(code):
    """Use upstream-compatible forms for ASIMD operations with vendor-specific Plan 9 names."""
    import re

    result = []
    for line in code:
        name, sep, args = line.partition(" ")
        if name not in {
            "VBIC",
            "VCMGT",
            "VSMIN",
            "VSMAX",
            "VABS",
            "VURHADD",
            "VSQADD",
            "VUQADD",
            "VSQSUB",
            "VUQSUB",
            "VFADD",
            "VFSUB",
            "VFMUL",
            "VFDIV",
            "VFSQRT",
        }:
            result.append(line)
            continue
        ops = args.split(", ")
        if name == "VBIC":
            result.extend(
                [
                    "VMOVI $255, {vec7}.B16",
                    f"VEOR {ops[0]}, {{vec7}}.B16, {{vec7}}.B16",
                    f"VAND {{vec7}}.B16, {ops[1]}, {ops[2]}",
                ]
            )
            continue
        if name == "VURHADD":
            a, b, d = ops
            arrangement = a.split(".")[-1]
            result.extend(
                [
                    f"VEOR {a}, {b}, {{vec7}}.{arrangement}",
                    f"VUSHR $1, {{vec7}}.{arrangement}, {{vec7}}.{arrangement}",
                    f"VORR {a}, {b}, {{vec8}}.{arrangement}",
                    f"VSUB {{vec7}}.{arrangement}, {{vec8}}.{arrangement}, {d}",
                ]
            )
            continue
        shaped = [re.fullmatch(r"(\{[A-Za-z0-9_]+\})\.([BHSD])([0-9]+)", operand) for operand in ops]
        if not all(shaped):
            raise ValueError("invalid fixed-width vector arrangement: " + line)
        size = shaped[0][2]
        bits = {"B": 8, "H": 16, "S": 32, "D": 64}[size]
        for i in range(int(shaped[0][3])):
            registers = [f"{operand[1]}.{size}[{i}]" for operand in shaped]
            result.append(f"VMOV {registers[0]}, {{tmp}}")
            if len(registers) == 3:
                result.append(f"VMOV {registers[1]}, {{tmp2}}")
            if name.startswith("VF"):
                result.append(fp_move("{tmp}", "{fp}", bits))
                if len(registers) == 3:
                    result += [fp_move("{tmp2}", "{fp2}", bits), name[1:] + size + " {fp}, {fp2}, {fp}"]
                else:
                    result.append("FSQRT" + size + " {fp}, {fp}")
                result.append(fp_move("{fp}", "{tmp}", bits))
            else:
                signed = name.startswith("VS") or name in ("VCMGT", "VABS")
                if signed:
                    result.append(f"SBFX $0, {{tmp}}, ${bits}, {{tmp}}")
                    if len(registers) == 3:
                        result.append(f"SBFX $0, {{tmp2}}, ${bits}, {{tmp2}}")
                if name == "VABS":
                    result += ["CMP $0, {tmp}", "CNEG MI, {tmp}, {tmp}"]
                elif name in ("VCMGT", "VSMIN", "VSMAX"):
                    result.append("CMP {tmp}, {tmp2}")
                    if name == "VCMGT":
                        result += ["CSET GT, {tmp}", "NEG {tmp}, {tmp}"]
                    else:
                        result.append(
                            "CSEL " + ("LT" if name == "VSMIN" else "GT") + ", {tmp2}, {tmp}, {tmp}"
                        )
                else:
                    low = -(1 << (bits - 1)) if signed else 0
                    high = (1 << (bits - int(signed))) - 1
                    result += [
                        ("ADD" if name.endswith("ADD") else "SUB") + " {tmp}, {tmp2}, {tmp}",
                        f"MOVD ${low}, {{tmp2}}",
                        "CMP {tmp2}, {tmp}",
                        "CSEL LT, {tmp2}, {tmp}, {tmp}",
                        f"MOVD ${high}, {{tmp2}}",
                        "CMP {tmp2}, {tmp}",
                        "CSEL GT, {tmp2}, {tmp}, {tmp}",
                    ]
            result.append(f"VMOV {{tmp}}, {registers[-1]}")
    return result


def add_masked_moves(add):
    for shape, groups in (("ex", 1), ("ey", 2), ("ez", 4)):
        for bits, suffix in ((32, "32"), (64, "64")):
            op = "VMOVDQU" + suffix
            ld, st = ("MOVWU", "MOVW") if bits == 32 else ("MOVD", "MOVD")
            for mem in ("mem", "idx"):
                address = (
                    ["ADD {idx}<<{shift}, {base}, {tmp2}", "ADD ${disp}, {tmp2}, {tmp2}"]
                    if mem == "idx"
                    else ["MOVD {base}, {tmp2}", "ADD ${disp}, {tmp2}, {tmp2}"]
                )
                for load in (True, False):
                    for masked, zero in (
                        ((False, False), (True, False), (True, True))
                        if load
                        else ((False, False), (True, False))
                    ):
                        dest = "c" if masked else "b"
                        args = (
                            (mem + (" kx " if masked else " ") + shape)
                            if load
                            else (shape + (" kx " if masked else " ") + mem)
                        )
                        out = list(address)
                        for i in range(groups * 128 // bits):
                            done = f"{{label}}_lane{i}"
                            element = f"{i * (bits // 8)}({{tmp2}})"
                            if masked:
                                if load:
                                    out.append(
                                        "MOVD ZR, {tmp}" if zero else f"VMOV {lane(dest, i, bits)}, {{tmp}}"
                                    )
                                out.append(f"TBZ ${i}, {{b}}, {done}")
                            if load:
                                out.append(f"{ld} {element}, {{tmp}}")
                            else:
                                out += [f"VMOV {lane('a', i, bits)}, {{tmp}}", f"{st} {{tmp}}, {element}"]
                            if masked:
                                out.append(done + ":")
                            if load:
                                out.append(f"VMOV {{tmp}}, {result(i, bits)}")
                        if load:
                            out += commit(dest, groups)
                        add(
                            "V116",
                            op + (".Z" if zero else ""),
                            args,
                            out,
                            SIMD
                            + " ordinary_memory no_observable_partial_fault"
                            + (" mask_registers" if masked else ""),
                        )
            for zeroing in (False, True):

                def masked_lane(i):
                    return [
                        "MOVD ZR, {tmp}" if zeroing else f"VMOV {lane('c', i, bits)}, {{tmp}}",
                        f"TBZ ${i}, {{b}}, {{label}}_lane{i}",
                        f"VMOV {lane('a', i, bits)}, {{tmp}}",
                        f"{{label}}_lane{i}:",
                        f"VMOV {{tmp}}, {result(i, bits)}",
                    ]

                add(
                    "V116",
                    op + (".Z" if zeroing else ""),
                    shape + " kx " + shape,
                    all_lanes(groups, bits, masked_lane, "c"),
                    SIMD + " mask_registers",
                )
