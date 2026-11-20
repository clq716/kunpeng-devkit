"""Typed source forms and target data paths. The CSV retains the original contracts."""

from dataclasses import dataclass


@dataclass(frozen=True)
class Form:
    corpus: tuple
    op: str
    args: tuple
    code: tuple
    requires: tuple
    implementation: str
    distinct: tuple

    @property
    def id(self):
        return ".".join((self.corpus[0], self.op.lower(), "-".join(self.args) or "none"))


FORMS = []
FLAGS = "flags_dead_or_rebuilt"
CMP = "comparison_flags_contract"
MEM = "ordinary_memory"
SIMD = "asimd_available upper_state_contract"
FP = "fp_environment_contract"


def add(ids, op, args, code, requires="", implementation="", distinct=""):
    if isinstance(code, str):
        code = code.split("; ")
    form = Form(
        tuple(ids.split()),
        op,
        tuple(args.split()),
        code if callable(code) else tuple(code),
        tuple(requires.split()),
        implementation,
        tuple(tuple(pair.split("/")) for pair in distinct.split()),
    )
    FORMS.append(form)


def scalar_forms():
    for ident, op, target, src in (
        ("S01", "MOVQ", "MOVD", "g"),
        ("S05", "MOVL", "MOVWU", "g"),
        ("S146", "MOVLQZX", "MOVWU", "g"),
        ("S08", "MOVBQZX", "MOVBU", "b"),
        ("S09", "MOVWQZX", "MOVHU", "g"),
        ("S10", "MOVLQSX", "MOVW", "g"),
        ("S11", "MOVBQSX", "MOVB", "b"),
        ("S12", "MOVWQSX", "MOVH", "g"),
        ("S13", "MOVBLZX", "MOVBU", "b"),
        ("S13", "MOVWLZX", "MOVHU", "g"),
        ("S14", "MOVBLSX", "SXTBW", "b"),
        ("S14", "MOVWLSX", "SXTHW", "g"),
    ):
        impl = "zero-extend-u32" if ident in ("S05", "S146") else ""
        add(ident, op, src + " g", target + " {a}, {b}", implementation=impl)
    add("S04", "MOVQ", "imm g", "MOVD {a}, {b}")
    for ident, op, target in (
        ("S02", "MOVQ", "MOVD"),
        ("S06", "MOVL", "MOVWU"),
        ("S146", "MOVLQZX", "MOVWU"),
    ):
        add(ident, op, "mem g", target + " {a}, {b}", MEM)
    for ident, op, target, src in (
        ("S03", "MOVQ", "MOVD", "g"),
        ("S07", "MOVL", "MOVW", "g"),
        ("S19", "MOVB", "MOVB", "b"),
        ("S19", "MOVW", "MOVH", "g"),
    ):
        add(ident, op, src + " mem", target + " {a}, {b}", MEM)
    for ident, op, bits, kind in (("S15", "MOVB", 8, "b"), ("S16", "MOVW", 16, "g")):
        add(ident, op, kind + " " + kind, f"BFI $0, {{a}}, ${bits}, {{b}}")
        add(
            "S18",
            op,
            "mem " + kind,
            ("MOVBU" if bits == 8 else "MOVHU") + " {a}, {tmp}; " + f"BFI $0, {{tmp}}, ${bits}, {{b}}",
            MEM,
        )
    add("S17", "MOVB", "hi b", "UBFX $8, {a}, $8, {tmp}; BFI $0, {tmp}, $8, {b}")
    add(
        "S20",
        "LEAQ",
        "idx g",
        "ADD {idx}<<{shift}, {base}, {b}; ADD ${disp}, {b}, {b}",
        implementation="lea-indexed",
    )
    for ident, op, code in (
        ("S21", "LEAQ", "ADD ${disp}, {base}, {b}"),
        ("S135", "LEAL", "ADDW ${disp}, {base}, {b}"),
        ("S136", "LEAW", "ADDW ${disp}, {base}, {tmp}; BFI $0, {tmp}, $16, {b}"),
    ):
        add(ident, op, "mem g", code)
    add("S22 C22", "XCHGQ", "g g", "MOVD {a}, {tmp}; MOVD {b}, {a}; MOVD {tmp}, {b}", distinct="a/b")
    add("C45", "XCHGL", "g g", "MOVWU {a}, {tmp}; MOVWU {b}, {a}; MOVWU {tmp}, {b}", distinct="a/b")
    for ident, op, target in (
        ("S23", "BSWAPQ", "REV"),
        ("S24", "BSWAPL", "REVW"),
        ("S40", "NOTQ", "MVN"),
        ("S118", "NOTL", "MVNW"),
    ):
        add(ident, op, "g", target + " {a}, {a}")
    for ident, op, target in (
        ("S25", "ADDQ", "ADD"),
        ("S26", "ADDL", "ADDW"),
        ("S27", "SUBQ", "SUB"),
        ("S28", "SUBL", "SUBW"),
        ("S37", "ANDQ", "AND"),
        ("S38", "ORQ", "ORR"),
        ("S39", "XORQ", "EOR"),
        ("S41", "ANDL", "ANDW"),
        ("S41", "ORL", "ORRW"),
        ("S41", "XORL", "EORW"),
        ("S61", "IMULQ", "MUL"),
    ):
        add(ident, op, "g g", target + " {a}, {b}, {b}", FLAGS)
    for ident, op, target in (
        ("S32", "ADCQ", "ADC"),
        ("S33", "SBBQ", "SBC"),
        ("S110", "ADCL", "ADCW"),
        ("S112", "SBBL", "SBCW"),
    ):
        add(
            ident,
            op,
            "g g",
            target + " {a}, {b}, {b}",
            FLAGS + " " + ("carry_is_x86_cf" if op.startswith("ADC") else "carry_is_no_borrow"),
        )
    add("S66", "ADDQ", "g g", "ADDS {a}, {b}, {b}", "add_flags_contract")
    for ident, op, t, s in (
        ("S34", "CMPQ", "CMP", "{b}, {a}"),
        ("S35", "CMPL", "CMPW", "{b}, {a}"),
        ("S36", "TESTQ", "TST", "{a}, {b}"),
        ("S120", "TESTL", "TSTW", "{a}, {b}"),
    ):
        add(ident, op, "g g", t + " " + s, CMP if op.startswith("CMP") else "test_flags_contract")
    for ident, width, suffix in (("S30", "Q", ""), ("S114", "L", "W")):
        for src, dst in (("INC", "ADD"), ("DEC", "SUB")):
            add(ident, src + width, "g", dst + suffix + " $1, {a}, {a}", FLAGS)
    for ident, op, t in (("S31", "NEGQ", "NEG"), ("S116", "NEGL", "NEGW")):
        add(ident, op, "g", t + " {a}, {a}", FLAGS)
    for bits, width, kind in ((8, "B", "b"), (16, "W", "g")):
        for ident, src, target in (
            ("S29", "ADD", "ADD"),
            ("S137", "SUB", "SUB"),
            ("S138", "AND", "AND"),
            ("S138", "OR", "ORR"),
            ("S138", "XOR", "EOR"),
        ):
            add(
                ident,
                src + width,
                kind + " " + kind,
                target + " {a}, {b}, {tmp}; " + f"BFI $0, {{tmp}}, ${bits}, {{b}}",
                FLAGS,
            )
        for ident, src, t in (
            ("S115", "INC", "ADD $1"),
            ("S115", "DEC", "SUB $1"),
            ("S117", "NEG", "NEG"),
            ("S119", "NOT", "MVN"),
        ):
            prefix = t + (", " if src in ("INC", "DEC") else " ")
            add(
                ident,
                src + width,
                kind,
                prefix + "{a}, {tmp}; " + f"BFI $0, {{tmp}}, ${bits}, {{a}}",
                FLAGS if src != "NOT" else "",
            )
        for src, t in (("ADC", "ADC"), ("SBB", "SBC")):
            add(
                "S111" if src == "ADC" else "S113",
                src + width,
                kind + " " + kind,
                t + " {a}, {b}, {tmp}; " + f"BFI $0, {{tmp}}, ${bits}, {{b}}",
                FLAGS + " " + ("carry_is_x86_cf" if src == "ADC" else "carry_is_no_borrow"),
            )
        for ident, src, t in (("S121", "TEST", "TSTW"), ("S122", "CMP", "CMPW")):
            first, second = ("{tmp}", "{tmp2}") if src == "TEST" else ("{tmp2}", "{tmp}")
            add(
                ident,
                src + width,
                kind + " " + kind,
                f"LSLW ${32 - bits}, {{a}}, {{tmp}}; LSLW ${32 - bits}, {{b}}, {{tmp2}}; {t} {first}, {second}",
                CMP if src == "CMP" else "test_flags_contract",
            )
        add(
            "C44",
            "XCHG" + width,
            kind + " " + kind,
            f"MOVD {{a}}, {{tmp}}; BFI $0, {{b}}, ${bits}, {{a}}; BFI $0, {{tmp}}, ${bits}, {{b}}",
            distinct="a/b",
        )
        add(
            "C43",
            "XADD" + width,
            kind + " " + kind,
            f"ADD {{a}}, {{b}}, {{tmp}}; BFI $0, {{b}}, ${bits}, {{a}}; BFI $0, {{tmp}}, ${bits}, {{b}}",
            FLAGS,
            distinct="a/b",
        )
    for bits, width, suffix in ((64, "Q", ""), (32, "L", "W")):
        for src, target, ident in (
            ("SHL", "LSL", "S42" if bits == 64 else "S45"),
            ("SHR", "LSR", "S43" if bits == 64 else "S139"),
            ("SAR", "ASR", "S43" if bits == 64 else "S139"),
            ("ROL", "ROR", "S46" if bits == 64 else "S140"),
            ("ROR", "ROR", "S46" if bits == 64 else "S140"),
        ):
            amt = "rot" + str(bits) if src == "ROL" else "count" + str(bits)
            # S45 records the CL source only.
            if (src, width) != ("SHL", "L"):
                add(ident, src + width, "u8 g", f"{target}{suffix} ${{{amt}}}, {{b}}, {{b}}", FLAGS)
            if src in ("SHL", "SHR", "SAR") and (src == "SHL" or bits == 32):
                var_id = ("S44" if bits == 64 else "S45") if src == "SHL" else ident
                add(var_id, src + width, "cl g", target + suffix + " {a}, {b}, {b}", FLAGS)
        for src, code in (
            ("BLSI", "NEG" + suffix + " {a}, {tmp}; AND" + suffix + " {tmp}, {a}, {b}"),
            ("BLSMSK", "SUB" + suffix + " $1, {a}, {tmp}; EOR" + suffix + " {tmp}, {a}, {b}"),
            ("BLSR", "SUB" + suffix + " $1, {a}, {tmp}; AND" + suffix + " {tmp}, {a}, {b}"),
        ):
            add({"BLSI": "S72", "BLSMSK": "S73", "BLSR": "S74"}[src], src + width, "g g", code, FLAGS)
        add(
            "S56" if bits == 64 else "S130", "ANDN" + width, "g g g", "BIC" + suffix + " {b}, {a}, {c}", FLAGS
        )
        for src, t in (("SHLX", "LSL"), ("SHRX", "LSR"), ("SARX", "ASR")):
            add(
                "S57" if bits == 64 else "S131",
                src + width,
                "g g g",
                t + suffix + " {a}, {b}, {c}",
                implementation="shift-right-u64" if (src, width) == ("SHRX", "Q") else "",
            )
        add(
            "S75" if bits == 64 else "S76",
            "RORX" + width,
            "u8 g g",
            f"ROR{suffix} ${{count{bits}}}, {{b}}, {{c}}",
        )
        add(
            "S91" if bits == 64 else "S92",
            "IMUL3" + width,
            "imm32 g g",
            f"MOVD {{a}}, {{tmp}}; MUL{suffix} {{tmp}}, {{b}}, {{c}}",
            FLAGS,
        )
        add(
            "C42",
            "XADD" + width,
            "g g",
            f"ADD{suffix} {{a}}, {{b}}, {{tmp}}; "
            + ("MOVD" if bits == 64 else "MOVWU")
            + " {b}, {a}; MOVD {tmp}, {b}",
            FLAGS,
            distinct="a/b",
        )
        for src, ident in (
            ("BSF", "S49" if bits == 64 else "S123"),
            ("BSR", "S50" if bits == 64 else "S124"),
            ("TZCNT", "S51" if bits == 64 else "S125"),
            ("LZCNT", "S52" if bits == 64 else "S127"),
        ):
            code = f"CLZ{suffix} {{a}}, {{b}}"
            if src in ("TZCNT", "BSF"):
                code = f"RBIT{suffix} {{a}}, {{b}}; CLZ{suffix} {{b}}, {{b}}"
            elif src == "BSR":
                code += f"; EOR ${bits - 1}, {{b}}, {{b}}"
            add(
                ident,
                src + width,
                "g g",
                code,
                FLAGS + (" nonzero_input" if src.startswith("BS") else " source_opcode_verified"),
                implementation="trailing-zero-u64" if (src, width) == ("BSF", "Q") else "",
            )
        for src, target, ident in (("INC", "ADD", "S145"), ("DEC", "SUB", "S145")):
            if width == "L" and src == "INC":
                add(
                    ident,
                    src + width,
                    "mem",
                    "MOVWU {a}, {tmp}; ADDW $1, {tmp}, {tmp}; MOVW {tmp}, {a}",
                    FLAGS + " " + MEM + " no_lock",
                    implementation="increment-u32",
                )
    add(
        "S145",
        "ADDL",
        "one mem",
        "MOVWU {b}, {tmp}; ADDW $1, {tmp}, {tmp}; MOVW {tmp}, {b}",
        FLAGS + " " + MEM + " no_lock",
        implementation="increment-u32",
    )
    add(
        "S59",
        "BZHIQ",
        "g g g",
        "AND $255, {a}, {tmp}; MOVD {b}, {c}; CMP $64, {tmp}; BHS {label}_done; MOVD $-1, {tmp2}; LSL {tmp}, {tmp2}, {tmp2}; BIC {tmp2}, {c}, {c}; {label}_done:",
        FLAGS,
        implementation="zero-high-u64",
    )
    for ident, op, code in (
        ("S81", "CBW", "MOVB {AX}, {tmp}; BFI $0, {tmp}, $16, {AX}"),
        ("S82", "CWDE", "SXTHW {AX}, {AX}"),
        ("S83", "CDQE", "MOVW {AX}, {AX}"),
        ("S84", "CWD", "SBFX $15, {AX}, $1, {tmp}; BFI $0, {tmp}, $16, {DX}"),
        ("S85", "CDQ", "ASRW $31, {AX}, {DX}"),
        ("S86", "CQO", "ASR $63, {AX}, {DX}"),
    ):
        add(ident, op, "", code)
    for bits, width in ((16, "W"), (32, "L"), (64, "Q")):
        load = {16: "MOVHU", 32: "MOVWU", 64: "MOVD"}[bits]
        store = {16: "MOVH", 32: "MOVW", 64: "MOVD"}[bits]
        rev = {16: "REV16W", 32: "REVW", 64: "REV"}[bits]
        add(
            "S80" if bits == 16 else "S79" if bits == 32 else "S77",
            "MOVBE" + width,
            "mem g",
            f"{load} {{a}}, {{tmp}}; {rev} {{tmp}}, "
            + ("{tmp}; BFI $0, {tmp}, $16, {b}" if bits == 16 else "{b}"),
            MEM,
        )
        add(
            "S80" if bits == 16 else "S79" if bits == 32 else "S78",
            "MOVBE" + width,
            "g mem",
            f"{rev} {{a}}, {{tmp}}; {store} {{tmp}}, {{b}}",
            MEM,
        )
    for ident, width, t in (("S62", "Q", "UMULH"), ("S62", "Q", "SMULH")):
        op = "MULQ" if t == "UMULH" else "IMULQ"
        add(
            ident,
            op,
            "g",
            f"MUL {{a}}, {{AX}}, {{tmp}}; {t} {{a}}, {{AX}}, {{DX}}; MOVD {{tmp}}, {{AX}}",
            FLAGS,
        )
    add(
        "S70",
        "MULXQ",
        "g g g",
        "MUL {a}, {DX}, {tmp}; UMULH {a}, {DX}, {tmp2}; MOVD {tmp}, {b}; MOVD {tmp2}, {c}",
        distinct="b/c",
    )
    add(
        "S71",
        "MULXL",
        "g g g",
        "UMULL {a}, {DX}, {tmp}; MOVWU {tmp}, {b}; LSR $32, {tmp}, {c}",
        distinct="b/c",
    )


