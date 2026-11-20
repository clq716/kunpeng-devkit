"""XMM lane expansions. Compute selection immediates when binding the actual source."""

SIMD = "asimd_available upper_state_contract"
NZCV = SIMD + " outputs_contract"
ZERO = "VEOR {vec}.B16, {vec}.B16, {vec}.B16"


def vmov(src, lane, i, dst, dest_lane, j):
    return f"VMOV {src}.{lane}[{i}], {dst}.{dest_lane}[{j}]"


def store(dst):
    return "VMOV {vec}.B16, " + dst + ".B16"


def align(n, low, high, dst):
    result = [ZERO]
    for index in range(16):
        position = n + index
        if position < 32:
            result.append(vmov(low if position < 16 else high, "B", position % 16, "{vec}", "B", index))
    return result + [store(dst)]


def blend(n, lane, width, lhs, rhs, dst):
    return [vmov(rhs if n & (1 << i) else lhs, lane, i, "{vec}", lane, i) for i in range(128 // width)] + [
        store(dst)
    ]


def horizontal(op, lane, width, lhs, rhs, dst, saturate=False):
    lines = []
    count = 128 // width
    for pos in range(count):
        src = lhs if pos < count // 2 else rhs
        start = 2 * (pos % (count // 2))
        lines.extend([f"VMOV {src}.{lane}[{start}], {{tmp}}", f"VMOV {src}.{lane}[{start + 1}], {{tmp2}}"])
        if saturate:
            lines.extend(["SXTH {tmp}, {tmp}", "SXTH {tmp2}, {tmp2}"])
        lines.append(op + " {tmp2}, {tmp}, {tmp}")
        if saturate:
            lines.extend(
                [
                    "MOVD $32767, {tmp2}",
                    "CMP {tmp2}, {tmp}",
                    "CSEL GT, {tmp2}, {tmp}, {tmp}",
                    "MOVD $-32768, {tmp2}",
                    "CMP {tmp2}, {tmp}",
                    "CSEL LT, {tmp2}, {tmp}, {tmp}",
                ]
            )
        lines.append(f"VMOV {{tmp}}, {{vec}}.{lane}[{pos}]")
    return lines + [store(dst)]


def sign_or_mulhr(op, lane, bits, lhs, rhs, dst):
    lines = []
    for i in range(128 // bits):
        lines.extend(
            [
                f"VMOV {lhs}.{lane}[{i}], {{tmp}}",
                f"VMOV {rhs}.{lane}[{i}], {{tmp2}}",
                f"SBFX $0, {{tmp2}}, ${bits}, {{tmp2}}",
            ]
        )
        if op == "SIGN":
            lines.extend(
                [
                    "NEG {tmp}, {tmp3}",
                    "CMP $0, {tmp2}",
                    "CSEL LT, {tmp3}, {tmp}, {tmp}",
                    "CSEL EQ, ZR, {tmp}, {tmp}",
                ]
            )
        else:
            lines.extend(
                [
                    "SXTH {tmp}, {tmp}",
                    "MUL {tmp2}, {tmp}, {tmp}",
                    "ADD $16384, {tmp}, {tmp}",
                    "ASR $15, {tmp}, {tmp}",
                ]
            )
        lines.append(f"VMOV {{tmp}}, {{vec}}.{lane}[{i}]")
    return lines + [store(dst)]


def packed_shift(op, lane, width, variable, data, counts, dst):
    lines = []
    for i in range(128 // width):
        amount = f"{counts}.{lane}[{i}]" if variable else f"{counts}.D[0]"
        lines.extend([f"VMOV {data}.{lane}[{i}], {{tmp}}", f"VMOV {amount}, {{tmp2}}"])
        if op == "ASR":
            lines.extend([f"SBFX $0, {{tmp}}, ${width}, {{tmp}}", "ASR $63, {tmp}, {tmp3}"])
        lines.extend(
            [
                op + " {tmp2}, {tmp}, {tmp}",
                f"CMP ${width}, {{tmp2}}",
                "CSEL LO, {tmp}, " + ("{tmp3}" if op == "ASR" else "ZR") + ", {tmp}",
                f"VMOV {{tmp}}, {{vec}}.{lane}[{i}]",
            ]
        )
    return lines + [store(dst)]


def absdiff(lhs, rhs, dst, multiple=None):
    lines = []
    for i in range(2 if multiple is None else 8):
        lines.append("MOVD ZR, {tmp3}")
        for j in range(8 if multiple is None else 4):
            a = i * 8 + j if multiple is None else 4 * ((multiple >> 2) & 1) + i + j
            b = i * 8 + j if multiple is None else 4 * (multiple & 3) + j
            lines.extend(
                [
                    f"VMOV {lhs}.B[{a}], {{tmp}}",
                    f"VMOV {rhs}.B[{b}], {{tmp2}}",
                    "SUBS {tmp2}, {tmp}, {tmp}",
                    "CNEG LT, {tmp}, {tmp}",
                    "ADD {tmp}, {tmp3}",
                ]
            )
        lines.append("VMOV {tmp3}, {vec}." + ("D" if multiple is None else "H") + f"[{i}]")
    return lines + [store(dst)]


def add_lane_forms(add):
    for op, lane, mov in (("MOVSS", "S", "MOVWU"), ("MOVSD", "D", "MOVD")):
        add("V05", op, "x x", vmov("{a}", lane, 0, "{b}", lane, 0), SIMD)
        add(
            "V05",
            op,
            "mem x",
            [mov + " {a}, {tmp}", ZERO, f"VMOV {{tmp}}, {{vec}}.{lane}[0]", store("{b}")],
            SIMD + " ordinary_memory",
        )
        add(
            "V05",
            op,
            "x mem",
            [f"VMOV {{a}}.{lane}[0], {{tmp}}", ("MOVW" if lane == "S" else mov) + " {tmp}, {b}"],
            SIMD + " ordinary_memory",
        )
        add(
            "V05",
            "V" + op,
            "x x x",
            ["VMOV {b}.B16, {vec}.B16", vmov("{a}", lane, 0, "{vec}", lane, 0), store("{c}")],
            SIMD,
        )
    for op in ("MOVQ", "VMOVQ"):
        add("V06", op, "x g", "VMOV {a}.D[0], {b}", SIMD)
        add("V06", op, "g x", [ZERO, "VMOV {a}, {vec}.D[0]", store("{b}")], SIMD)
        add("V06", op, "x x", [ZERO, vmov("{a}", "D", 0, "{vec}", "D", 0), store("{b}")], SIMD)
    for full, lane, i in (("MOVHPS", "D", 1), ("MOVHPD", "D", 1), ("MOVLPS", "D", 0), ("MOVLPD", "D", 0)):
        add(
            "V55",
            full,
            "mem x",
            ["MOVD {a}, {tmp}", f"VMOV {{tmp}}, {{b}}.{lane}[{i}]"],
            SIMD + " ordinary_memory",
        )
        add(
            "V55",
            full,
            "x mem",
            [f"VMOV {{a}}.{lane}[{i}], {{tmp}}", "MOVD {tmp}, {b}"],
            SIMD + " ordinary_memory",
        )
    for a, b, sa, sb in (
        ("B", "H", 8, 16),
        ("B", "S", 8, 32),
        ("B", "D", 8, 64),
        ("H", "S", 16, 32),
        ("H", "D", 16, 64),
        ("S", "D", 32, 64),
    ):
        suffix = {8: "B", 16: "W", 32: "D", 64: "Q"}[sa] + {16: "W", 32: "D", 64: "Q"}[sb]
        for ext in ("ZX", "SX"):
            lines = []
            for i in range(128 // sb):
                lines.append(f"VMOV {{a}}.{a}[{i}], {{tmp}}")
                if ext == "SX":
                    lines.append(f"SBFX $0, {{tmp}}, ${sa}, {{tmp}}")
                lines.append(f"VMOV {{tmp}}, {{vec}}.{b}[{i}]")
            for prefix in ("", "V"):
                add("V20", prefix + "PMOV" + ext + suffix, "x x", lines + [store("{b}")], SIMD)
    for prefix, types, src, old, dst in (
        ("", "x x", "{a}", "{b}", "{b}"),
        ("V", "x x x", "{a}", "{b}", "{c}"),
    ):
        add(
            "V21",
            prefix + "PSHUFB",
            types,
            [
                "VMOVI $143, {vec}.B16",
                "VAND {vec}.B16, " + src + ".B16, {vec}.B16",
                f"VTBL {{vec}}.B16, [{old}.B16], {dst}.B16",
            ],
            SIMD,
        )
        add(
            "V23",
            prefix + "PALIGNR",
            "u8 " + types,
            lambda n, lo="{b}", hi="{c}", dst=("{c}" if not prefix else "{d}"): align(n, lo, hi, dst),
            SIMD,
        )
        for legacy, lane, bits in (
            ("PBLENDW", "H", 16),
            ("BLENDPS", "S", 32),
            ("BLENDPD", "D", 64),
            ("PBLENDD", "S", 32),
        ):
            if legacy == "PBLENDD" and not prefix:
                continue
            add(
                "V72" if legacy == "PBLENDD" else "V25",
                prefix + legacy,
                "u8 " + types,
                lambda n, l=lane, w=bits, d=("{c}" if not prefix else "{d}"): blend(
                    n, l, w, "{c}", "{b}", d
                ),
                SIMD,
            )
        add(
            "V44",
            prefix + "PCLMULQDQ",
            "u8 " + types,
            lambda n, d=("{c}" if not prefix else "{d}"): [
                vmov("{c}", "D", n & 1, "{vec}", "D", 0),
                vmov("{b}", "D", (n >> 4) & 1, "{vec2}", "D", 0),
                f"VPMULL {{vec}}.D1, {{vec2}}.D1, {d}.Q1",
            ],
            SIMD + " pmull_available",
        )
        for label, lane, width in (("W", "H", 16), ("D", "S", 32)):
            for opname, ident, arm in (("PHADD", "V46", "ADD"), ("PHSUB", "V47", "SUB")):
                add(
                    ident, prefix + opname + label, types, horizontal(arm, lane, width, old, src, dst), SIMD
                )
            if width == 16:
                for op, arm in (("PHADDSW", "ADD"), ("PHSUBSW", "SUB")):
                    add("V48", prefix + op, types, horizontal(arm, lane, width, old, src, dst, True), NZCV)
        add("V50", prefix + "PSADBW", types, absdiff(old, src, dst), NZCV)
        add(
            "V51",
            prefix + "MPSADBW",
            "u8 " + types,
            lambda n, d=("{c}" if not prefix else "{d}"): absdiff("{c}", "{b}", d, n),
            NZCV,
        )
        for suf, lane, width in (("B", "B", 8), ("W", "H", 16), ("D", "S", 32)):
            add(
                "V52",
                prefix + "PSIGN" + suf,
                types,
                sign_or_mulhr("SIGN", lane, width, old, src, dst),
                NZCV,
            )
        add("V53", prefix + "PMULHRSW", types, sign_or_mulhr("MUL", "H", 16, old, src, dst), SIMD)
        for suffix, lane, width in (("W", "H", 16), ("L", "S", 32), ("Q", "D", 64)):
            for op, arm in (("PSLL", "LSL"), ("PSRL", "LSR"), ("PSRA", "ASR")):
                if arm == "ASR" and width == 64:
                    continue
                add(
                    "V29",
                    prefix + op + suffix,
                    types,
                    packed_shift(arm, lane, width, False, old, src, dst),
                    NZCV,
                )
                if prefix and width in (32, 64):
                    vop = prefix + op + "V" + ("D" if width == 32 else "Q")
                    add("V30", vop, types, packed_shift(arm, lane, width, True, old, src, dst), NZCV)
    for opcode, width, lane in (("MOVMSKPS", 32, "S"), ("MOVMSKPD", 64, "D"), ("PMOVMSKB", 8, "B")):
        lines = ["MOVD ZR, {b}"]
        for i in range(128 // width):
            lines.extend(
                [
                    f"VMOV {{a}}.{lane}[{i}], {{tmp}}",
                    f"UBFX ${width - 1}, {{tmp}}, $1, {{tmp}}",
                    f"ORR {{tmp}}<<{i}, {{b}}, {{b}}",
                ]
            )
        for prefix in ("", "V"):
            add("V26", prefix + opcode, "x g", lines, SIMD)
    ptest = ["VAND {a}.B16, {b}.B16, {vec}.B16", "VBIC {b}.B16, {a}.B16, {vec2}.B16"]
    for vec, flag in (("{vec}", "ZF"), ("{vec2}", "CF")):
        ptest.extend(
            [
                f"VMOV {vec}.D[0], {{tmp}}",
                f"VMOV {vec}.D[1], {{tmp2}}",
                "ORR {tmp}, {tmp2}",
                "CMP $0, {tmp2}",
                "CSET EQ, {" + flag + "}",
            ]
        )
    for flag in ("OF", "AF", "PF", "SF"):
        ptest.append("MOVD ZR, {" + flag + "}")
    for op in ("PTEST", "VPTEST"):
        add("V27", op, "x x", ptest, NZCV + " virtual_flags")
    for op in ("PSLLO", "PSRLO", "PSLLDQ", "PSRLDQ", "VPSLLDQ", "VPSRLDQ"):
        left = op.startswith(("PSLL", "VPSLL"))

        def shiftbytes(n, left=left, target="{c}" if op.startswith("V") else "{b}"):
            code = [ZERO]
            for i in range(16):
                j = i - n if left else i + n
                if 0 <= j < 16:
                    code.append(vmov("{b}", "B", j, "{vec}", "B", i))
            return code + [store(target)]

        add("V31", op, "u8 x x" if op.startswith("V") else "u8 x", shiftbytes, SIMD)
    for suf, lane, width in (("B", "B", 8), ("W", "H", 16), ("D", "S", 32), ("Q", "D", 64)):
        for prefix in ("", "V"):
            add(
                "V32",
                prefix + "PEXTR" + suf,
                "u8 x g",
                lambda n, l=lane, w=width: [f"VMOV {{b}}.{l}[{n % (128 // w)}], {{c}}"],
                SIMD,
            )

            def insert(n, l=lane, w=width, v=bool(prefix)):
                return [
                    "VMOV {c}.B16, {vec}.B16",
                    f"VMOV {{b}}, {{vec}}.{l}[{n % (128 // w)}]",
                    store("{d}" if v else "{c}"),
                ]

            add("V32", prefix + "PINSR" + suf, "u8 g x" + (" x" if prefix else ""), insert, SIMD)
    for prefix in ("", "V"):
        add("V59", prefix + "EXTRACTPS", "u8 x g", lambda n: [f"VMOV {{b}}.S[{n & 3}], {{c}}"], SIMD)
        add(
            "V59",
            prefix + "EXTRACTPS",
            "u8 x mem",
            lambda n: [f"VMOV {{b}}.S[{n & 3}], {{tmp}}", "MOVW {tmp}, {c}"],
            SIMD + " ordinary_memory",
        )

        def insertps(n, v=bool(prefix)):
            lines = ["VMOV {c}.B16, {vec}.B16", vmov("{b}", "S", (n >> 6) & 3, "{vec}", "S", (n >> 4) & 3)]
            for i in range(4):
                if n & (1 << i):
                    lines.append(f"VMOV ZR, {{vec}}.S[{i}]")
            return lines + [store("{d}" if v else "{c}")]

        add("V58", prefix + "INSERTPS", "u8 x x" + (" x" if prefix else ""), insertps, SIMD)
    minimum = [ZERO, "VMOV {a}.H[0], {tmp}", "MOVD ZR, {tmp2}"]
    for i in range(1, 8):
        minimum.extend(
            [
                f"VMOV {{a}}.H[{i}], {{tmp3}}",
                f"MOVD ${i}, {{tmp4}}",
                "CMP {tmp}, {tmp3}",
                "CSEL LO, {tmp4}, {tmp2}, {tmp2}",
                "CSEL LO, {tmp3}, {tmp}, {tmp}",
            ]
        )
    for op in ("PHMINPOSUW", "VPHMINPOSUW"):
        add(
            "V49",
            op,
            "x x",
            minimum + ["VMOV {tmp}, {vec}.H[0]", "VMOV {tmp2}, {vec}.H[1]", store("{b}")],
            NZCV,
        )
    add_packed_forms(add)
    add_move_shuffle_forms(add)


def compact_memory(expand, count, bits, zero, memory):
    """Pack/unpack through an incrementing cursor; never read an inactive source lane."""
    from plan9_atoms_wide import lane

    kind = {8: "B", 16: "H", 32: "S", 64: "D"}[bits]
    load = {8: "MOVBU", 16: "MOVHU", 32: "MOVWU", 64: "MOVD"}[bits]
    mov = {8: "MOVB", 16: "MOVH", 32: "MOVW", 64: "MOVD"}[bits]
    stride = bits // 8
    if memory:
        lines = ["MOVD {base}, {tmp2}", "ADD ${disp}, {tmp2}, {tmp2}"]
    else:
        lines = ["MOVD ${slot}, {tmp2}"]
        # Capture the compact source (expand) or old destination (compress)
        # before changing it. This also handles a self-aliased X/Y/Z operand.
        for i in range(count):
            if not expand and zero:
                value = "ZR"
            else:
                lines.append("VMOV " + lane("a" if expand else "c", i, bits) + ", {tmp}")
                value = "{tmp}"
            lines.append(f"{mov} {value}, {i * stride}({{tmp2}})")
    for i in range(count):
        inactive = f"{{label}}_skip{i}"
        lines.append(f"TBZ ${i}, {{b}}, {inactive}")
        if expand:
            lines.extend([f"{load} ({{tmp2}}), {{tmp}}", "VMOV {tmp}, " + lane("c", i, bits)])
        else:
            lines.extend(["VMOV " + lane("a", i, bits) + ", {tmp}", f"{mov} {{tmp}}, ({{tmp2}})"])
        lines.append(f"ADD ${stride}, {{tmp2}}")
        if expand and zero:
            lines.extend(
                [
                    f"B {{label}}_done{i}",
                    inactive + ":",
                    "VMOV ZR, " + lane("c", i, bits),
                    f"{{label}}_done{i}:",
                ]
            )
        else:
            lines.append(inactive + ":")
    if not memory and not expand:
        lines.append("MOVD ${slot}, {tmp2}")
        for i in range(count):
            lines.extend([f"{load} {i * stride}({{tmp2}}), {{tmp}}", "VMOV {tmp}, " + lane("c", i, bits)])
    return lines


def add_packed_forms(add):
    from plan9_atoms_wide import lane, result, commit
    from itertools import product

    for vex in (False, True):
        for shape, groups in [("x", 1), ("y", 2)] if vex else [("x", 1)]:
            for opcode, width, mode in (
                ("PMULLW", 16, "low"),
                ("PMULLD", 32, "low"),
                ("PMULHW", 16, "high-signed"),
                ("PMULHUW", 16, "high"),
                ("PMULULQ", 32, "even"),
                ("PMULDQ", 32, "even-signed"),
                ("PMADDWL", 16, "pair"),
                ("PMADDUBSW", 8, "sat-pair"),
            ):
                bits = 2 * width if mode in ("even", "even-signed", "pair", "sat-pair") else width
                lines = []
                for i in range(128 * groups // bits):
                    signed = mode in ("pair", "even-signed", "high-signed")

                    def product_at(index):
                        seq = [
                            f"VMOV {lane('b', index, width)}, {{tmp}}",
                            f"VMOV {lane('a', index, width)}, {{tmp2}}",
                        ]
                        if signed:
                            seq.append(f"SBFX $0, {{tmp}}, ${width}, {{tmp}}")
                        if signed or mode == "sat-pair":
                            seq.append(f"SBFX $0, {{tmp2}}, ${width}, {{tmp2}}")
                        return seq + ["MUL {tmp2}, {tmp}, {tmp}"]

                    lines.extend(product_at(i * bits // width))
                    if mode in ("pair", "sat-pair"):
                        lines += ["MOVD {tmp}, {tmp3}"] + product_at(2 * i + 1) + ["ADD {tmp3}, {tmp}"]
                        if mode == "sat-pair":
                            lines += [
                                "MOVD $32767, {tmp2}",
                                "CMP {tmp2}, {tmp}",
                                "CSEL GT, {tmp2}, {tmp}, {tmp}",
                                "MOVD $-32768, {tmp2}",
                                "CMP {tmp2}, {tmp}",
                                "CSEL LT, {tmp2}, {tmp}, {tmp}",
                            ]
                    if mode.startswith("high"):
                        lines.append(f"LSR ${width}, {{tmp}}, {{tmp}}")
                    lines.append(f"VMOV {{tmp}}, {result(i, bits)}")
                add(
                    "V17",
                    ("V" if vex else "") + opcode,
                    " ".join([shape] * (3 if vex else 2)),
                    lines + commit("c" if vex else "b", groups),
                    NZCV if mode == "sat-pair" else SIMD,
                )
    for shape, groups in (("x", 1), ("y", 2)):
        for opcode, width in (("VPERMILPS", 32), ("VPERMILPD", 64), ("VPERMQ", 64)):
            if opcode == "VPERMQ" and groups != 2:
                continue

            def permute(n, w=width, g=groups, op=opcode):
                seq = []
                for i in range(128 * g // w):
                    if op == "VPERMQ":
                        j = (n >> (2 * i)) & 3
                    elif w == 64:
                        j = i // 2 * 2 + ((n >> i) & 1)
                    else:
                        j = i // 4 * 4 + ((n >> (2 * (i % 4))) & 3)
                    seq.append(f"VMOV {lane('b', j, w)}, {result(i, w)}")
                return seq + commit("c", g)

            add("V24", opcode, "u8 " + shape + " " + shape, permute, SIMD)
    for opcode in ("VPERM2I128", "VPERM2F128"):

        def pick128(n):
            lines = []
            for i in range(2):
                index = (n >> (4 * i)) & 15
                target = "{vec2}" if i else "{vec}"
                if index & 8:
                    lines.append(f"VEOR {target}.B16, {target}.B16, {target}.B16")
                else:
                    src = "{" + ("b" if index & 2 else "c") + str(index & 1) + "}"
                    lines.append(f"VMOV {src}.B16, {target}.B16")
            return lines + commit("d", 2)

        add("V24", opcode, "u8 y y y", pick128, SIMD)
    # VPERMD has an eight-element table in one 256-bit source.
    perm = []
    for i in range(8):
        perm.extend([f"VMOV {lane('b', i, 32)}, {{tmp}}", "AND $7, {tmp}, {tmp}"])
        for j in range(8):
            perm.append(f"VMOV {lane('a', j, 32)}, {{tmp2}}")
            if j == 0:
                perm.append("MOVD {tmp2}, {tmp3}")
            else:
                perm.extend([f"CMP ${j}, {{tmp}}", "CSEL EQ, {tmp2}, {tmp3}, {tmp3}"])
        perm.append(f"VMOV {{tmp3}}, {result(i, 32)}")
    add("V24", "VPERMD", "y y y", perm + commit("c", 2), NZCV)
    for shape, groups in (("ex", 1), ("ey", 2), ("ez", 4)):
        for bits, suf in ((8, "B"), (16, "W"), (32, "D"), (64, "Q")):
            for expand, zero in product((False, True), repeat=2):
                suffixes = ["VP" + ("EXPAND" if expand else "COMPRESS") + suf]
                if bits >= 32:
                    suffixes += [
                        "V" + ("EXPAND" if expand else "COMPRESS") + ("PS" if bits == 32 else "PD")
                    ]
                for memory in (False, True):
                    if zero and memory and not expand:
                        continue
                    args = (
                        ("mem" if expand and memory else shape)
                        + " kx "
                        + ("mem" if not expand and memory else shape)
                    )
                    code = compact_memory(expand, groups * 128 // bits, bits, zero, memory)
                    conditions = (
                        SIMD
                        + " mask_registers "
                        + ("ordinary_memory" if memory else "private_full_vector_spill")
                    )
                    for op in suffixes:
                        add("V80" if expand else "V79", op + (".Z" if zero else ""), args, code, conditions)
        for op, ident in (("VPMULTISHIFTQB", "V85"), ("VGF2P8MULB", "V88")):
            for masked, zero in ((False, False), (True, False), (True, True)):
                lines = []
                dst = "d" if masked else "c"
                for i in range(16 * groups):
                    if masked:
                        lines += [
                            ("MOVD ZR, {tmp}" if zero else f"VMOV {lane(dst, i, 8)}, {{tmp}}"),
                            f"TBZ ${i}, {{c}}, {{label}}_skip{i}",
                        ]
                    if op == "VPMULTISHIFTQB":
                        lines += [
                            f"VMOV {lane('a', i // 8, 64)}, {{tmp}}",
                            f"VMOV {lane('b', i, 8)}, {{tmp2}}",
                            "ROR {tmp2}, {tmp}, {tmp}",
                        ]
                    else:
                        lines += [
                            f"VMOV {lane('a', i, 8)}, {{tmp3}}",
                            f"VMOV {lane('b', i, 8)}, {{tmp2}}",
                            "MOVD ZR, {tmp}",
                        ]
                        for _ in range(8):
                            lines += [
                                "AND $1, {tmp2}, {tmp4}",
                                "NEG {tmp4}, {tmp4}",
                                "AND {tmp3}, {tmp4}",
                                "EOR {tmp4}, {tmp}",
                                "UBFX $7, {tmp3}, $1, {tmp4}",
                                "NEG {tmp4}, {tmp4}",
                                "MOVD $27, {tmp5}",
                                "AND {tmp5}, {tmp4}",
                                "LSL $1, {tmp3}, {tmp3}",
                                "EOR {tmp4}, {tmp3}",
                                "LSR $1, {tmp2}, {tmp2}",
                            ]
                    if masked:
                        lines.append(f"{{label}}_skip{i}:")
                    lines.append(f"VMOV {{tmp}}, {result(i, 8)}")
                add(
                    ident,
                    op + (".Z" if zero else ""),
                    " ".join([shape, shape] + (["kx"] if masked else []) + [shape]),
                    lines + commit(dst, groups),
                    SIMD + (" mask_registers" if masked else ""),
                )
    for prefix in ("", "V"):
        for shape, grp in [("x", 1), ("y", 2)] if prefix else [("x", 1)]:
            for op in ("MOVNTO", "MOVNTPD", "MOVNTPS", "MOVNTDQA"):
                load = op == "MOVNTDQA"
                seq = ["MOVD {base}, {tmp}", "ADD ${disp}, {tmp}, {tmp}"]
                for i in range(grp):
                    seq.append(
                        (
                            "VLD1 ({tmp}), [{b" + str(i) + "}.B16]"
                            if load
                            else "VST1 [{a" + str(i) + "}.B16], ({tmp})"
                        )
                    )
                    if i + 1 != grp:
                        seq.append("ADD $16, {tmp}")
                srcname = "VMOVNTDQ" if prefix and op == "MOVNTO" else prefix + op
                add(
                    "V117",
                    srcname,
                    "mem " + shape if load else shape + " mem",
                    seq,
                    SIMD + " ordinary_memory nontemporal_hint_discardable",
                )


def add_move_shuffle_forms(add):
    from plan9_atoms_wide import lane, result, commit

    for op in ("MOVD", "VMOVD"):
        add("V06", op, "x g", "VMOV {a}.S[0], {b}", SIMD)
        add("V06", op, "g x", [ZERO, "VMOV {a}, {vec}.S[0]", store("{b}")], SIMD)
        add(
            "V06",
            op,
            "mem x",
            ["MOVWU {a}, {tmp}", ZERO, "VMOV {tmp}, {vec}.S[0]", store("{b}")],
            SIMD + " ordinary_memory",
        )
        add("V06", op, "x mem", ["VMOV {a}.S[0], {tmp}", "MOVW {tmp}, {b}"], SIMD + " ordinary_memory")
    for op, idx in (("VMOVHPS", 1), ("VMOVHPD", 1), ("VMOVLPS", 0), ("VMOVLPD", 0)):
        add(
            "V55",
            op,
            "mem x x",
            ["MOVD {a}, {tmp}", "VMOV {b}.B16, {vec}.B16", f"VMOV {{tmp}}, {{vec}}.D[{idx}]", store("{c}")],
            SIMD + " ordinary_memory",
        )
        add(
            "V55",
            op,
            "x mem",
            [f"VMOV {{a}}.D[{idx}], {{tmp}}", "MOVD {tmp}, {b}"],
            SIMD + " ordinary_memory",
        )
    for op, src, dst in (("VMOVHLPS", 1, 0), ("VMOVLHPS", 0, 1)):
        add(
            "V55",
            op,
            "x x x",
            ["VMOV {b}.B16, {vec}.B16", vmov("{a}", "D", src, "{vec}", "D", dst), store("{c}")],
            SIMD,
        )
    for vex, shape, groups in ((False, "x", 1), (True, "x", 1), (True, "y", 2)):
        for op, w, high in (
            ("PSHUFHW", 16, True),
            ("PSHUFLW", 16, False),
            ("SHUFPD", 64, None),
            ("SHUFPS", 32, None),
        ):

            def shuffle(n, bits=w, half=high, chunks=groups, vex=vex):
                seq = []
                size = 128 // bits
                for i in range(chunks * size):
                    base = i // size * size
                    j = i % size
                    if half is not None:
                        operand = "b"
                        field = (n >> (2 * (j % 4))) & 3
                        index = (j // 4) * 4 + field if (j >= 4) == half else j
                    else:
                        operand = "c" if j < size // 2 else "b"
                        index = (n >> i) & 1 if bits == 64 else (n >> (2 * j)) & 3
                    seq.append(f"VMOV {lane(operand, base + index, bits)}, {result(i, bits)}")
                return seq + commit("d" if vex and half is None else "c", chunks)

            operands = 3 if high is None and vex else 2
            add("V22", ("V" if vex else "") + op, "u8 " + " ".join([shape] * operands), shuffle, SIMD)
        for op, w in (("PBLENDVB", 8), ("BLENDVPS", 32), ("BLENDVPD", 64)):
            if not vex and op != "PBLENDVB":
                continue
            seq = []
            for i in range(128 * groups // w):
                seq.extend(
                    [
                        f"VMOV {lane('a', i, w)}, {{tmp}}",
                        f"VMOV {lane('b', i, w)}, {{tmp2}}",
                        f"VMOV {lane('c', i, w)}, {{tmp3}}",
                        f"TST ${1 << (w - 1)}, {{tmp}}",
                        "CSEL NE, {tmp2}, {tmp3}, {tmp}",
                        f"VMOV {{tmp}}, {result(i, w)}",
                    ]
                )
            args = " ".join([shape] * 4) if vex else "x0 x x"
            add("V25", ("V" if vex else "") + op, args, seq + commit("d" if vex else "c", groups), NZCV)
        if vex:
            for op, w in (("VTESTPS", 32), ("VTESTPD", 64)):
                seq = ["MOVD ZR, {tmp3}", "MOVD ZR, {tmp4}"]
                for i in range(128 * groups // w):
                    seq.extend(
                        [
                            f"VMOV {lane('a', i, w)}, {{tmp}}",
                            f"VMOV {lane('b', i, w)}, {{tmp2}}",
                            "AND {tmp}, {tmp2}, {tmp5}",
                            "ORR {tmp5}, {tmp3}",
                            "BIC {tmp2}, {tmp}, {tmp5}",
                            "ORR {tmp5}, {tmp4}",
                        ]
                    )
                for v, f in (("tmp3", "ZF"), ("tmp4", "CF")):
                    seq.extend([f"TST ${1 << (w - 1)}, {{{v}}}", f"CSET EQ, {{{f}}}"])
                seq.extend(["MOVD ZR, {" + f + "}" for f in ("OF", "AF", "SF", "PF")])
                add("V27", op, shape + " " + shape, seq, NZCV + " virtual_flags")
    add(
        "V117",
        "MOVNTDQ",
        "x mem",
        ["MOVD {base}, {tmp}", "ADD ${disp}, {tmp}, {tmp}", "VST1 [{a}.B16], ({tmp})"],
        SIMD + " ordinary_memory nontemporal_hint_discardable",
    )
