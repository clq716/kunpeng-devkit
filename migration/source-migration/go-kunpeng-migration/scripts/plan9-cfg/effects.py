"""Plan 9 汇编指令的保守架构副作用模型，为静态数据流分析提供读写与访存宽度。"""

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
_ARM64_MEM_WIDTH = {
    "MOVB": 8,
    "MOVBU": 8,
    "MOVH": 16,
    "MOVHU": 16,
    "MOVW": 32,
    "MOVWU": 32,
    "MOVD": 64,
    "FMOVD": 64,
    "FMOVS": 32,
}
_X86_128_OPS = frozenset({
    "MOVOU", "MOVOA", "MOVUPS", "MOVAPS", "MOVUPD", "MOVAPD", "MOVDQU", "MOVDQA",
    "ADDPD", "ADDPS", "MULPD", "MULPS", "PXOR", "PSUBB", "PCMPGTB", "PANDN",
    "PCMPEQB", "PCMPEQW", "PCMPEQL", "PCMPEQQ",
    "PSHUFB", "PSHUFD", "PSHUFLW", "PSHUFHW", "SHUFPS", "SHUFPD", "PALIGNR",
    "PUNPCKLBW", "PUNPCKLWD", "PUNPCKLDQ", "PUNPCKLQDQ", "PUNPCKHBW", "PUNPCKHWD",
    "PUNPCKHDQ", "PUNPCKHQDQ",
})
_SIZE_SUFFIX_BITS = {"B": 8, "W": 16, "L": 32, "Q": 64}
# 标量规则已命中但操作数形态不符时返回的占位值：效果按未建模处理，且不再尝试向量分类。
_SHAPE_MISMATCH = object()
# 只读地址、不传数据的预取指令：访存条目记为 prefetch，不得参与到达定义与读写指纹。
PREFETCH_OPS = frozenset({"PREFETCHT0", "PREFETCHT1", "PREFETCHT2", "PREFETCHNTA", "PRFM", "PRFUM"})


def unit(name, arch):
    """将别名/子寄存器名归并到同一逻辑寄存器单元（如 X0/Y0/Z0 -> Z0，EAX -> AX）。"""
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
    """推导 amd64 指令实际访存位宽（与目标寄存器零扩展宽度解耦）；无法安全确定时返回 0。"""
    if op.startswith("SET"):
        return 8
    if op in {"INSERTPS", "VINSERTPS"}:
        return 32
    if m := re.fullmatch(r"CRC32([BWLQ])", op):
        return _SIZE_SUFFIX_BITS[m[1]]
    if m := re.fullmatch(r"CMOV([BWLQ])[A-Z]+", op):
        return _SIZE_SUFFIX_BITS[m[1]]
    if m := re.fullmatch(r"MOV([BWLQ])(?:[WLQ][ZS]X)?", op):
        return _SIZE_SUFFIX_BITS[m[1]]
    if op.endswith(("SS", "SD")) and op.startswith(("MOV", "ADD", "MUL", "SUB", "DIV", "V")):
        return 32 if op.endswith("SS") else 64
    if op in _X86_128_OPS:
        return 128
    if op.startswith("V") and any(o.get("register", "")[:1] in {"X", "Y", "Z"} for o in operands):
        # 广播、gather、转换与掩码指令的访存宽度可能小于目标寄存器，此处仅匹配已知全宽族。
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
        return _SIZE_SUFFIX_BITS[m[1]]
    return 0