def control_forms():
    compare_cc = {
        "EQ": "EQ",
        "NE": "NE",
        "LT": "LT",
        "LE": "LE",
        "GT": "GT",
        "GE": "GE",
        "CS": "LO",
        "CC": "HS",
        "HI": "HI",
        "LS": "LS",
        "MI": "MI",
        "PL": "PL",
        "OS": "VS",
        "OC": "VC",
    }
    for x86, arm in compare_cc.items():
        add("C16", "J" + x86, "label", "B" + arm + " {a}", CMP)
        for width, ident, mov in (
            ("Q", "S99 S64" if x86 == "EQ" else "S99", "MOVD"),
            ("L", "S100", "MOVWU"),
            ("W", "S101", "MOVHU"),
        ):
            size = {"W": 16, "L": 32, "Q": 64}[width]
            # A false 32-bit CMOV still clears high bits (Intel CMOV operation).
            sel = "CSELW" if size == 32 else "CSEL"
            code = (
                sel + " " + arm + ", {a}, {b}, " + ("{tmp}; BFI $0, {tmp}, $16, {b}" if size == 16 else "{b}")
            )
            add(ident, "CMOV" + width + x86, "g g", code, CMP)
            memcode = mov + " {a}, {tmp}; " + code.replace("{a}", "{tmp}")
            add(
                {"Q": "S103", "L": "S104", "W": "S105"}[width],
                "CMOV" + width + x86,
                "mem g",
                memcode,
                CMP + " " + MEM,
            )
        for ident, kind, insert in (
            ("S106 S65" if x86 == "EQ" else "S106", "b", "BFI $0, {tmp}, $8, {a}"),
            ("S109", "hi", "BFI $8, {tmp}, $8, {a}"),
            ("S108", "mem", "MOVB {tmp}, {a}"),
        ):
            add(
                ident,
                "SET" + x86,
                kind,
                "CSET " + arm + ", {tmp}; " + insert,
                CMP + (" " + MEM if kind == "mem" else ""),
            )
    for x86, arm in (("PS", "CBNZ"), ("PC", "CBZ")):
        add("C17", "J" + x86, "label", arm + " {PF}, {a}", "virtual_parity")
        for ident, kind, lsb in (("S107", "b", 0), ("S109", "hi", 8), ("S108", "mem", -1)):
            code = "EOR $1, {PF}, {tmp}; " if x86 == "PC" else ""
            val = "{tmp}" if x86 == "PC" else "{PF}"
            code += f"BFI ${lsb}, {val}, $8, {{a}}" if lsb >= 0 else "MOVB " + val + ", {a}"
            add(ident, "SET" + x86, kind, code, "virtual_parity" + (" " + MEM if kind == "mem" else ""))
    add("C01", "JMP", "label", "JMP {a}", "local_target")
    add("C02", "JMP", "pc", "JMP {pc_label}", "resolved_pc_target")
    add("C04", "RET", "", "RET", "abi0_epilogue")
    add("C12", "JCXZQ", "label", "CBZ {CX}, {a}", "local_target")
    add("C13", "JCXZL", "label", "CBZW {CX}, {a}", "local_target")
    add("C14", "LOOP", "label", "SUB $1, {CX}, {CX}; CBNZ {CX}, {a}", "local_target")
    for op, target in (("LOOPEQ", "BEQ"), ("LOOPNE", "BNE")):
        add(
            "C15",
            op,
            "label",
            f"SUB $1, {{CX}}, {{CX}}; CBZ {{CX}}, {{label}}_fall; {target} {{a}}; {{label}}_fall:",
            CMP,
        )
    add("C27", "PAUSE", "", "YIELD", "execution_hint_only")
    add("C35", "NOP", "", "NOP")
    for op in ("NOPL", "NOPW"):
        add("C36", op, "mem", "NOOP", "instruction_size_unobserved")
    for op, hint in (
        ("PREFETCHT0", "PLDL1KEEP"),
        ("PREFETCHT1", "PLDL2KEEP"),
        ("PREFETCHT2", "PLDL3KEEP"),
        ("PREFETCHNTA", "PLDL1STRM"),
    ):
        add("C34", op, "ptr", "PRFM {a}, " + hint, "cache_hint_only")
    for op, bit in (("CLC", 0), ("STC", 1)):
        add("S87", op, "", f"MOVD ${bit}, {{CF}}", "virtual_carry")
    add("S88", "CMC", "", "EOR $1, {CF}, {CF}", "virtual_carry")
    for op, bit in (("CLD", 0), ("STD", 1)):
        add("C21", op, "", f"MOVD ${bit}, {{DF}}", "virtual_direction")
    for width, n, load, store in (
        ("B", 1, "MOVBU", "MOVB"),
        ("W", 2, "MOVHU", "MOVH"),
        ("L", 4, "MOVWU", "MOVW"),
        ("Q", 8, "MOVD", "MOVD"),
    ):
        for name, ident, src, dst in (
            ("MOVS", "C47", True, True),
            ("STOS", "C48", False, True),
            ("LODS", "C49", True, False),
            ("CMPS", "C50", True, True),
            ("SCAS", "C51", False, True),
        ):
            code = [
                "MOVD $" + str(n) + ", {tmp3}",
                "CBZ {DF}, {label}_fwd",
                "NEG {tmp3}, {tmp3}",
                "{label}_fwd:",
            ]
            if name == "MOVS":
                code += [load + " ({SI}), {tmp}", store + " {tmp}, ({DI})"]
            if name == "STOS":
                code += [store + " {AX}, ({DI})"]
            if name == "LODS":
                code += [load + " ({SI}), " + ("{AX}" if n >= 4 else "{tmp}")]
                if n < 4:
                    code.append("BFI $0, {tmp}, $" + str(n * 8) + ", {AX}")
            comparing = name in ("CMPS", "SCAS")
            if comparing:
                code += [(load + " ({SI}), {tmp}") if src else "MOVD {AX}, {tmp}", load + " ({DI}), {tmp2}"]
                if n < 4:
                    code += [
                        f"LSLW ${32 - 8 * n}, {{tmp}}, {{tmp}}",
                        f"LSLW ${32 - 8 * n}, {{tmp2}}, {{tmp2}}",
                    ]
                code += [("CMP" if n == 8 else "CMPW") + " {tmp2}, {tmp}"]
            if src:
                code.append("ADD {tmp3}, {SI}, {SI}")
            if dst:
                code.append("ADD {tmp3}, {DI}, {DI}")
            corpus = ("C19" if comparing else "C18") if n == 8 else ident
            add(
                corpus,
                name + width,
                "",
                code,
                MEM + " virtual_direction no_rep" + (" " + CMP if comparing else ""),
            )
    for op, ident, kind in (
        ("PUSHQ", "C07", "g"),
        ("PUSHQ", "C53", "imm32"),
        ("PUSHQ", "C54", "mem"),
        ("POPQ", "C08", "g"),
        ("POPQ", "C55", "mem"),
    ):
        if op == "PUSHQ":
            code = "MOVD {a}, {tmp}; MOVD {tmp}, {slot}" if kind != "g" else "MOVD {a}, {slot}"
        else:
            code = "MOVD {slot}, {tmp}; MOVD {tmp}, {a}" if kind == "mem" else "MOVD {slot}, {a}"
        add(ident, op, kind, code, "logical_stack_slot" + (" " + MEM if kind == "mem" else ""))
    for kind in ("g", "mem", "imm16"):
        code = (
            "MOVHU {a}, {tmp}; MOVH {tmp}, {slot}"
            if kind == "mem"
            else "MOVD {a}, {tmp}; MOVH {tmp}, {slot}"
            if kind == "imm16"
            else "MOVH {a}, {slot}"
        )
        add("C57", "PUSHW", kind, code, "logical_stack_slot" + (" " + MEM if kind == "mem" else ""))
    for kind in ("g", "mem"):
        add(
            "C57",
            "POPW",
            kind,
            "MOVHU {slot}, {tmp}; " + ("BFI $0, {tmp}, $16, {a}" if kind == "g" else "MOVH {tmp}, {a}"),
            "logical_stack_slot" + (" " + MEM if kind == "mem" else ""),
        )


