"""Conservative architectural effects used by the static data-flow analysis."""

import re

from avx_effects import avx_effect

XFLAGS = ("CF", "OF", "SF", "ZF", "AF", "PF")
CONDITIONS = {
    "A": ("CF", "ZF"),
    "HI": ("CF", "ZF"),
    "NBE": ("CF", "ZF"),
    "AE": ("CF",),
    "NB": ("CF",),
    "NC": ("CF",),
    "CC": ("CF",),
    "B": ("CF",),
    "C": ("CF",),
    "CS": ("CF",),
    "LO": ("CF",),
    "NAE": ("CF",),
    "BE": ("CF", "ZF"),
    "LS": ("CF", "ZF"),
    "NA": ("CF", "ZF"),
    "E": ("ZF",),
    "EQ": ("ZF",),
    "Z": ("ZF",),
    "NE": ("ZF",),
    "NZ": ("ZF",),
    "G": ("ZF", "SF", "OF"),
    "GT": ("ZF", "SF", "OF"),
    "NLE": ("ZF", "SF", "OF"),
    "GE": ("SF", "OF"),
    "NL": ("SF", "OF"),
    "L": ("SF", "OF"),
    "LT": ("SF", "OF"),
    "NGE": ("SF", "OF"),
    "LE": ("ZF", "SF", "OF"),
    "NG": ("ZF", "SF", "OF"),
    "MI": ("SF",),
    "S": ("SF",),
    "PL": ("SF",),
    "NS": ("SF",),
    "O": ("OF",),
    "OS": ("OF",),
    "NO": ("OF",),
    "OC": ("OF",),
    "P": ("PF",),
    "PE": ("PF",),
    "PS": ("PF",),
    "NP": ("PF",),
    "PO": ("PF",),
    "PC": ("PF",),
}
ARM_BRANCH = {
    "EQ": "Z",
    "NE": "Z",
    "CS": "C",
    "HS": "C",
    "CC": "C",
    "LO": "C",
    "MI": "N",
    "PL": "N",
    "VS": "V",
    "VC": "V",
    "HI": "CZ",
    "LS": "CZ",
    "GE": "NV",
    "LT": "NV",
    "GT": "ZNV",
    "LE": "ZNV",
}
ALIASES = {
    small: full
    for full, parts in {
        "AX": ("AL", "AH", "EAX", "RAX"),
        "BX": ("BL", "BH", "EBX", "RBX"),
        "CX": ("CL", "CH", "ECX", "RCX"),
        "DX": ("DL", "DH", "EDX", "RDX"),
        "SI": ("SIB", "SIL", "ESI", "RSI"),
        "DI": ("DIB", "DIL", "EDI", "RDI"),
        "BP": ("BPB", "BPL", "EBP", "RBP"),
        "SP": ("SPB", "SPL", "ESP", "RSP"),
    }.items()
    for small in parts
}


def unit(name, arch):
    if arch == "amd64":
        if re.fullmatch(r"[XYZ]\d+", name):
            return "Z" + name[1:]
        if m := re.fullmatch(r"(R\d+)[BWD]", name):
            return m[1]
        return ALIASES.get(name, name)
    if re.fullmatch(r"[VFZ]\d+", name):
        return "Z" + name[1:]
    return name


