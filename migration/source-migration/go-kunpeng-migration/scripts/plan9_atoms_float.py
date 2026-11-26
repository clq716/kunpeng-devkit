"""SSE scalar merge lanes and variable-width packed conversion forms."""

from plan9_atoms_wide import FP, all_lanes, commit, fp_move, lane, result


def scalar_float_forms(add):
    for bits, suffix, ft in ((32, "SS", "S"), (64, "SD", "D")):
        for vex in (False, True):
            prefix = "V" if vex else ""
            dst = "c" if vex else "b"
            kinds = "x x x" if vex else "x x"
            tail = [
                fp_move("{fp3}", "{tmp}", bits),
                "VMOV {b}.B16, {vec}.B16",
                f"VMOV {{tmp}}, {{vec}}.{ft}[0]",
                f"VMOV {{vec}}.B16, {{{dst}}}.B16",
            ]
            load = [
                f"VMOV {{a}}.{ft}[0], {{tmp}}",
                fp_move("{tmp}", "{fp}", bits),
                f"VMOV {{b}}.{ft}[0], {{tmp}}",
                fp_move("{tmp}", "{fp2}", bits),
            ]
            for op, target in (("ADD", "FADD"), ("SUB", "FSUB"), ("MUL", "FMUL"), ("DIV", "FDIV")):
                add(
                    "V105",
                    prefix + op + suffix,
                    kinds,
                    load + [target + ft + " {fp}, {fp2}, {fp3}"] + tail,
                    FP,
                )
            add(
                "V105", prefix + "SQRT" + suffix, kinds, load[:2] + ["FSQRT" + ft + " {fp}, {fp3}"] + tail, FP
            )
            for op, cc in (("MIN", "MI"), ("MAX", "GT")):
                add(
                    "V107",
                    prefix + op + suffix,
                    kinds,
                    load
                    + ["FCMP" + ft + " {fp}, {fp2}", "FCSEL" + ft + " " + cc + ", {fp2}, {fp}, {fp3}"]
                    + tail,
                    FP + " outputs_contract",
                )
            if vex:
                for order, reg in (
                    ("132", ("{fp}", "{fp2}", "{fp3}")),
                    ("213", ("{fp2}", "{fp}", "{fp3}")),
                    ("231", ("{fp}", "{fp3}", "{fp2}")),
                ):
                    # Reg order is source2, addend, source1 in Go FMADD.
                    seq = load + [
                        f"VMOV {{c}}.{ft}[0], {{tmp}}",
                        fp_move("{tmp}", "{fp3}", bits),
                        f"FMADD{ft} {reg[0]}, {reg[1]}, {reg[2]}, {{fp3}}",
                        fp_move("{fp3}", "{tmp}", bits),
                        f"VMOV {{tmp}}, {{c}}.{ft}[0]",
                    ]
                    add("V106", prefix + "FMADD" + order + suffix, kinds, seq, FP)

            def compare(imm, vex=vex, ft=ft, bits=bits):
                src, merge, dst = ("b", "c", "d") if vex else ("a", "b", "b")
                cmp = ("EQ", "MI", "LS", "VS", "NE", "PL", "HI", "VC")[imm]
                return [
                    f"VMOV {{{src}}}.{ft}[0], {{tmp}}",
                    fp_move("{tmp}", "{fp}", bits),
                    f"VMOV {{{merge}}}.{ft}[0], {{tmp}}",
                    fp_move("{tmp}", "{fp2}", bits),
                    f"FCMP{ft} {{fp}}, {{fp2}}",
                    f"CSET {cmp}, {{tmp}}",
                    "NEG {tmp}, {tmp}",
                    f"VMOV {{{merge}}}.B16, {{vec}}.B16",
                    f"VMOV {{tmp}}, {{vec}}.{ft}[0]",
                    f"VMOV {{vec}}.B16, {{{dst}}}.B16",
                ]

            add(
                "V108",
                prefix + "CMP" + suffix,
                "parimm x x x" if vex else "x x parimm",
                compare,
                FP + " outputs_contract",
            )

            def round_scalar(imm, vex=vex, ft=ft, bits=bits):
                merge, dst = ("c", "d") if vex else ("c", "c")
                mode = ("N", "M", "P", "Z")[imm & 3]
                return [
                    f"VMOV {{b}}.{ft}[0], {{tmp}}",
                    fp_move("{tmp}", "{fp}", bits),
                    f"FRINT{mode}{ft} {{fp}}, {{fp}}",
                    fp_move("{fp}", "{tmp}", bits),
                    f"VMOV {{{merge}}}.B16, {{vec}}.B16",
                    f"VMOV {{tmp}}, {{vec}}.{ft}[0]",
                    f"VMOV {{vec}}.B16, {{{dst}}}.B16",
                ]

            add(
                "V112",
                prefix + "ROUND" + suffix,
                "roundimm x x x" if vex else "roundimm x x",
                round_scalar,
                FP,
            )
        for sw, nsuf in ((32, ""), (64, "Q")):
            name = "VCVTT" + suffix + "2SI" + nsuf
            add(
                "V110",
                name,
                "x g",
                [
                    f"VMOV {{a}}.{ft}[0], {{tmp}}",
                    fp_move("{tmp}", "{fp}", bits),
                    f"FCVTZS{ft}" + ("W" if sw == 32 else "") + " {fp}, {b}",
                ],
                FP,
            )
            add(
                "V111",
                "VCVTSI2" + suffix + ("L" if sw == 32 else "Q"),
                "g x x",
                [
                    "SCVTF" + ("W" if sw == 32 else "") + ft + " {a}, {fp}",
                    fp_move("{fp}", "{tmp}", bits),
                    "VMOV {b}.B16, {vec}.B16",
                    f"VMOV {{tmp}}, {{vec}}.{ft}[0]",
                    "VMOV {vec}.B16, {c}.B16",
                ],
                FP,
            )

    for shape, groups in (("x", 1), ("y", 2)):
        for bits, suffix, ft in ((32, "PS", "S"), (64, "PD", "D")):
            legacy = "CVTT" + suffix + "2PL"
            names = (
                ["VCVTTPS2DQ"] if bits == 32 else ["VCVTTPD2DQ", "VCVTTPD2DQ" + ("X" if groups == 1 else "Y")]
            )
            if groups == 1:
                names.append(legacy)
            n = groups * 128 // bits
            outshape = "x" if bits == 64 else shape
            output_groups = 2 if outshape == "y" else 1
            body = []
            for h in range(output_groups):
                v = "{vec}" if h == 0 else "{vec2}"
                body.append(f"VEOR {v}.B16, {v}.B16, {v}.B16")
            for i in range(n):
                body += [
                    f"VMOV {lane('a', i, bits)}, {{tmp}}",
                    fp_move("{tmp}", "{fp}", bits),
                    f"FCVTZS{ft}W {{fp}}, {{tmp}}",
                    f"VMOV {{tmp}}, {result(i, 32)}",
                ]
            for op in names:
                add("V110", op, shape + " " + outshape, body + commit("b", output_groups), FP)

            def conv(i):
                return [
                    f"VMOV {lane('a', i, 32)}, {{tmp}}",
                    f"SCVTFW{ft} {{tmp}}, {{fp}}",
                    fp_move("{fp}", "{tmp}", bits),
                    f"VMOV {{tmp}}, {result(i, bits)}",
                ]

            srcshape = "x" if bits == 64 else shape
            for op in ([f"CVTPL2{suffix}"] if groups == 1 else []) + [f"VCVTDQ2{suffix}"]:
                add("V111", op, srcshape + " " + shape, all_lanes(groups, bits, conv, "b"), FP)