def vector_forms():
    for names in (("MOVOU MOVUPS MOVUPD", ""), ("MOVO MOVOA MOVAPS MOVAPD", " aligned16")):
        for op in names[0].split():
            ids = "V70" if op in ("MOVUPD", "MOVAPD") else "V01"
            add(ids, op, "x x", "VMOV {a}.B16, {b}.B16", SIMD)
            ids = "V126" if op in ("MOVOA", "MOVO") else "V70" if op in ("MOVUPD", "MOVAPD") else "V02"
            add(ids, op, "ptr x", "VLD1 {a}, [{b}.B16]", SIMD + " " + MEM + names[1])
            ids = "V03" if ids == "V02" else ids
            add(ids, op, "x ptr", "VST1 [{a}.B16], {b}", SIMD + " " + MEM + names[1])
    for op, ident in (
        ("VMOVDQU", "V04"),
        ("VMOVDQA", "V04"),
        ("VMOVUPS", "V04"),
        ("VMOVUPD", "V71"),
        ("VMOVAPD", "V71"),
        ("VMOVAPS", "V71"),
    ):
        aligned = " aligned16" if op in ("VMOVDQA", "VMOVAPD", "VMOVAPS") else ""
        add(ident, op, "x x", "VMOV {a}.B16, {b}.B16", SIMD)
        add(ident, op, "ptr x", "VLD1 {a}, [{b}.B16]", SIMD + " " + MEM + aligned)
        add(ident, op, "x ptr", "VST1 [{a}.B16], {b}", SIMD + " " + MEM + aligned)
    for op in ("LDDQU", "VLDDQU"):
        add("V60", op, "ptr x", "VLD1 {a}, [{b}.B16]", SIMD + " " + MEM)

    def destructive(ident, ops, target, lanes):
        for op in ops.split():
            add(ident, op, "x x", f"{target} {{a}}.{lanes}, {{b}}.{lanes}, {{b}}.{lanes}", SIMD)

    for ids, ops, dst in (
        ("V07", "PXOR XORPS XORPD", "VEOR"),
        ("V08", "PAND ANDPS ANDPD", "VAND"),
        ("V08", "POR ORPS ORPD", "VORR"),
    ):
        destructive(ids, ops, dst, "B16")
    for op in ("PANDN", "ANDNPS", "ANDNPD"):
        add("V09", op, "x x", "VBIC {b}.B16, {a}.B16, {b}.B16", SIMD)
    for op, arm in (("VPXOR", "VEOR"), ("VPAND", "VAND"), ("VPOR", "VORR")):
        add("V11", op, "x x x", arm + " {a}.B16, {b}.B16, {c}.B16", SIMD)
    for suffix, alt, lanes in (("B", "B", "B16"), ("W", "W", "H8"), ("L", "D", "S4"), ("Q", "Q", "D2")):
        for src, dst in (("PADD", "VADD"), ("PSUB", "VSUB"), ("PCMPEQ", "VCMEQ"), ("PCMPGT", "VCMGT")):
            ident = {"PADD": "V10", "PSUB": "V10", "PCMPEQ": "V14", "PCMPGT": "V13"}[src]
            destructive(ident, src + suffix, dst, lanes)
            if src in ("PADD", "PSUB"):
                add(
                    "V11",
                    "V" + src + alt,
                    "x x x",
                    f"{dst} {{a}}.{lanes}, {{b}}.{lanes}, {{c}}.{lanes}",
                    SIMD,
                )
        if suffix != "Q":
            for src, dst, ident in (
                ("PMINU", "VUMIN", "V12"),
                ("PMAXU", "VUMAX", "V12"),
                ("PMINS", "VSMIN", "V13"),
                ("PMAXS", "VSMAX", "V13"),
            ):
                destructive(ident, src + alt, dst, lanes)
            for prefix in ("", "V"):
                add("V18", prefix + "PABS" + alt, "x x", f"VABS {{a}}.{lanes}, {{b}}.{lanes}", SIMD)
        if suffix in ("B", "W"):
            destructive("V15", "PAVG" + ("B" if suffix == "B" else "W"), "VURHADD", lanes)
            for src, dst in (
                ("PADDS", "VSQADD"),
                ("PADDUS", "VUQADD"),
                ("PSUBS", "VSQSUB"),
                ("PSUBUS", "VUQSUB"),
            ):
                add(
                    "V16",
                    src + suffix,
                    "x x",
                    f"{dst} {{a}}.{lanes}, {{b}}.{lanes}, {{b}}.{lanes}",
                    SIMD + " fpsr_qc_unobserved",
                )
        for half, dst in (("L", "VZIP1"), ("H", "VZIP2")):
            exact = {"B": "BW", "W": "WL", "L": "LQ", "Q": "QDQ"}[suffix]
            destructive("V19", "PUNPCK" + half + exact, dst, lanes)
        if suffix != "B":
            for src, dst in (("PSLL", "VSHL"), ("PSRL", "VUSHR")):
                imm = {"W": "in16", "L": "in32", "Q": "in64"}[suffix]
                add("V28", src + suffix, imm + " x", f"{dst} {{a}}, {{b}}.{lanes}, {{b}}.{lanes}", SIMD)
    for op, target, lane in (("MOVHLPS", 1, 0), ("MOVLHPS", 0, 1)):
        add("V54", op, "x x", f"VMOV {{a}}.D[{target}], {{b}}.D[{lane}]", SIMD)
    for suffix, lanes in (("PS", "S4"), ("PD", "D2")):
        for side, target in (("L", "VZIP1"), ("H", "VZIP2")):
            destructive("V57", "UNPCK" + side + suffix, target, lanes)
        for prefix, dst in (("ADD", "VFADD"), ("SUB", "VFSUB"), ("MUL", "VFMUL"), ("DIV", "VFDIV")):
            add(
                "V105",
                prefix + suffix,
                "x x",
                f"{dst} {{a}}.{lanes}, {{b}}.{lanes}, {{b}}.{lanes}",
                SIMD + " " + FP,
            )
            add(
                "V105",
                "V" + prefix + suffix,
                "x x x",
                f"{dst} {{a}}.{lanes}, {{b}}.{lanes}, {{c}}.{lanes}",
                SIMD + " " + FP,
            )
        for prefix in ("", "V"):
            add(
                "V105",
                prefix + "SQRT" + suffix,
                "x x",
                f"VFSQRT {{a}}.{lanes}, {{b}}.{lanes}",
                SIMD + " " + FP,
            )
    for op, b in (("VPUNPCKLQDQ", "VZIP1"), ("VPUNPCKHQDQ", "VZIP2")):
        add("V129", op, "x x x", b + " {a}.D2, {b}.D2, {c}.D2", SIMD)
    add("V130", "VPMOVZXDQ", "x x", "VUXTL {a}.S2, {b}.D2", SIMD)
    add("V127", "VPSRLQ", "zero x x", "VMOV {b}.B16, {c}.B16", SIMD)
    add("V127", "VPSRLQ", "in64 x x", "VUSHR {a}, {b}.D2, {c}.D2", SIMD)
    add("V127", "VPSRLQ", "over64 x x", "VEOR {c}.B16, {c}.B16, {c}.B16", SIMD)
    add(
        "V128",
        "VPMULUDQ",
        "x x x",
        [
            "VMOV {a}.S[0], {tmp}",
            "VMOV {b}.S[0], {tmp2}",
            "MUL {tmp2}, {tmp}, {tmp}",
            "VMOV {tmp}, {vec}.D[0]",
            "VMOV {a}.S[2], {tmp}",
            "VMOV {b}.S[2], {tmp2}",
            "MUL {tmp2}, {tmp}, {tmp}",
            "VMOV {tmp}, {vec}.D[1]",
            "VMOV {vec}.B16, {c}.B16",
        ],
        SIMD,
        implementation="mul-even-u32-to-u64",
    )
    for op, target, kind in (
        ("CRC32B", "CRC32CB", "b"),
        ("CRC32W", "CRC32CH", "g"),
        ("CRC32L", "CRC32CW", "g"),
        ("CRC32Q", "CRC32CX", "g"),
    ):
        add(
            "V45",
            op,
            kind + " g",
            target + " {a}, {b}",
            "crc32_available",
            implementation="crc32c-word" if op == "CRC32L" else "",
        )
    for op, round_op, mix in (
        ("AESENC", "AESE", "AESMC"),
        ("AESENCLAST", "AESE", ""),
        ("AESDEC", "AESD", "AESIMC"),
        ("AESDECLAST", "AESD", ""),
    ):
        code = [
            "VEOR {vec}.B16, {vec}.B16, {vec}.B16",
            "VMOV {b}.B16, {vec2}.B16",
            round_op + " {vec}.B16, {vec2}.B16",
        ]
        if mix:
            code.append(mix + " {vec2}.B16, {vec2}.B16")
        code.append("VEOR {a}.B16, {vec2}.B16, {b}.B16")
        add("V42", op, "x x", code, SIMD + " aes_available")
    add("V42", "AESIMC", "x x", "AESIMC {a}.B16, {b}.B16", SIMD + " aes_available")
    for op, ident in (("PSHUFL", "V22"), ("VPSHUFD", "V131"), ("PSHUFD", "V22")):
        lines = [f"VMOV {{b}}.S[{{sel{n}}}], {{vec}}.S[{n}]" for n in range(4)]
        add(ident, op, "u8 x x", lines + ["VMOV {vec}.B16, {c}.B16"], SIMD)
    for op, src, dst in (
        ("MOVDDUP", "D[0]", "D2"),
        ("VMOVDDUP", "D[0]", "D2"),
        ("VPBROADCASTB", "B[0]", "B16"),
        ("VPBROADCASTW", "H[0]", "H8"),
        ("VPBROADCASTD", "S[0]", "S4"),
        ("VPBROADCASTQ", "D[0]", "D2"),
        ("VBROADCASTSS", "S[0]", "S4"),
    ):
        ident = "V56" if "DUP" in op else "V33" if op.startswith("VP") else "V74"
        add(ident, op, "x x", f"VDUP {{a}}.{src}, {{b}}.{dst}", SIMD)