def memory_width(op, operands):
    # Width of the transfer, in bits, independent of a widening destination.
    # SETcc only writes the low byte, so the destination keeps its old high bits.
    if op.startswith("SET"):
        return 8
    if op in {"INSERTPS", "VINSERTPS"}:
        return 32
    if m := re.fullmatch(r"CRC32([BWLQ])", op):
        return dict(B=8, W=16, L=32, Q=64)[m[1]]
    if m := re.fullmatch(r"MOV([BWLQ])(?:[WLQ][ZS]X)?", op):
        return dict(B=8, W=16, L=32, Q=64)[m[1]]
    if op.endswith(("SS", "SD")) and op.startswith(("MOV", "ADD", "MUL", "SUB", "DIV", "V")):
        return 32 if op.endswith("SS") else 64
    if op in {
        "MOVOU",
        "MOVOA",
        "MOVUPS",
        "MOVAPS",
        "MOVUPD",
        "MOVAPD",
        "MOVDQU",
        "MOVDQA",
        "ADDPD",
        "ADDPS",
        "MULPD",
        "MULPS",
        "PXOR",
        "PSUBB",
        "PCMPGTB",
        "PANDN",
        "PCMPEQB",
        "PCMPEQW",
        "PCMPEQL",
        "PCMPEQQ",
    }:
        return 128
    if op.startswith("V") and any(o.get("register", "")[:1] in {"X", "Y", "Z"} for o in operands):
        # Broadcast, gather, scalar/packed converts and masks can have a footprint
        # smaller than the destination register. Do not infer their widths here.
        if re.fullmatch(
            r"V(?:MOV(?:DQU|DQA|UPS|UPD|APS|APD)(?:8|16|32|64)?|(?:ADD|MUL|SUB)(?:PS|PD)|PXOR)", op
        ):
            return max(
                ({"X": 128, "Y": 256, "Z": 512}.get(o.get("register", "")[:1], 0) for o in operands),
                default=0,
            )
    if m := re.fullmatch(
        r"(?:ADD|SUB|ADC|SBB|INC|DEC|XOR|AND|OR|NOT|NEG|CMP|TEST|SHL|SHR|SAR|ROL|ROR|BSF|BSR|LZCNT|TZCNT|POPCNT)([BWLQ])",
        op,
    ):
        return dict(B=8, W=16, L=32, Q=64)[m[1]]
    return 0