def _classify_amd64_scalar(op, operands, read, write, undefined):
    """判定 amd64 标量控制流、传送、算术与位扫描指令的操作数角色和标志位副作用。"""
    count = len(operands)
    if op in {"SHLXQ", "SHRXQ", "SARXQ", "BZHIQ"} and count == 3:
        if (
            operands[0].get("register_class") == "general-purpose"
            and operands[1].get("kind") in {"register", "memory"}
            and operands[2].get("register_class") == "general-purpose"
        ):
            return ["read", "read", "write"], 64
        return _SHAPE_MISMATCH, None
    if op.startswith("J") and op[1:] in CONDITIONS:
        read.update(CONDITIONS[op[1:]])
        return ["target"], None
    if op in {"JCXZ", "JECXZ", "JRCXZ", "JCXZW", "JCXZL", "JCXZQ"}:
        read.add("CX")
        return ["target"], None
    if op in {"LOOP", "LOOPE", "LOOPZ", "LOOPNE", "LOOPNZ"}:
        read.add("CX")
        write.add("CX")
        if op != "LOOP":
            read.add("ZF")
        return ["target"], None
    if op in {"RET", "RETQ", "NOP", "VZEROUPPER"}:
        if op == "VZEROUPPER":
            read.update(f"Z{i}" for i in range(16))
            write.update(read)
        return ([] if not count else _SHAPE_MISMATCH), None
    if op in {"JMP", "JMPQ", "CALL", "CALLQ"}:
        return ["target"], None
    if op in {"LEAL", "LEAQ"} and count == 2:
        return ["address", "write"], None
    if count == 2 and (m := re.fullmatch(r"CMOV([BWLQ])(EQ|NE|LT|LE|GT|GE|CS|CC|MI|PL|VS|VC|HI|LS)", op)):
        # 条件传送：目标寄存器在条件不成立时保留旧值，因此同时读、写目标并读条件标志，不写标志。
        read.update(CONDITIONS[m[2]])
        return ["read", "read-write"], None
    if op in PREFETCH_OPS and count == 1:
        return ["prefetch"], None
    if op in {"PSRLDQ", "PSLLDQ"} and count == 2 and operands[0].get("kind") == "immediate":
        # 整个 xmm 寄存器按字节左/右移，立即数给出行数；不读标志也不访存。
        return ["read", "read-write"], None
    if re.fullmatch(
        r"MOV(?:[BWLQ](?:[WLQ][ZS]X)?|OU|OA|UPS|APS|UPD|APD|DQU|DQA|SD|SS|LHPS|HLPS)", op
    ) or re.fullmatch(r"VMOV(?:DQU|DQA|UPS|UPD|APS|APD)(?:8|16|32|64)?", op):
        return (["read", "write"] if count == 2 else _SHAPE_MISMATCH), None
    if (
        op in {"CRC32B", "CRC32W", "CRC32L", "CRC32Q"}
        and count == 2
        and operands[0]["kind"] in {"register", "memory"}
        and operands[1]["kind"] == "register"
    ):
        return ["read", "read-write"], None
    if re.fullmatch(r"(?:TEST|CMP)[BWLQ]", op) and count == 2:
        write.update(XFLAGS)
        if op.startswith("TEST"):
            undefined.append("AF")
        return ["read", "read"], None
    if re.fullmatch(r"(?:ADD|SUB|XOR|AND|OR|ADC|SBB|SHL|SHR|SAR|ROL|ROR)[BWLQ]", op) and count == 2:
        roles = ["read", "read-write"]
        write.update(("CF", "OF") if op.startswith(("ROL", "ROR")) else XFLAGS)
        if op.startswith(("ADC", "SBB")):
            read.add("CF")
        if op.startswith(("SH", "SA", "RO")):
            read.update(write)  # 移位计数为 0 时保留旧标志位
        if op.startswith(("AND", "XOR", "OR")):
            undefined.append("AF")
        if (
            op in ("XORL", "XORQ", "SUBL", "SUBQ")
            and operands[0].get("register")
            and operands[0].get("register") == operands[1].get("register")
        ):
            roles = ["ignore", "write"]
        return roles, None
    if re.fullmatch(r"(?:INC|DEC|NEG|NOT)[BWLQ]", op) and count == 1:
        if not op.startswith("NOT"):
            write.update(XFLAGS if op.startswith("NEG") else XFLAGS[1:])
        return ["read-write"], None
    if re.fullmatch(r"(?:BSF|BSR|TZCNT|LZCNT|POPCNT)[WLQ]", op) and count == 2:
        write.update(XFLAGS)
        if op.startswith(("BSF", "BSR")):
            undefined.extend(x for x in XFLAGS if x != "ZF")
        elif op.startswith(("TZCNT", "LZCNT")):
            undefined.extend(x for x in XFLAGS if x not in {"CF", "ZF"})
        return ["read", "read-write" if op.startswith(("BSF", "BSR")) else "write"], None
    if op.startswith("SET") and op[3:] in CONDITIONS and count == 1:
        read.update(CONDITIONS[op[3:]])
        return ["write"], None
    if op in {"CLC", "STC", "CMC"} and not count:
        write.add("CF")
        if op == "CMC":
            read.add("CF")
        return [], None
    return None, None