def extended_forms():
    for op, width, kind in (("B", 8, "b"), ("W", 16, "g")):
        for name, ident, arm in (("SHL", "S47", "LSL"), ("SHR", "S141", "LSR"), ("SAR", "S141", "ASR")):
            extract = ("SBFX" if name == "SAR" else "UBFX") + " $0, {b}, $" + str(width) + ", {tmp}"
            add(
                ident,
                name + op,
                "cl " + kind,
                f"AND $31, {{a}}, {{tmp2}}; {extract}; {arm} {{tmp2}}, {{tmp}}, {{tmp}}; BFI $0, {{tmp}}, ${width}, {{b}}",
                FLAGS,
            )
        for name in ("ROL", "ROR"):
            for mode in ("cl", "u8"):
                # Duplicate the narrow value periodically so rotation by its width is the identity.
                code = [f"UBFX $0, {{b}}, ${width}, {{tmp}}"]
                for shift in (8, 16) if width == 8 else (16,):
                    code.append(f"ORRW {{tmp}}<<{shift}, {{tmp}}, {{tmp}}")
                code.append(("MOVD {a}, {tmp2}" if mode == "u8" else "MOVD {a}, {tmp2}"))
                if name == "ROL":
                    code.append("NEG {tmp2}, {tmp2}")
                code += ["RORW {tmp2}, {tmp}, {tmp}", f"BFI $0, {{tmp}}, ${width}, {{b}}"]
                add("S142", name + op, mode + " " + kind, code, FLAGS)
    for width, bits in (("Q", 64), ("L", 32)):
        suf = "" if bits == 64 else "W"
        add(
            "S58" if bits == 64 else "S132",
            "BEXTR" + width,
            "g g g",
            f"UBFX $0, {{a}}, $8, {{tmp}}; UBFX $8, {{a}}, $8, {{tmp2}}; CMP ${bits}, {{tmp}}; BHS {{label}}_zero; LSR{suf} {{tmp}}, {{b}}, {{c}}; CMP ${bits}, {{tmp2}}; BHS {{label}}_done; MOVD $-1, {{tmp}}; LSL{suf} {{tmp2}}, {{tmp}}, {{tmp}}; BIC{suf} {{tmp}}, {{c}}, {{c}}; B {{label}}_done; {{label}}_zero:; MOVD ZR, {{c}}; {{label}}_done:",
            FLAGS,
        )
        for src, operation in (("BT", ""), ("BTS", "ORR"), ("BTR", "BIC"), ("BTC", "EOR")):
            if bits != 64:
                continue
            code = ["LSR {a}, {b}, {tmp}", "AND $1, {tmp}, {CF}"]
            if operation:
                code += ["MOVD $1, {tmp}", "LSL {a}, {tmp}, {tmp}", operation + " {tmp}, {b}, {b}"]
            add("S54" if not operation else "S55", src + width, "g g", code, "virtual_carry")
        for name, ident in (("ADCX", "S68"), ("ADOX", "S69")):
            flag = "CF" if name == "ADCX" else "OF"
            code = [
                f"ADDS{suf} {{a}}, {{b}}, {{tmp}}",
                "CSET HS, {tmp2}",
                f"ADDS{suf} {{{flag}}}, {{tmp}}, {{b}}",
                "CSET HS, {tmp}",
                f"ORR {{tmp}}, {{tmp2}}, {{{flag}}}",
            ]
            add(ident, name + width, "g g", code, "virtual_flags outputs_contract")

        def combine_shift(op, ident, left, mode):
            arg = "u8" if mode == "imm" else "cl"
            code = [
                ("MOVD {a}, {tmp}" if mode == "imm" else "MOVD {a}, {tmp}"),
                f"AND ${bits - 1}, {{tmp}}, {{tmp}}",
                "CBZ {tmp}, {label}_done",
                f"MOVD ${bits}, {{tmp2}}",
                "SUB {tmp}, {tmp2}, {tmp2}",
                ("LSR" if left else "LSL") + suf + " {tmp2}, {b}, {tmp2}",
                ("LSL" if left else "LSR") + suf + " {tmp}, {c}, {tmp}",
                "ORR" + suf + " {tmp2}, {tmp}, {c}",
                "{label}_done:",
            ]
            add(
                ident,
                op,
                arg + " g g",
                code,
                FLAGS + (" zero_count_high_half_preserved" if bits == 32 else ""),
            )

        for opname, left, ident in (
            ("SHL", True, "S94" if bits == 64 else "S96"),
            ("SHR", False, "S95" if bits == 64 else "S96"),
        ):
            for mode in ("imm", "reg"):
                combine_shift(opname + width, ident, left, mode)
        add(
            "S53" if bits == 64 else "S129",
            "POPCNT" + width,
            "g g",
            [
                ("MOVD" if bits == 64 else "MOVWU") + " {a}, {tmp}",
                "VEOR {vec}.B16, {vec}.B16, {vec}.B16",
                "VMOV {tmp}, {vec}.D[0]",
                "VCNT {vec}.B16, {vec}.B16",
                "VUADDLV {vec}.B16, {vec}",
                "VMOV {vec}.H[0], {b}",
            ],
            SIMD + " " + FLAGS,
        )
    add(
        "S133",
        "BZHIL",
        "g g g",
        "AND $255, {a}, {tmp}; MOVWU {b}, {c}; CMP $32, {tmp}; BHS {label}_done; MOVD $-1, {tmp2}; LSLW {tmp}, {tmp2}, {tmp2}; BICW {tmp2}, {c}, {c}; {label}_done:",
        FLAGS,
    )
    add(
        "S93", "IMUL3W", "imm16 g g", "MOVD {a}, {tmp}; MUL {tmp}, {b}, {tmp}; BFI $0, {tmp}, $16, {c}", FLAGS
    )
    for op, i, calc in (
        ("BSFW", "S123", "RBITW {tmp}, {tmp}; CLZW {tmp}, {tmp}"),
        ("BSRW", "S124", "CLZW {tmp}, {tmp}; EOR $31, {tmp}, {tmp}"),
        ("TZCNTW", "S126", "ORR $65536, {tmp}, {tmp}; RBITW {tmp}, {tmp}; CLZW {tmp}, {tmp}"),
        ("LZCNTW", "S128", "CLZW {tmp}, {tmp}; SUB $16, {tmp}, {tmp}"),
    ):
        add(
            i,
            op,
            "g g",
            "MOVHU {a}, {tmp}; " + calc + "; BFI $0, {tmp}, $16, {b}",
            FLAGS + (" nonzero_input" if op.startswith("BS") else " source_opcode_verified"),
        )
    add(
        "S129",
        "POPCNTW",
        "g g",
        "MOVHU {a}, {tmp}; VEOR {vec}.B16, {vec}.B16, {vec}.B16; VMOV {tmp}, {vec}.D[0]; VCNT {vec}.B16, {vec}.B16; VUADDLV {vec}.B16, {vec}; VMOV {vec}.H[0], {tmp}; BFI $0, {tmp}, $16, {b}",
        SIMD + " " + FLAGS,
    )
    for ident, op, t in (("S89", "LAHF", ""), ("S90", "SAHF", "")):
        code = ["MOVD $2, {tmp}"] if op == "LAHF" else []
        for name, bit in (("CF", 0), ("PF", 2), ("AF", 4), ("ZF", 6), ("SF", 7)):
            if op == "LAHF":
                code.append(f"BFI ${bit}, {{{name}}}, $1, {{tmp}}")
            else:
                code.append(f"UBFX ${8 + bit}, {{AX}}, $1, {{{name}}}")
        if op == "LAHF":
            code.append("BFI $8, {tmp}, $8, {AX}")
        add(ident, op, "", code, "virtual_flags source_opcode_verified")
    for width, n, kind, move in (
        ("B", 8, "b", "MOVBU"),
        ("W", 16, "g", "MOVHU"),
        ("L", 32, "g", "MOVWU"),
        ("Q", 64, "g", "MOVD"),
    ):
        load = (
            f"{move} {{AX}}, {{tmp}}; {move} {{b}}, {{tmp2}}; CMP {{tmp2}}, {{tmp}}; BNE {{label}}_mismatch; "
        )
        write = f"BFI $0, {{a}}, ${n}, {{b}}" if n < 32 else f"{move} {{a}}, {{b}}"
        fail = f"BFI $0, {{tmp2}}, ${n}, {{AX}}" if n < 32 else f"{move} {{tmp2}}, {{AX}}"
        add(
            "C41" if n < 32 else "C40",
            "CMPXCHG" + width,
            kind + " " + kind,
            load + write + "; B {label}_done; {label}_mismatch:; " + fail + "; {label}_done:",
            FLAGS + " no_lock",
        )
    add(
        "S157",
        "DIVQ",
        "g",
        "MOVD {a}, {tmp}; MOVD $64, {tmp2}; {label}_div:; ADDS {AX}, {AX}, {AX}; ADCS {DX}, {DX}, {DX}; BCS {label}_sub; CMP {tmp}, {DX}; BLO {label}_next; {label}_sub:; SUB {tmp}, {DX}, {DX}; ORR $1, {AX}, {AX}; {label}_next:; SUB $1, {tmp2}, {tmp2}; CBNZ {tmp2}, {label}_div",
        FLAGS + " unsigned_div_no_fault",
    )
    for op, width, t in (
        ("ADCQ", "Q", "ADC"),
        ("SBBL", "L", "SBCW"),
        ("IMULQ", "Q", "MUL"),
        ("TESTW", "W", "TSTW"),
    ):
        load = {"Q": "MOVD", "L": "MOVWU", "W": "MOVHU"}[width]
        if op == "TESTW":
            code = load + " {a}, {tmp}; LSLW $16, {tmp}, {tmp}; LSLW $16, {b}, {tmp2}; TSTW {tmp}, {tmp2}"
            req = "test_flags_contract"
        else:
            code = load + " {a}, {tmp}; " + t + " {tmp}, {b}, {b}"
            req = FLAGS + ({"ADCQ": " carry_is_x86_cf", "SBBL": " carry_is_no_borrow"}.get(op, ""))
        add("S144", op, "mem g", code, req + " " + MEM + " no_lock")
    add(
        "S144",
        "CMPB",
        "b mem",
        "MOVBU {b}, {tmp}; LSLW $24, {tmp}, {tmp}; LSLW $24, {a}, {tmp2}; CMPW {tmp}, {tmp2}",
        CMP + " " + MEM + " no_lock",
    )
    # Retain ordinary narrow RMW access widths. LOCK-prefixed forms use a different contract.
    for op, load, store, calc, kind, req in (
        ("ADCB", "MOVBU", "MOVB", "ADC {a}, {tmp}, {tmp}", "b", "carry_is_x86_cf"),
        ("ADCW", "MOVHU", "MOVH", "ADC {a}, {tmp}, {tmp}", "g", "carry_is_x86_cf"),
        ("SBBL", "MOVWU", "MOVW", "SBCW {a}, {tmp}, {tmp}", "g", "carry_is_no_borrow"),
        ("INCQ", "MOVD", "MOVD", "ADD $1, {tmp}, {tmp}", "", ""),
        ("NEGW", "MOVHU", "MOVH", "NEG {tmp}, {tmp}", "", ""),
        ("NOTB", "MOVBU", "MOVB", "MVN {tmp}, {tmp}", "", ""),
    ):
        mem = "{b}" if kind else "{a}"
        add(
            "S145",
            op,
            (kind + " mem").strip(),
            f"{load} {mem}, {{tmp}}; {calc}; {store} {{tmp}}, {mem}",
            " ".join(x for x in (MEM, "no_lock", FLAGS if op != "NOTB" else "", req) if x),
        )


