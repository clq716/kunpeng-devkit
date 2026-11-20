"""Masked AVX accesses and permutations across 128-bit register bindings."""

from plan9_vnni import raw_vnni as raw_vnni

from plan9_atoms_wide import SIMD, all_lanes, commit, lane, result, scratch


def _indexed(form_code):
    """Bind the computed address before the first access to this one memory operand."""

    def expand(code):
        if isinstance(code, str):
            code = code.split("; ")
        return [
            line.replace(
                "ADD ${disp}, {base}, {tmp3}",
                "ADD {idx}<<{shift}, {base}, {tmp3}\nADD ${disp}, {tmp3}, {tmp3}",
            ).replace(
                "ADD ${disp}, {base}, {tmp}", "ADD {idx}<<{shift}, {base}, {tmp}\nADD ${disp}, {tmp}, {tmp}"
            )
            for line in code
        ]

    if callable(form_code):
        return lambda imm: [statement for v in expand(form_code(imm)) for statement in v.splitlines()]
    return [statement for v in expand(form_code) for statement in v.splitlines()]


def with_effective_address(add):
    def register(ident, op, args, code, requirements):
        add(ident, op, args, code, requirements)
        if "mem" in args.split():
            add(
                ident,
                op,
                " ".join("idx" if k == "mem" else k for k in args.split()),
                _indexed(code),
                requirements,
            )

    return register


def vex_moves(add):
    # Register slices are allocated individually. Two separate accesses avoid
    # imposing consecutive AArch64 SIMD register numbers on the source binding.
    for op, ident, aligned in (
        ("VMOVDQU", "V04", False),
        ("VMOVDQA", "V04", True),
        ("VMOVUPS", "V04", False),
        ("VMOVUPD", "V71", False),
        ("VMOVAPD", "V71", True),
        ("VMOVAPS", "V71", True),
    ):
        add(ident, op, "y y", [f"VMOV {{a{j}}}.B16, {{b{j}}}.B16" for j in range(2)], SIMD)
        for groups, shape in ((1, "x"), (2, "y")):
            align = f" aligned{groups * 16}" if aligned else ""
            for load in (True, False):
                seq = ["ADD ${disp}, {base}, {tmp}"]
                for j in range(groups):
                    if j:
                        seq.append("ADD $16, {tmp}, {tmp}")
                    if load:
                        seq.append(f"VLD1 ({{tmp}}), [{{b{j}}}.B16]")
                    else:
                        seq.append(f"VST1 [{{a{j}}}.B16], ({{tmp}})")
                # VEX stores do not change the upper lanes of their register source.
                req = (SIMD if load else "asimd_available") + " ordinary_memory" + align
                add(ident, op, f"mem {shape}" if load else f"{shape} mem", seq, req)


def memory_insertps(add):
    for op, vex in (("INSERTPS", False), ("VINSERTPS", True)):

        def insert(imm, vex=vex):
            # m32 is fetched even if the zero mask subsequently erases the result.
            # imm[7:6] only selects a lane for a register source.
            code = [
                "ADD ${disp}, {base}, {tmp}",
                "MOVWU ({tmp}), {tmp2}",
                "VMOV {c}.B16, {vec}.B16",
                f"VMOV {{tmp2}}, {{vec}}.S[{(imm >> 4) & 3}]",
            ]
            code += [f"VMOV ZR, {{vec}}.S[{lane}]" for lane in range(4) if imm & (1 << lane)]
            code.append("VMOV {vec}.B16, " + ("{d}" if vex else "{c}") + ".B16")
            return code

        add("V58", op, "u8 mem x" + (" x" if vex else ""), insert, SIMD + " ordinary_memory")


