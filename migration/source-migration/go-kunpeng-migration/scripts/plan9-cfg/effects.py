"""Plan 9 汇编指令的保守架构副作用模型，为静态数据流分析提供读写与访存宽度。"""

import re

from avx_effects import avx_effect
import plan9_isa as isa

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
PREFETCH_OPS = frozenset({"PRFM", "PRFUM"})
# 只约束访存顺序的指令：没有寄存器和数据访存效果，但阻断跨指令的内存稳定性证明。
ORDERING_BARRIERS = frozenset({"store-fence", "load-fence", "memory-fence"})


def unit(name, arch):
    """将别名和子寄存器名归并到同一逻辑寄存器单元。"""
    if arch == "amd64":
        return isa.unit(name)
    if re.fullmatch(r"[VFZ]\d+", name):
        return "Z" + name[1:]
    return name


def memory_width(op, operands):
    """返回 amd64 操作数宽度，无法确定时返回 0。扩展传送按源宽度计算。"""
    if op.startswith(("V", "K")) and (lane := avx_effect(op, operands)):
        return lane[1]
    rule = isa.lookup(op, operands)
    return rule.width_bits if rule else 0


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
        if role == "ignore":
            continue  # 带地址的 NOP 也不读取寻址寄存器。
        kind = arg["kind"]
        if arch == "amd64" and (arg.get("symbol") or {}).get("pseudo") == "SP":
            read.add("SP")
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
                if arch == "amd64" and (
                    (lane is None and write_width in {8, 16}) or (key.startswith("Z") and not op.startswith("V"))
                ):
                    read.add(key)
        elif kind == "memory" and role != "address":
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
        elif kind in {"opaque", "register_range"}:
            gaps.append("unresolved-operand:" + arg["raw"])


def repeat_pairs(code):
    """仅在同一基本块中配对无显式操作数的前缀和传送。跳入第二条时不能合并。"""
    pairs = {}
    for pos, prefix in enumerate(code[:-1]):
        if prefix["op"] != isa.REPEAT["prefix"] or prefix.get("operands"):
            continue
        transfer = code[pos + 1]
        if transfer["op"] in isa.REPEATED and not transfer.get("operands"):
            pairs[pos] = ("prefix", prefix["id"])
            pairs[pos + 1] = ("transfer", prefix["id"])
    return pairs


def _repeat(ins, prefix, read, write, memory):
    mode, bits, src = isa.REPEATED[ins["op"]]
    count, dst, direction = (isa.REPEAT[k] for k in ("count", "destination", "direction"))
    read.update((src, dst, count, direction))
    write.update((dst, count))
    detail = dict(prefix=prefix, count=count, direction=direction, source=src, destination=dst,
                  element_bits=bits, zero_count_skips_access=True, partial_completion_on_fault=True)
    ins["repeat"] = detail
    # 总范围与方向取决于入口 CX、DF，不能当作固定宽度读写。计数仅在正常完成时清零。
    bases = [("write", dst)]
    if mode == "copy":
        write.add(src)
        bases.insert(0, ("read", src))
    for access, base in bases:
        memory.append({"operand": None, "access": access, "address": {"kind": "memory", "base": base},
                       "width_bits": 0, "element_bits": bits, "count_register": count, "direction_flag": direction})
    return "repeat-" + mode, bits