def scalar_flag_forms():
    for op, native, borrow in (("ADDQ", "ADDS", "HS"), ("SUBQ", "SUBS", "LO")):
        add(
            "S67",
            op,
            "g g",
            [
                "EOR {a}, {b}, {tmp}",
                native + " {a}, {b}, {b}",
                "CSET " + borrow + ", {CF}",
                "CSET EQ, {ZF}",
                "CSET MI, {SF}",
                "CSET VS, {OF}",
                "EOR {b}, {tmp}, {tmp}",
                "UBFX $4, {tmp}, $1, {AF}",
                "MOVBU {b}, {tmp}",
                "EOR {tmp}>>4, {tmp}, {tmp}",
                "EOR {tmp}>>2, {tmp}, {tmp}",
                "EOR {tmp}>>1, {tmp}, {tmp}",
                "AND $1, {tmp}, {tmp}",
                "EOR $1, {tmp}, {PF}",
            ],
            "virtual_flags",
        )
    for op in ("CMOVQPS", "CMOVQPC", "CMOVLPS", "CMOVLPC", "CMOVWPS", "CMOVWPC"):
        size = op[4]
        select = "CSELW" if size == "L" else "CSEL"
        code = [
            "CMP $0, {PF}",
            select
            + (" NE" if op.endswith("PS") else " EQ")
            + ", {a}, {b}, "
            + ("{tmp}" if size == "W" else "{b}"),
        ]
        if size == "W":
            code.append("BFI $0, {tmp}, $16, {b}")
        add("S102", op, "g g", code, "virtual_parity outputs_contract")
    for left in (False, True):
        for mode in ("u8", "cl"):
            masked = [
                "MOVD {a}, {tmp}",
                "AND $31, {tmp}, {tmp}",
                "CBZ {tmp}, {label}_done",
                "MOVHU {b}, {tmp2}",
                "MOVHU {c}, {tmp3}",
            ]
            if left:
                masked += [
                    "ORR {tmp3}<<16, {tmp2}, {tmp2}",
                    "LSLW {tmp}, {tmp2}, {tmp2}",
                    "LSRW $16, {tmp2}, {tmp2}",
                ]
            else:
                masked += ["ORR {tmp2}<<16, {tmp3}, {tmp2}", "LSRW {tmp}, {tmp2}, {tmp2}"]
            masked += ["BFI $0, {tmp2}, $16, {c}", "{label}_done:"]
            add(
                "S97",
                "SHLW" if left else "SHRW",
                mode + " g g",
                masked,
                FLAGS + " double_shift_count_at_most_16",
            )
    # The assembler spells dst:src in the old syntax. Source register and destination can alias.
    for width in ("L", "Q"):
        bits = 32 if width == "L" else 64
        suf = "W" if width == "L" else ""
        for left in (False, True):
            for mode in ("u8", "countcx"):
                code = [
                    "MOVD {a}, {tmp}",
                    f"AND ${bits - 1}, {{tmp}}, {{tmp}}",
                    "CBZ {tmp}, {label}_done",
                    f"MOVD ${bits}, {{tmp2}}",
                    "SUB {tmp}, {tmp2}, {tmp2}",
                    ("LSR" if left else "LSL") + suf + " {tmp2}, {pair_src}, {tmp2}",
                    ("LSL" if left else "LSR") + suf + " {tmp}, {pair_dst}, {tmp}",
                    "ORR" + suf + " {tmp2}, {tmp}, {pair_dst}",
                    "{label}_done:",
                ]
                add(
                    "S98",
                    ("SHL" if left else "SHR") + width,
                    mode + " colon",
                    code,
                    FLAGS + (" zero_count_high_half_preserved" if bits == 32 else ""),
                )