def halves(add):
    for op in ("VEXTRACTI128", "VEXTRACTF128"):
        add("V64", op, "u8 y x", lambda n: [f"VMOV {{b{n & 1}}}.B16, {{c}}.B16"], SIMD)
        add(
            "V64",
            op,
            "u8 y mem",
            lambda n: ["ADD ${disp}, {base}, {tmp}", f"VST1 [{{b{n & 1}}}.B16], ({{tmp}})"],
            SIMD + " ordinary_memory",
        )

    for op in ("VEXTRACTI32X4", "VEXTRACTI64X2"):
        for shape, mask in (("ey", 1), ("ez", 3)):
            add(
                "V64",
                op,
                f"u8 {shape} ex",
                lambda imm, mask=mask: [f"VMOV {{b{imm & mask}}}.B16, {{c0}}.B16"],
                SIMD,
            )

    def insert(n, from_memory=False):
        new, retained = n & 1, 1 - (n & 1)
        return (
            [f"VMOV {{c{retained}}}.B16, {scratch(retained)}.B16"]
            + (
                ["ADD ${disp}, {base}, {tmp}", f"VLD1 ({{tmp}}), [{scratch(new)}.B16]"]
                if from_memory
                else [f"VMOV {{b}}.B16, {scratch(new)}.B16"]
            )
            + commit("d", 2)
        )

    for op in ("VINSERTI128", "VINSERTF128"):
        add("V65", op, "u8 x y y", insert, SIMD)
        add("V65", op, "u8 mem y y", lambda n: insert(n, True), SIMD + " ordinary_memory")
    add(
        "V132",
        "VBROADCASTI128",
        "mem y",
        "ADD ${disp}, {base}, {tmp}; VLD1 ({tmp}), [{b0}.B16]; VMOV {b0}.B16, {b1}.B16",
        SIMD + " ordinary_memory",
    )

    def extend(source, memory=False):
        # Source can alias either destination group. Load all source bytes before committing the widened result.
        seq = ["ADD ${disp}, {base}, {tmp}", "VLD1 ({tmp}), [{vec3}.B16]"] if memory else []
        for i in range(16):
            seq += [f"VMOV {source}.B[{i}], {{tmp}}", "MOVB {tmp}, {tmp}", f"VMOV {{tmp}}, {result(i, 16)}"]
        return seq + commit("b", 2)

    add("V151", "VPMOVSXBW", "x y", extend("{a}"), SIMD)
    add("V151", "VPMOVSXBW", "mem y", extend("{vec3}", True), SIMD + " ordinary_memory")