def effects(ins, arch, flow, pair=None):
    """展开指令的显式角色、隐式寄存器、标志位和访存效果，未知形态保留缺口。"""
    op, operands = ins["op"], ins["operands"]
    count = len(operands)
    read, write, memory, gaps, undefined = set(), set(), [], [], []
    roles = lane = None
    width = write_width = stack_delta = 0
    operation = "opaque"

    if arch == "amd64":
        for key in ("constant_result", "extension", "lane_effect", "repeat", "traps", "preserved_flags",
                    "stack_immediate", "undefined_flag_inputs", "result_requires_nonzero"):
            ins.pop(key, None)
        # AVX/EVEX 的掩码、离散索引与通道布局依赖多个操作数，继续使用专用模型。
        evidence = (ins["encoding_evidence"] or ()) if "encoding_evidence" in ins else None
        if pair and evidence is None:
            roles, operation = [], "repeat-prefix"
            if pair[0] == "transfer":
                operation, width = _repeat(ins, pair[1], read, write, memory)
        elif evidence is None and op.startswith(("V", "K")) and (effect := avx_effect(op, operands)):
            roles, width, lane = effect
            operation = lane["operation"]
            if operation in {"ktest", "kortest", "test"}:
                write.update(isa.FLAGS)
            if lane["output"] is not None:
                write_width = lane["lane_bits"] * lane["lanes"]
        elif rule := isa.lookup(op, operands, evidence):
            roles, operation = list(rule.roles), rule.operation
            lane = isa.lanes(rule, operands)
            width, write_width = rule.width_bits, rule.write_width_bits
            read.update(rule.reads)
            write.update(rule.writes)
            undefined.extend(rule.undefined)
            if operation in isa.RESULT_REQUIRES_NONZERO:
                ins["result_requires_nonzero"] = True
            if operation in isa.TRAPS:
                ins["traps"] = isa.TRAPS[operation].copy()
            if rule.count_register and rule.reads:
                # 有效计数可能为零时旧标志只流向同一标志，不参与计算目标寄存器。
                ins["preserved_flags"] = sorted(set(rule.reads).intersection(isa.FLAGS))
            if rule.constant_symbol:
                memory.append({
                    "operand": None, "access": "read", "width_bits": width,
                    "address": {"kind": "memory", "symbol": {"pseudo": "SB", "name": rule.constant_symbol}},
                })
            stack_delta = rule.stack_delta
            if operation == isa.FORMULA_UNKNOWN:
                # 读写结构和编码已证，计算公式留给缺口；不生成通道、常量或可绑定结果。
                gaps.append("unmodelled-instruction-formula:" + op)
            if stack_delta < 0 and operands and operands[0]["kind"] == "immediate":
                # PUSHQ 的 imm32 按符号扩展，源字面量仍留在操作数上供重放。
                value = operands[0]["value"]
                ins["stack_immediate"] = value if value < 1 << 31 else value - (1 << 32)
            if rule.extension:
                ins["extension"] = rule.extension
            if op in isa.ZEROING and operands[0].get("register") and (
                operands[0]["register"] == operands[1].get("register")
            ):
                roles = ["ignore", "write"]
                ins["constant_result"] = 0
    else:
        width = write_width = _ARM64_MEM_WIDTH.get(op, 0)
        roles = _classify_arm64_roles(op, operands, read, write)

    if roles is None or len(roles) != count:
        roles = ["unknown"] * count
        gaps.append("unmodelled-instruction-effects:" + op)
    if flow == "call":
        gaps.append("call-effects-require-summary")
    _apply_operand_effects(operands, roles, arch, op, width, write_width, lane, read, write, memory, gaps)
    if stack_delta:
        # PUSHQ 先读取显式源，再写栈。两个地址均以更新前的 SP 为基准。
        memory.append({
            "operand": None, "access": "write" if stack_delta < 0 else "read",
            "address": {"kind": "memory", "base": "SP", "offset": min(stack_delta, 0)},
            "width_bits": width, "stack_delta": stack_delta,
        })
    if operation in ORDERING_BARRIERS:
        # LFENCE、SFENCE、MFENCE 只约束访存顺序，没有数据访存。保留缺口，禁止按可重排的空操作处理。
        gaps.append("memory-ordering-barrier")
    if operation == "store-non-temporal":
        # 写入目标可定位，但当前内存关系不能证明非暂存写与后续访存的排序。
        memory[0].update(non_temporal=True, ordering="weakly-ordered", aligned_to_bytes=width // 8)
        gaps.append("non-temporal-store-requires-ordering")
    if arch == "amd64":
        ins.update(roles=roles, operation=operation, write_width_bits=write_width)
    if lane is not None:
        ins["lane_effect"] = lane
        # 同源向量异或只证明写入宽度内为零。保留原始读取和通道布局，合并掩码不可推断整段。
        if (operation in ("xor", "packed-xor") and not gaps and not lane.get("mask")
                and len(lane["inputs"]) == 2 and write_width):
            left, right = (operands[i].get("register") for i in lane["inputs"])
            if left and left == right:
                ins["constant_result"] = 0
    ins.update(
        reads=sorted(read),
        writes=sorted(write),
        memory=memory,
        width_bits=width,
        gaps=gaps,
        undefined_flags=sorted(undefined),
    )