def remaining_forms():
    for width, ident, mov in (("Q", "S103", "MOVD"), ("L", "S104", "MOVWU"), ("W", "S105", "MOVHU")):
        for cc, cond in (("PS", "NE"), ("PC", "EQ")):
            select = "CSELW" if width == "L" else "CSEL"
            dest = "{tmp2}" if width == "W" else "{b}"
            code = [mov + " {a}, {tmp}", "CMP $0, {PF}", f"{select} {cond}, {{tmp}}, {{b}}, {dest}"]
            if width == "W":
                code += ["BFI $0, {tmp2}, $16, {b}"]
            add(ident, "CMOV" + width + cc, "mem g", code, "virtual_parity ordinary_memory outputs_contract")
    for width, bits in (("BW", 8), ("WD", 16), ("DQ", 32)):
        add(
            "V77",
            "KUNPCK" + width,
            "k k k",
            [
                f"UBFX $0, {{a}}, ${bits}, {{tmp}}",
                f"UBFX $0, {{b}}, ${bits}, {{tmp2}}",
                f"ORR {{tmp2}}<<{bits}, {{tmp}}, {{c}}",
            ],
            "mask_registers",
        )
    for shape, groups in (("ex", 1), ("ey", 2), ("ez", 4)):
        for width, bits in (("B", 8), ("W", 16)):
            from plan9_atoms_wide import lane, result, all_lanes

            def pop(i):
                return [
                    f"VMOV {lane('a', i, bits)}, {{tmp}}",
                    "VEOR {vec5}.B16, {vec5}.B16, {vec5}.B16",
                    "VMOV {tmp}, {vec5}.D[0]",
                    "VCNT {vec5}.B16, {vec5}.B16",
                    "VUADDLV {vec5}.B16, {vec5}",
                    "VMOV {vec5}.H[0], {tmp}",
                    f"VMOV {{tmp}}, {result(i, bits)}",
                ]

            add("V84", "VPOPCNT" + width, shape + " " + shape, all_lanes(groups, bits, pop, "b"), SIMD)
    for op, src, dst, signed in (
        ("PACKSSLW", 32, 16, True),
        ("PACKSSWB", 16, 8, True),
        ("PACKUSDW", 32, 16, False),
        ("PACKUSWB", 16, 8, False),
    ):
        import plan9_atoms_wide as w

        def pack(i):
            per = 128 // src
            inp = "b" if i < per else "a"
            return [
                f"VMOV {w.lane(inp, i % per, src)}, {{tmp}}",
                ("MOVW" if src == 32 else "MOVH") + " {tmp}, {tmp}",
                f"MOVD ${-(1 << (dst - 1)) if signed else 0}, {{tmp2}}",
                "CMP {tmp2}, {tmp}",
                "CSEL LT, {tmp2}, {tmp}, {tmp}",
                f"MOVD ${(1 << (dst - int(signed))) - 1}, {{tmp2}}",
                "CMP {tmp2}, {tmp}",
                "CSEL GT, {tmp2}, {tmp}, {tmp}",
                f"VMOV {{tmp}}, {w.result(i, dst)}",
            ]

        add("V16", op, "x x", w.all_lanes(1, dst, pack, "b"), SIMD + " outputs_contract")
    for name in ("VPAVGB", "VPAVGW"):
        s = "B16" if name.endswith("B") else "H8"
        add(
            "V15",
            name,
            "x x x",
            [
                f"VEOR {{a}}.{s}, {{b}}.{s}, {{vec}}.{s}",
                f"VUSHR $1, {{vec}}.{s}, {{vec}}.{s}",
                f"VORR {{a}}.{s}, {{b}}.{s}, {{vec2}}.{s}",
                f"VSUB {{vec}}.{s}, {{vec2}}.{s}, {{c}}.{s}",
            ],
            SIMD,
        )
    for shape, groups in (("x", 1), ("y", 2)):
        for name, j in (("MOVSHDUP", 1), ("MOVSLDUP", 0)):
            from plan9_atoms_wide import all_lanes, lane, result

            seq = all_lanes(
                groups, 32, lambda i: [f"VMOV {lane('a', (i // 2) * 2 + j, 32)}, {result(i, 32)}"], "b"
            )
            if groups == 1:
                add("V56", name, shape + " " + shape, seq, SIMD)
            add("V56", "V" + name, shape + " " + shape, seq, SIMD)
    add(
        "V74",
        "VBROADCASTF128",
        "ptr y",
        "VLD1 {a}, [{vec}.B16]; VMOV {vec}.B16, {b0}.B16; VMOV {vec}.B16, {b1}.B16",
        SIMD + " " + MEM,
    )
    for kind in ("x", "mem"):
        code = ["MOVD {a}, {tmp}", "VDUP {tmp}, {vec}.D2"] if kind == "mem" else ["VDUP {a}.D[0], {vec}.D2"]
        add(
            "V74",
            "VBROADCASTSD",
            kind + " y",
            code + ["VMOV {vec}.B16, {b0}.B16", "VMOV {vec}.B16, {b1}.B16"],
            SIMD + (" " + MEM if kind == "mem" else ""),
        )