def effects(ins, arch, flow):
    op, operands = ins["op"], ins["operands"]
    count = len(operands)
    read, write, memory, gaps, undefined = set(), set(), [], [], []
    roles = None
    width = (
        memory_width(op, operands)
        if arch == "amd64"
        else {
            "MOVB": 8,
            "MOVBU": 8,
            "MOVH": 16,
            "MOVHU": 16,
            "MOVW": 32,
            "MOVWU": 32,
            "MOVD": 64,
            "FMOVD": 64,
            "FMOVS": 32,
        }.get(op, 0)
    )
    is_call = flow == "call"
    lane = None
    if arch == "amd64":
        if effect := avx_effect(op, operands):
            roles, width, lane = effect
            if lane["operation"] in {"ktest", "kortest", "test"}:
                write.update(XFLAGS)
        elif op in {"SHLXQ", "SHRXQ", "SARXQ", "BZHIQ"} and count == 3:
            if (
                operands[0].get("register_class") == "general-purpose"
                and operands[1].get("kind") in {"register", "memory"}
                and operands[2].get("register_class") == "general-purpose"
            ):
                roles, width = ["read", "read", "write"], 64
        elif op.startswith("J") and op[1:] in CONDITIONS:
            read.update(CONDITIONS[op[1:]])
            roles = ["target"]
        elif op in {"JCXZ", "JECXZ", "JRCXZ", "JCXZW", "JCXZL", "JCXZQ"}:
            read.add("CX")
            roles = ["target"]
        elif op in {"LOOP", "LOOPE", "LOOPZ", "LOOPNE", "LOOPNZ"}:
            read.add("CX")
            write.add("CX")
            if op != "LOOP":
                read.add("ZF")
            roles = ["target"]
        elif op in {"RET", "RETQ", "NOP", "VZEROUPPER"}:
            roles = [] if not count else None
            if op == "VZEROUPPER":
                read.update(f"Z{i}" for i in range(16))
                write.update(read)
        elif op in {"JMP", "JMPQ", "CALL", "CALLQ"}:
            roles = ["target"]
        elif op in {"LEAL", "LEAQ"} and count == 2:
            roles = ["address", "write"]
        elif re.fullmatch(
            r"MOV(?:[BWLQ](?:[WLQ][ZS]X)?|OU|OA|UPS|APS|UPD|APD|DQU|DQA|SD|SS|LHPS|HLPS)", op
        ) or re.fullmatch(r"VMOV(?:DQU|DQA|UPS|UPD|APS|APD)(?:8|16|32|64)?", op):
            if count == 2:
                roles = ["read", "write"]
        elif (
            op in {"CRC32B", "CRC32W", "CRC32L", "CRC32Q"}
            and count == 2
            and operands[0]["kind"] in {"register", "memory"}
            and operands[1]["kind"] == "register"
        ):
            roles = ["read", "read-write"]
        elif re.fullmatch(r"(?:TEST|CMP)[BWLQ]", op) and count == 2:
            roles = ["read", "read"]
            write.update(XFLAGS)
            if op.startswith("TEST"):
                undefined.append("AF")
        elif re.fullmatch(r"(?:ADD|SUB|XOR|AND|OR|ADC|SBB|SHL|SHR|SAR|ROL|ROR)[BWLQ]", op) and count == 2:
            roles = ["read", "read-write"]
            write.update(("CF", "OF") if op.startswith(("ROL", "ROR")) else XFLAGS)
            if op.startswith(("ADC", "SBB")):
                read.add("CF")
            if op.startswith(("SH", "SA", "RO")):
                read.update(write)  # count zero preserves flags
            if op.startswith(("AND", "XOR", "OR")):
                undefined.append("AF")
            if (
                op in ("XORL", "XORQ", "SUBL", "SUBQ")
                and operands[0].get("register")
                and operands[0].get("register") == operands[1].get("register")
            ):
                roles = ["ignore", "write"]
        elif re.fullmatch(r"(?:INC|DEC|NEG|NOT)[BWLQ]", op) and count == 1:
            roles = ["read-write"]
            if not op.startswith("NOT"):
                write.update(XFLAGS if op.startswith("NEG") else XFLAGS[1:])
        elif re.fullmatch(r"(?:BSF|BSR|TZCNT|LZCNT|POPCNT)[WLQ]", op) and count == 2:
            roles = ["read", "read-write" if op.startswith(("BSF", "BSR")) else "write"]
            write.update(XFLAGS)
            if op.startswith(("BSF", "BSR")):
                undefined.extend(x for x in XFLAGS if x != "ZF")
            elif op.startswith(("TZCNT", "LZCNT")):
                undefined.extend(x for x in XFLAGS if x not in {"CF", "ZF"})
        elif re.fullmatch(
            r"(?:V?(?:ADD|MUL|SUB)(?:SS|SD|PS|PD)|V?P(?:XOR|AND|OR|ADD[BWLQD]|CMPEQ[BWLQD])|V?SHUF(?:PS|PD)|PSHUFD|PMOVMSKB)",
            op,
        ):
            if op in {"PSHUFD", "PMOVMSKB"} or op.startswith("V"):
                roles = ["read"] * (count - 1) + ["write"]
            elif count >= 2:
                roles = ["read"] * (count - 1) + ["read-write"]
        elif (
            op == "VPMOVMSKB"
            and count == 2
            and re.fullmatch(r"[XY]\d+", operands[0].get("register", ""))
            and operands[1].get("register_class") == "general-purpose"
        ):
            roles = ["read", "write"]
        elif (
            op == "VPCMPB"
            and count == 4
            and operands[0].get("kind") == "immediate"
            and re.fullmatch(r"[XYZ]\d+", operands[1].get("register", ""))
            and re.fullmatch(operands[1]["register"][0] + r"\d+", operands[2].get("register", ""))
            and operands[3].get("register_class") == "mask"
        ):
            # Unmasked byte comparison defines one predicate bit per byte.
            roles = ["read", "read", "read", "write"]
        elif op == "KTESTQ" and count == 2 and all(o.get("register_class") == "mask" for o in operands):
            roles = ["read", "read"]
            write.update(XFLAGS)
        elif (
            op == "KMOVQ"
            and count == 2
            and all(o.get("register_class") in {"mask", "general-purpose"} for o in operands)
            and any(o.get("register_class") == "mask" for o in operands)
        ):
            roles = ["read", "write"]
        elif op in {"PSUBB", "PCMPGTB", "PANDN"} and count == 2:
            roles = ["read", "read-write"]
        elif (
            op in {"VPSRLD", "VPANDD", "VPSLLVD", "VPORD"}
            and count == 3
            and re.fullmatch(r"[XYZ]\d+", operands[2].get("register", ""))
        ):
            vector = re.compile(operands[2]["register"][0] + r"\d+")
            first_ok = (
                operands[0].get("kind") == "immediate"
                if op == "VPSRLD"
                else vector.fullmatch(operands[0].get("register", ""))
            )
            if first_ok and vector.fullmatch(operands[1].get("register", "")):
                roles = ["read", "read", "write"]
        elif (
            op == "VPBROADCASTD"
            and count == 2
            and operands[0].get("register_class") == "general-purpose"
            and re.fullmatch(r"[XYZ]\d+", operands[1].get("register", ""))
        ):
            roles = ["read", "write"]
        elif op == "INSERTPS" and count == 3:
            roles = ["read", "read", "read-write"]
        elif op == "VINSERTPS" and count == 4:
            roles = ["read", "read", "read", "write"]
        elif op == "VPDPBUSD" and count == 3 and ins.get("encoding_evidence"):
            roles = ["read", "read", "read-write"]
        elif op.startswith("SET") and op[3:] in CONDITIONS and count == 1:
            read.update(CONDITIONS[op[3:]])
            roles = ["write"]
        elif op in {"CLC", "STC", "CMC"} and not count:
            roles = []
            write.add("CF")
            if op == "CMC":
                read.add("CF")
    else:
        cond = op[1:].lstrip(".") if op.startswith("B") else ""
        if cond in ARM_BRANCH:
            roles = ["target"]
            read.update(ARM_BRANCH[cond])
        elif op in {"CBZ", "CBNZ", "CBZW", "CBNZW", "TBZ", "TBNZ"}:
            roles = ["read"] * (count - 1) + ["target"]
        elif op in {"RET", "NOP"} and not count:
            roles = []
        elif op in {"JMP", "B", "CALL", "BL", "BR", "BLR"} and count == 1:
            roles = ["target"]
        elif re.fullmatch(r"F?MOV(?:BU?|HU?|WU?|D|S)", op) and count == 2:
            roles = ["read", "write"]
        elif (
            op in {"CRC32CB", "CRC32CH", "CRC32CW", "CRC32CX"}
            and count in (2, 3)
            and all(arg["kind"] == "register" for arg in operands)
        ):
            roles = ["read", "read-write"] if count == 2 else ["read", "read", "write"]
        elif re.fullmatch(r"(?:CMP|CMN|TST)W?", op) and count == 2:
            roles = ["read"] * 2
            write.update("NZCV")
        elif re.fullmatch(r"(?:ADD|SUB|AND|ORR|EOR|LSL|LSR|ASR)S?W?", op) and count in (2, 3):
            roles = ["read"] * (count - 1) + ["read-write" if count == 2 else "write"]
            if re.search("SW?$", op):
                write.update("NZCV")
    if roles is None or len(roles) != count:
        roles = ["unknown"] * count
        gaps.append("unmodelled-instruction-effects:" + op)
    if is_call:
        gaps.append("call-effects-require-summary")
    for i, (arg, role) in enumerate(zip(operands, roles)):
        kind = arg["kind"]
        for reg in ("base", "index"):
            if arg.get(reg):
                read.add(unit(arg[reg], arch))
        if kind == "register":
            key = unit(arg["register"], arch)
            if role in ("read", "read-write", "target", "unknown"):
                read.add(key)
            if role in ("write", "read-write", "unknown"):
                if key not in {"ZR", "RZR"}:
                    write.add(key)
                # Reconstructing the full touched register requires the old high bits.
                if arch == "amd64" and lane is None and (
                    width in {8, 16} or key.startswith("Z") and not op.startswith("V")
                ):
                    read.add(key)
        elif kind == "memory" and role not in {"address", "ignore"}:
            if role == "target" and arg.get("symbol", {}).get("pseudo") == "SB" and not arg.get("base"):
                continue
            access = {
                "operand": i,
                "address": arg,
                "access": "read" if role == "target" else role,
                "width_bits": width,
            }
            if lane and lane.get("memory_operand") == i:
                if "mask" in lane:
                    access.update(
                        mask=lane["mask"],
                        lanes=lane["lanes"],
                        width_bits=lane.get("memory_lane_bits", lane["lane_bits"]),
                    )
                for key in (
                    "index_bits",
                    "signed_index",
                    "partial_completion_on_fault",
                    "ordering",
                    "aligned_to_bytes",
                ):
                    if key in lane:
                        access[key] = lane[key]
            memory.append(access)
        elif kind in {"opaque", "register_range"} and role != "ignore":
            gaps.append("unresolved-operand:" + arg["raw"])
    if lane is not None:
        ins["lane_effect"] = lane
    ins.update(
        reads=sorted(read),
        writes=sorted(write),
        memory=memory,
        width_bits=width,
        gaps=gaps,
        undefined_flags=sorted(undefined),
    )