def _classify_amd64_vector(op, operands, ins, write):
    """判定未走 avx_effect 细粒度通道模型的传统 SSE/AVX 指令的操作数读写角色。"""
    count = len(operands)
    if re.fullmatch(
        r"(?:V?(?:ADD|MUL|SUB)(?:SS|SD|PS|PD)|V?P(?:XOR|AND|OR|ADD[BWLQD]|CMPEQ[BWLQD])|V?SHUF(?:PS|PD)|PSHUFD|PMOVMSKB)",
        op,
    ):
        if op in {"PSHUFD", "PMOVMSKB"} or op.startswith("V"):
            return ["read"] * (count - 1) + ["write"]
        if count >= 2:
            return ["read"] * (count - 1) + ["read-write"]
        return None
    if (
        op == "VPMOVMSKB"
        and count == 2
        and re.fullmatch(r"[XY]\d+", operands[0].get("register", ""))
        and operands[1].get("register_class") == "general-purpose"
    ):
        return ["read", "write"]
    if (
        op == "VPCMPB"
        and count == 4
        and operands[0].get("kind") == "immediate"
        and re.fullmatch(r"[XYZ]\d+", operands[1].get("register", ""))
        and re.fullmatch(operands[1]["register"][0] + r"\d+", operands[2].get("register", ""))
        and operands[3].get("register_class") == "mask"
    ):
        return ["read", "read", "read", "write"]
    if op == "KTESTQ" and count == 2 and all(o.get("register_class") == "mask" for o in operands):
        write.update(XFLAGS)
        return ["read", "read"]
    if (
        op == "KMOVQ"
        and count == 2
        and all(o.get("register_class") in {"mask", "general-purpose"} for o in operands)
        and any(o.get("register_class") == "mask" for o in operands)
    ):
        return ["read", "write"]
    if op in {"PSUBB", "PCMPGTB", "PANDN"} and count == 2:
        return ["read", "read-write"]
    if op == "PSHUFB" and count == 2 and operands[1].get("register_class") == "vector":
        return ["read", "read-write"]
    if op in {"PSHUFD", "PSHUFLW", "PSHUFHW"} and count == 3 and operands[0].get("kind") == "immediate":
        return ["read", "read-write", "read"]
    if op in {"SHUFPS", "SHUFPD", "PALIGNR"} and count == 3 and operands[-1].get("kind") == "immediate":
        return ["read", "read-write", "read"]
    if (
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
            return ["read", "read", "write"]
    if (
        op == "VPBROADCASTD"
        and count == 2
        and operands[0].get("register_class") == "general-purpose"
        and re.fullmatch(r"[XYZ]\d+", operands[1].get("register", ""))
    ):
        return ["read", "write"]
    if op == "INSERTPS" and count == 3:
        return ["read", "read", "read-write"]
    if op == "VINSERTPS" and count == 4:
        return ["read", "read", "read", "write"]
    if op == "VPDPBUSD" and count == 3 and ins.get("encoding_evidence"):
        return ["read", "read", "read-write"]
    return None


def _classify_arm64_roles(op, operands, read, write):
    """判定 arm64 Plan 9 指令的操作数角色与 NZCV 条件标志读写。"""
    count = len(operands)
    cond = op[1:].lstrip(".") if op.startswith("B") else ""
    if cond in ARM_BRANCH:
        read.update(ARM_BRANCH[cond])
        return ["target"]
    if op in {"CBZ", "CBNZ", "CBZW", "CBNZW", "TBZ", "TBNZ"}:
        return ["read"] * (count - 1) + ["target"]
    if op in {"RET", "NOP"} and not count:
        return []
    if op in {"JMP", "B", "CALL", "BL", "BR", "BLR"} and count == 1:
        return ["target"]
    if op in PREFETCH_OPS and count == 1:
        return ["prefetch"]
    if re.fullmatch(r"F?MOV(?:BU?|HU?|WU?|D|S)", op) and count == 2:
        return ["read", "write"]
    if (
        op in {"CRC32CB", "CRC32CH", "CRC32CW", "CRC32CX"}
        and count in (2, 3)
        and all(arg["kind"] == "register" for arg in operands)
    ):
        return ["read", "read-write"] if count == 2 else ["read", "read", "write"]
    if re.fullmatch(r"(?:CMP|CMN|TST)W?", op) and count == 2:
        write.update("NZCV")
        return ["read"] * 2
    if re.fullmatch(r"(?:ADD|SUB|AND|ORR|EOR|LSL|LSR|ASR)S?W?", op) and count in (2, 3):
        if re.search("SW?$", op):
            write.update("NZCV")
        return ["read"] * (count - 1) + ["read-write" if count == 2 else "write"]
    return None


def _apply_operand_effects(operands, roles, arch, op, width, write_width, lane, read, write, memory, gaps):
    """按角色展开各操作数的寄存器读写、访存条目与未解析操作数缺口。

    `width` 是访存位宽，`write_width` 是目标寄存器整写的位宽，两者对带目标宽度后缀的
    零/符号扩展传送不同（如 MOVBQZX 读 8 位内存却整写 64 位寄存器）。
    """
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
                # 8/16 位写与非 VEX 向量写保留旧高位，因此同时记为读入原寄存器。
                if arch == "amd64" and lane is None and (
                    write_width in {8, 16} or key.startswith("Z") and not op.startswith("V")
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


def effects(ins, arch, flow):
    """就地为单条指令标注 reads / writes / memory / width_bits / gaps / undefined_flags 字段。"""
    op, operands = ins["op"], ins["operands"]
    count = len(operands)
    read, write, memory, gaps, undefined = set(), set(), [], [], []
    width = memory_width(op, operands) if arch == "amd64" else _ARM64_MEM_WIDTH.get(op, 0)
    # 零/符号扩展传送按后缀给出的目标宽度整写寄存器（如 MOVBQZX 写满 64 位），旧值不再被读。
    write_width = _SIZE_SUFFIX_BITS[op[4]] if re.fullmatch(r"MOV[BWL][BWLQ][ZS]X", op) else width
    roles = None
    lane = None

    if arch == "amd64":
        if effect := avx_effect(op, operands):
            roles, width, lane = effect
            if lane["operation"] in {"ktest", "kortest", "test"}:
                write.update(XFLAGS)
        else:
            roles, width_override = _classify_amd64_scalar(op, operands, read, write, undefined)
            if width_override is not None:
                width = width_override
            if roles is _SHAPE_MISMATCH:
                roles = None  # 标量规则已命中但操作数形态不符：按未建模处理，不再尝试向量分类。
            elif roles is None:
                roles = _classify_amd64_vector(op, operands, ins, write)
    else:
        roles = _classify_arm64_roles(op, operands, read, write)

    if roles is None or len(roles) != count:
        roles = ["unknown"] * count
        gaps.append("unmodelled-instruction-effects:" + op)
    if flow == "call":
        gaps.append("call-effects-require-summary")
    _apply_operand_effects(operands, roles, arch, op, width, write_width, lane, read, write, memory, gaps)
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