def vex_group_forms():
    """Replay lane-local 128-bit VEX semantics in each YMM half, keeping one shared count where required."""
    import re

    existing = {(f.op, f.args) for f in FORMS}
    independent = {
        "V11",
        "V15",
        "V18",
        "V21",
        "V22",
        "V25",
        "V30",
        "V31",
        "V46",
        "V47",
        "V48",
        "V50",
        "V51",
        "V52",
        "V53",
        "V56",
        "V72",
        "V96",
        "V97",
    }
    for form in FORMS.copy():
        if not form.op.startswith("V") or "x" not in form.args:
            continue
        shared = set()
        if set(form.corpus) & independent:
            pass
        elif "V105" in form.corpus and form.op.endswith(("PS", "PD")):
            pass
        elif "V29" in form.corpus and form.args == ("x", "x", "x"):
            shared = {0}  # x86's non-V shifts read one count from the low 64 bits of the source XMM.
        elif "V33" in form.corpus or form.op in ("VBROADCASTSS",):
            shared = {0}
        else:
            continue
        args = tuple("y" if x == "x" and i not in shared else x for i, x in enumerate(form.args))
        if args == form.args or (form.op, args) in existing:
            continue
        replace = {"abcde"[i] for i, k in enumerate(args) if k == "y"}

        def code(imm, form=form, replace=replace):
            body = form.code(imm) if callable(form.code) else form.code
            out = []
            for group in range(2):

                def chunk(m):
                    name = m[1]
                    return "{" + name[0] + str(group) + "}" if name.rstrip("0") in replace else m[0]

                for line in body:
                    out.append(
                        re.sub(r"\{([abcde]0?)\}", chunk, line).replace(
                            "{label}", "{label}_group" + str(group)
                        )
                    )
            return out

        add(" ".join(form.corpus), form.op, " ".join(args), code, " ".join(form.requires))
        existing.add((form.op, args))
    for op, width in (("VPMOVMSKB", 8), ("VMOVMSKPS", 32), ("VMOVMSKPD", 64)):
        from plan9_atoms_wide import lane

        seq = ["MOVD ZR, {tmp2}"]
        for i in range(256 // width):
            seq += [
                f"VMOV {lane('a', i, width)}, {{tmp}}",
                f"LSR ${width - 1}, {{tmp}}, {{tmp}}",
                f"ORR {{tmp}}<<{i}, {{tmp2}}, {{tmp2}}",
            ]
        add("V26", op, "y g", seq + ["MOVWU {tmp2}, {b}"], SIMD)
    for bits, suffix, ld in ((8, "B", "MOVBU"), (16, "W", "MOVHU"), (32, "D", "MOVWU"), (64, "Q", "MOVD")):
        for group, shape in ((1, "x"), (2, "y")):
            arr = {8: "B16", 16: "H8", 32: "S4", 64: "D2"}[bits]
            code = [ld + " {a}, {tmp}", f"VDUP {{tmp}}, {{b0}}.{arr}"]
            if group == 2:
                code += ["VMOV {b0}.B16, {b1}.B16"]
            add("V33", "VPBROADCAST" + suffix, "mem " + shape, code, SIMD + " " + MEM)
            if bits == 32:
                add("V74", "VBROADCASTSS", "mem " + shape, code, SIMD + " " + MEM)
    for suffix, bits in (("B", 8), ("W", 16), ("D", 32), ("Q", 64)):
        load = {8: "MOVBU", 16: "MOVHU", 32: "MOVWU", 64: "MOVD"}[bits]
        store = {8: "MOVB", 16: "MOVH", 32: "MOVW", 64: "MOVD"}[bits]
        lane = {8: "B", 16: "H", 32: "S", 64: "D"}[bits]
        n = 128 // bits
        for prefix in ("", "V"):

            def extract(imm, n=n, lane=lane, store=store):
                return [f"VMOV {{b}}.{lane}[{imm & (n - 1)}], {{tmp}}", store + " {tmp}, {c}"]

            add("V32", prefix + "PEXTR" + suffix, "u8 x mem", extract, SIMD + " " + MEM)

            def insert(imm, n=n, lane=lane, load=load, vex=bool(prefix)):
                dst = "{d}" if vex else "{c}"
                return [
                    load + " {b}, {tmp}",
                    "VMOV {c}.B16, {vec}.B16",
                    f"VMOV {{tmp}}, {{vec}}.{lane}[{imm & (n - 1)}]",
                    "VMOV {vec}.B16, " + dst + ".B16",
                ]

            add(
                "V32",
                prefix + "PINSR" + suffix,
                "u8 mem x" + (" x" if prefix else ""),
                insert,
                SIMD + " " + MEM,
            )
    for op, bits, ld, st in (("VMOVSS", 32, "MOVWU", "MOVW"), ("VMOVSD", 64, "MOVD", "MOVD")):
        lane = "S" if bits == 32 else "D"
        add(
            "V05",
            op,
            "mem x",
            [ld + " {a}, {tmp}", "VEOR {b}.B16, {b}.B16, {b}.B16", f"VMOV {{tmp}}, {{b}}.{lane}[0]"],
            SIMD + " " + MEM,
        )
        add("V05", op, "x mem", [f"VMOV {{a}}.{lane}[0], {{tmp}}", st + " {tmp}, {b}"], SIMD + " " + MEM)


def widening_and_permute(add):
    from plan9_atoms_wide import all_lanes, lane, result

    for fromtag, source, to, output in (
        ("B", 8, "W", 16),
        ("B", 8, "D", 32),
        ("B", 8, "Q", 64),
        ("W", 16, "D", 32),
        ("W", 16, "Q", 64),
        ("D", 32, "Q", 64),
    ):
        for sign in ("ZX", "SX"):
            stem = "PMOV" + sign + fromtag + to
            for vex in (False, True):
                for groups, shape in ((1, "x"), (2, "y")) if vex else ((1, "x"),):
                    for src in ("x", "mem", "idx") if groups == 2 else ("mem", "idx"):

                        def widen(i):
                            if src == "x":
                                seq = [f"VMOV {lane('a', i, source)}, {{tmp}}"]
                            else:
                                load = {8: "MOVBU", 16: "MOVHU", 32: "MOVWU"}[source]
                                seq = [f"{load} {i * source // 8}({{tmp2}}), {{tmp}}"]
                            if sign == "SX":
                                seq.append(f"SBFX $0, {{tmp}}, ${source}, {{tmp}}")
                            return seq + [f"VMOV {{tmp}}, {result(i, output)}"]

                        code = all_lanes(groups, output, widen, "b")
                        if src in ("mem", "idx"):
                            code = (
                                (
                                    ["ADD {idx}<<{shift}, {base}, {tmp2}"]
                                    if src == "idx"
                                    else ["MOVD {base}, {tmp2}"]
                                )
                                + ["ADD ${disp}, {tmp2}, {tmp2}"]
                                + code
                            )
                        add(
                            "V20",
                            ("V" if vex else "") + stem,
                            src + " " + shape,
                            code,
                            SIMD + (" " + MEM if src != "x" else ""),
                        )
    for bits, suffix in ((32, "PS"), (64, "PD")):
        for shape, groups in (("x", 1), ("y", 2)):
            for src in ("reg", "mem"):

                def lane_permute(i):
                    # Variable-control VPERMILPD uses bit 1 of each 64-bit index.
                    base = i // (128 // bits) * (128 // bits)
                    seq = (
                        [f"VMOV {lane('a', i, bits)}, {{tmp}}"]
                        if src == "reg"
                        else [("MOVWU" if bits == 32 else "MOVD") + f" {i * bits // 8}({{tmp4}}), {{tmp}}"]
                    )
                    seq += ["AND $3, {tmp}, {tmp}"] if bits == 32 else ["UBFX $1, {tmp}, $1, {tmp}"]
                    seq += [f"VMOV {lane('b', base, bits)}, {{tmp2}}"]
                    for j in range(1, 128 // bits):
                        seq += [
                            f"VMOV {lane('b', base + j, bits)}, {{tmp3}}",
                            f"CMP ${j}, {{tmp}}",
                            "CSEL EQ, {tmp3}, {tmp2}, {tmp2}",
                        ]
                    return seq + [f"VMOV {{tmp2}}, {result(i, bits)}"]

                args = (shape if src == "reg" else "mem") + " " + shape + " " + shape
                if any(f.op == "VPERMIL" + suffix and f.args == tuple(args.split()) for f in FORMS):
                    continue
                seq = all_lanes(groups, bits, lane_permute, "c")
                if src == "mem":
                    seq = ["MOVD {base}, {tmp4}", "ADD ${disp}, {tmp4}, {tmp4}"] + seq
                add(
                    "V24",
                    "VPERMIL" + suffix,
                    args,
                    seq,
                    SIMD + " outputs_contract" + (" " + MEM if src == "mem" else ""),
                )