def permute(groups, bits, tables, index, dest):
    """Use bounded selectors over the full source. Multiple outputs may alias their tables."""
    size = groups * 128 // bits

    def select(i):
        seq = [f"VMOV {lane(index, i, bits)}, {{tmp}}", f"AND ${size * len(tables) - 1}, {{tmp}}, {{tmp}}"]
        for j in range(size * len(tables)):
            source = lane(tables[j // size], j % size, bits)
            if j == 0:
                seq.append(f"VMOV {source}, {{tmp2}}")
            else:
                seq.extend(
                    [f"VMOV {source}, {{tmp3}}", f"CMP ${j}, {{tmp}}", "CSEL EQ, {tmp3}, {tmp2}, {tmp2}"]
                )
        return seq + [f"VMOV {{tmp2}}, {result(i, bits)}"]

    return all_lanes(groups, bits, select, dest)


def table_forms(add):
    def permute_pd(imm):
        return [f"VMOV {lane('b', (imm >> (2 * i)) & 3, 64)}, {result(i, 64)}" for i in range(4)] + commit(
            "c", 2
        )

    add("V73", "VPERMPD", "u8 y y", permute_pd, SIMD)
    add("V73", "VPERMPS", "y y y", permute(2, 32, ["a"], "b", "c"), SIMD + " outputs_contract")
    for shape, groups in (("ex", 1), ("ey", 2), ("ez", 4)):
        for bits, tag in ((32, "D"), (64, "Q")):
            for op, tables, index in (("VPERMI2", ["b", "a"], "c"), ("VPERMT2", ["c", "a"], "b")):
                add(
                    "V150",
                    op + tag,
                    " ".join([shape] * 3),
                    permute(groups, bits, tables, index, "c"),
                    SIMD + " outputs_contract",
                )
        for op, cond in (("VPMINSQ", "LT"), ("VPMAXSQ", "GT"), ("VPMINUQ", "LO"), ("VPMAXUQ", "HI")):

            def select(i):
                return [
                    f"VMOV {lane('a', i, 64)}, {{tmp}}",
                    f"VMOV {lane('b', i, 64)}, {{tmp2}}",
                    "CMP {tmp2}, {tmp}",
                    f"CSEL {cond}, {{tmp}}, {{tmp2}}, {{tmp}}",
                    f"VMOV {{tmp}}, {result(i, 64)}",
                ]

            add(
                "V152",
                op,
                " ".join([shape] * 3),
                all_lanes(groups, 64, select, "c"),
                SIMD + " outputs_contract",
            )


def masked_access(add):
    def expand(groups, bits, load, implicit_di=False):
        code = [] if implicit_di else ["ADD ${disp}, {base}, {tmp3}"]
        rs = {8: ("MOVBU", "MOVB"), 32: ("MOVWU", "MOVW"), 64: ("MOVD", "MOVD")}[bits]
        for i in range(groups * 128 // bits):
            # Plan 9 MASKMOVOU mask, data writes to implicit DI. The other forms
            # spell load memory, mask, dst and store data, mask, memory.
            mask = "a" if implicit_di else "b"
            data = "b" if implicit_di else "a"
            after = f"{{label}}_after{i}"
            addr = f"{i * (bits // 8)}(" + ("{DI}" if implicit_di else "{tmp3}") + ")"
            if load:
                code.append("MOVD ZR, {tmp2}")
            code.extend([f"VMOV {lane(mask, i, bits)}, {{tmp}}", f"TBZ ${bits - 1}, {{tmp}}, {after}"])
            if load:
                code.extend([f"{rs[0]} {addr}, {{tmp2}}", after + ":", f"VMOV {{tmp2}}, {result(i, bits)}"])
            else:
                code.extend(
                    [f"VMOV {lane(data, i, bits)}, {{tmp2}}", f"{rs[1]} {{tmp2}}, {addr}", after + ":"]
                )
        if load:
            code.extend(commit("c", groups))
        return code

    req = SIMD + " ordinary_memory active_lanes_no_fault"
    add("V35", "MASKMOVOU", "x x", expand(1, 8, False, True), req + " nontemporal_hint_unobserved")
    add(
        "V35",
        "MASKMOVDQU",
        "x x",
        expand(1, 8, False, True),
        req + " nontemporal_hint_unobserved source_opcode_verified",
    )
    for shape, groups in (("x", 1), ("y", 2)):
        for ident, op, bits in (
            ("V35", "VPMASKMOVD", 32),
            ("V35", "VPMASKMOVQ", 64),
            ("V75", "VMASKMOVPS", 32),
            ("V75", "VMASKMOVPD", 64),
        ):
            add(ident, op, "mem " + shape + " " + shape, expand(groups, bits, True), req)
            add(ident, op, shape + " " + shape + " mem", expand(groups, bits, False), req)


def indexed_access(add):
    # VEX.L / EVEX.LL denotes the width of the wider of the data/index
    # elements. In a QD XMM operation only two of the four data lanes are used.
    shapes = {1: "x", 2: "y", 4: "z"}
    req = SIMD + " ordinary_memory active_lanes_no_fault"
    for index_bits, data_bits, suffix, fp in (
        (32, 32, "DD", "DPS"),
        (32, 64, "DQ", "DPD"),
        (64, 32, "QD", "QPS"),
        (64, 64, "QQ", "QPD"),
    ):
        for groups in (1, 2, 4):
            count = groups * 128 // max(index_bits, data_bits)
            ds = max(1, count * data_bits // 128)
            ix = max(1, count * index_bits // 128)
            idx = "vsib" + shapes[ix]

            def address(i):
                code = [f"VMOV {lane('idx', i, index_bits)}, {{tmp}}"]
                if index_bits == 32:
                    code.append("MOVW {tmp}, {tmp}")
                return code + ["ADD {tmp}<<{shift}, {tmp3}, {tmp}"]

            if groups <= 2:
                gather = ["MOVD {base}, {tmp3}", "ADD ${disp}, {tmp3}, {tmp3}"]
                for i in range(count):
                    skip = f"{{label}}_next{i}"
                    gather.extend(
                        [
                            f"VMOV {lane('a', i, data_bits)}, {{tmp}}",
                            f"TBZ ${data_bits - 1}, {{tmp}}, {skip}",
                            *address(i),
                            ("MOVWU" if data_bits == 32 else "MOVD") + " ({tmp}), {tmp2}",
                            f"VMOV {{tmp2}}, {lane('c', i, data_bits)}",
                            skip + ":",
                        ]
                    )
                for i in range(count, ds * 128 // data_bits):
                    gather.append(f"VMOV ZR, {lane('c', i, data_bits)}")
                for j in range(ds):
                    gather.append(f"VEOR {{a{j}}}.B16, {{a{j}}}.B16, {{a{j}}}.B16")
                for ident, op in (
                    ("V34" if suffix == "DD" else "V76", "VPGATHER" + suffix),
                    ("V76", "VGATHER" + fp),
                ):
                    add(
                        ident,
                        op,
                        " ".join((shapes[ds], idx, shapes[ds])),
                        gather,
                        req + " distinct_vsib_mask_index_destination",
                    )
            if suffix == "DD":
                # EVEX gather has an opmask operand, merges inactive data
                # lanes, and clears the consumed mask on successful completion.
                gather = ["MOVD {base}, {tmp3}", "ADD ${disp}, {tmp3}, {tmp3}"]
                for i in range(count):
                    skip = f"{{label}}_next{i}"
                    gather.extend(
                        [
                            f"TBZ ${i}, {{b}}, {skip}",
                            *address(i),
                            "MOVWU ({tmp}), {tmp2}",
                            f"VMOV {{tmp2}}, {lane('c', i, data_bits)}",
                            skip + ":",
                        ]
                    )
                gather.append("MOVD ZR, {b}")
                add(
                    "V34",
                    "VPGATHERDD",
                    f"{idx} kx e{shapes[ds]}",
                    gather,
                    req + " distinct_vsib_mask_index_destination no_partial_restart virtual_mask_register",
                )
            scatter = ["MOVD {base}, {tmp3}", "ADD ${disp}, {tmp3}, {tmp3}"]
            for i in range(count):
                skip = f"{{label}}_next{i}"
                scatter.extend(
                    [
                        f"TBZ ${i}, {{b}}, {skip}",
                        *address(i),
                        f"VMOV {lane('a', i, data_bits)}, {{tmp2}}",
                        ("MOVW" if data_bits == 32 else "MOVD") + " {tmp2}, ({tmp})",
                        skip + ":",
                    ]
                )
            scatter.append("MOVD ZR, {b}")
            add(
                "V118",
                "VPSCATTER" + suffix,
                " ".join(("e" + shapes[ds], "kx", idx)),
                scatter,
                req + " active_destinations_disjoint no_partial_restart virtual_mask_register",
            )


def encoder_register_forms(add):
    for opcode, target in (
        ("VPANDD", "VAND"), ("VPANDQ", "VAND"),
        ("VPORD", "VORR"), ("VPORQ", "VORR"),
        ("VPXORD", "VEOR"), ("VPXORQ", "VEOR"),
    ):
        code = [f"{target} {{a{i}}}.B16, {{b{i}}}.B16, {{c{i}}}.B16" for i in range(4)]
        add("V11", opcode, "ez ez ez", code, SIMD)
    for opcode, arrangement in (("VPADDD", "S4"), ("VPADDQ", "D2")):
        code = [
            f"VADD {{a{i}}}.{arrangement}, {{b{i}}}.{arrangement}, {{c{i}}}.{arrangement}"
            for i in range(4)
        ]
        add("V11", opcode, "ez ez ez", code, SIMD)

    for opcode, width, arrangement in (("VPSRLD", 32, "S4"), ("VPSRLQ", 64, "D2")):
        def immediate_right(count, width=width, arrangement=arrangement):
            if not count:
                return [f"VMOV {{b{i}}}.B16, {{c{i}}}.B16" for i in range(4)]
            if count >= width:
                return [f"VEOR {{c{i}}}.B16, {{c{i}}}.B16, {{c{i}}}.B16" for i in range(4)]
            return [f"VUSHR ${count}, {{b{i}}}.{arrangement}, {{c{i}}}.{arrangement}" for i in range(4)]
        add("V127", opcode, "u8 ez ez", immediate_right, SIMD)

    for width, suffix in ((32, "D"), (64, "Q")):
        for direction, shift in (("LL", "LSL"), ("RL", "LSR")):
            arm = shift + ("W" if width == 32 else "")
            opcode = "VPS" + direction + "V" + suffix
            for masked, zero in ((False, False), (True, False), (True, True)):
                dst = "d" if masked else "c"

                def variable_shift(i):
                    done = f"{{label}}_shift{i}"
                    code = []
                    if masked:
                        code += [
                            "MOVD ZR, {tmp}" if zero else f"VMOV {lane(dst, i, width)}, {{tmp}}",
                            f"TBZ ${i}, {{c}}, {done}",
                        ]
                    code += [
                        f"VMOV {lane('a', i, width)}, {{tmp2}}",
                        f"VMOV {lane('b', i, width)}, {{tmp}}",
                        f"{arm} {{tmp2}}, {{tmp}}, {{tmp}}",
                        f"CMP ${width}, {{tmp2}}",
                        "CSEL LO, {tmp}, ZR, {tmp}",
                    ]
                    if masked:
                        code.append(done + ":")
                    return code + [f"VMOV {{tmp}}, {result(i, width)}"]

                add(
                    "V30",
                    opcode + (".Z" if zero else ""),
                    "ez ez kx ez" if masked else "ez ez ez",
                    all_lanes(4, width, variable_shift, dst),
                    SIMD + " outputs_contract" + (" mask_registers" if masked else ""),
                )

    for zero in (False, True):
        suffix = ".Z" if zero else ""

        def permute(i):
            done = f"{{label}}_permute{i}"
            code = [
                "MOVD ZR, {tmp2}" if zero else f"VMOV {lane('d', i, 64)}, {{tmp2}}",
                f"TBZ ${i}, {{c}}, {done}",
                f"VMOV {lane('b', i, 64)}, {{tmp}}",
                "AND $7, {tmp}",
                f"VMOV {lane('a', 0, 64)}, {{tmp2}}",
            ]
            for j in range(1, 8):
                code += [
                    f"VMOV {lane('a', j, 64)}, {{tmp3}}",
                    f"CMP ${j}, {{tmp}}",
                    "CSEL EQ, {tmp3}, {tmp2}, {tmp2}",
                ]
            return code + [done + ":", f"VMOV {{tmp2}}, {result(i, 64)}"]

        add("V24", "VPERMQ" + suffix, "ez ez kx ez", all_lanes(4, 64, permute, "d"),
            SIMD + " mask_registers outputs_contract")

        def shuffle(imm, zero=zero):
            def select(i):
                group = i // 2
                source = "c" if group < 2 else "b"
                index = (imm >> (group * 2)) & 3
                done = f"{{label}}_shuffle{i}"
                return [
                    "MOVD ZR, {tmp}" if zero else f"VMOV {lane('e', i, 64)}, {{tmp}}",
                    f"TBZ ${i}, {{d}}, {done}",
                    f"VMOV {lane(source, 2 * index + i % 2, 64)}, {{tmp}}",
                    done + ":",
                    f"VMOV {{tmp}}, {result(i, 64)}",
                ]
            return all_lanes(4, 64, select, "e")

        add("V24", "VSHUFI64X2" + suffix, "u8 ez ez kx ez", shuffle, SIMD + " mask_registers")


def add_wide_forms(add):
    vex_moves(with_effective_address(add))
    memory_insertps(with_effective_address(add))
    halves(with_effective_address(add))
    masked_access(with_effective_address(add))
    indexed_access(add)
    encoder_register_forms(add)
    table_forms(add)
    for op, which in (("VZEROUPPER", ["hi"]), ("VZEROALL", ["lo", "hi"])):
        regs = ["{state_" + half + str(i) + "}" for half in which for i in range(16)]
        add(
            "V36",
            op,
            "",
            [f"VEOR {v}.B16, {v}.B16, {v}.B16" for v in regs],
            "asimd_available vex_ymm_state_model",
        )
    for shape, groups in (("x", 1), ("y", 2)):

        def dot(i):
            code = [f"VMOV {lane('c', i, 32)}, {{tmp3}}"]
            for j in range(4 * i, 4 * i + 4):
                code += [
                    f"VMOV {lane('a', j, 8)}, {{tmp}}",
                    "MOVB {tmp}, {tmp}",
                    f"VMOV {lane('b', j, 8)}, {{tmp2}}",
                    "MADDW {tmp}, {tmp3}, {tmp2}, {tmp3}",
                ]
            return code + [f"VMOV {{tmp3}}, {result(i, 32)}"]

        add(
            "V153",
            "VPDPBUSD",
            " ".join([shape] * 3),
            all_lanes(groups, 32, dot, "c"),
            SIMD + " confirmed_vex_vnni_non_saturating",
        )
