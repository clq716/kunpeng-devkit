"""Plan 9 汇编指令的保守架构副作用模型，为静态数据流分析提供读写与访存宽度。"""

import re

from avx_effects import avx_effect
from plan9_vnni import vector_evidence
import plan9_isa as isa
from plan9_operands import apply_operand_effects
from plan9_frame import resolved_exit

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


def refine_tls_load(function, goos):
    """识别 Go TLS 连续读。普通链接省略临时寄存器写，共享链接会写入链接器给出的偏移。"""
    asset = isa.THREAD_LOCAL_LOAD
    if (goos != asset["goos"] or len(function["blocks"]) != 1 or not function.get("complete_instruction_order")
            or function.get("macro_incomplete") or function.get("possible_interior_entry")
            or not resolved_exit(function["edges"], function["blocks"][0], "return")):
        return
    block = function["blocks"][0]
    code = block["instructions"]
    if not block["reachable"] or function["entry"] != block["id"] or code[-1]["op"] != "RET":
        return
    tls, opcode = asset["register"], asset["opcode"]
    for pos in range(len(code) - 1):
        setup = code[pos]
        load = code[pos + 1]
        if (setup["op"] != opcode or load["op"] != opcode or len(setup["operands"]) != 2
                or setup["gaps"] != ["unmodelled-instruction-effects:" + opcode] or setup["memory"]
                or load.get("operation") != "copy" or len(load["operands"]) != 2 or len(load["memory"]) != 1
                or load["width_bits"] != 64 or load["roles"] != ["read", "write"]
                or "encoding_evidence" in setup or "encoding_evidence" in load):
            continue
        symbol, scratch = setup["operands"]
        addr, dst = load["operands"]
        reg, out = scratch.get("register"), dst.get("register")
        if (symbol.get("kind") != "symbol" or symbol.get("symbol") != {"name": tls} or symbol.get("raw") != tls
                or set(symbol) - {"kind", "raw", "symbol"} or addr.get("kind") != "memory"
                or load["gaps"] != ["unresolved-operand:" + addr["raw"]]
                or set(addr) - {"kind", "raw", "base", "index", "scale", "offset"}
                or reg not in isa.GPRS - {"SP", "BP"} or out not in isa.GPRS - {"SP", "BP"}
                or any(v.get("kind") != "register" or v.get("raw") != v["register"]
                       or v.get("register_class", "general-purpose") != "general-purpose"
                       or set(v) - {"kind", "raw", "register", "register_class"}
                       for v in (scratch, dst))
                or addr.get("base") != reg or addr.get("index") != tls
                or type(addr.get("scale")) is not int or addr["scale"] != asset["scale"]
                or not isa.valid_displacement(addr)
                or reg != out and any(reg in ins["reads"] or ins["gaps"] for ins in code[pos + 2:])):
            continue
        # 保留两种链接方式下的可能读写，不把临时寄存器当作确定常量或把 TLS 当作整数索引。
        setup.update(operation="tls-setup", roles=["ignore", "read-write"], reads=sorted((reg, tls)),
                     writes=[reg], width_bits=64, write_width_bits=64, gaps=[])
        load.update(operation="tls-load", gaps=[])
        load["memory"][0]["address"] = {"kind": "memory", "base": tls, "offset": addr.get("offset", 0)}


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
    # 总范围与方向取决于入口 CX、DF，不能当作固定宽度读写。计数仅在正常完成时清零。
    if mode == "scan":
        # Plan 9 REP; SCAS* 编码为 REPE SCAS*：在 CX==0 或 ZF==0 时停止，CX==0 保留旧标志。
        read.update(isa.FLAGS)
        write.update(isa.FLAGS)
        ins["preserved_flags"] = sorted(isa.FLAGS)
        detail["stops_on_zf_zero"] = True
        bases = [("read", dst)]
    else:
        bases = [("write", dst)]
        if mode == "copy":
            write.add(src)
            bases.insert(0, ("read", src))
    ins["repeat"] = detail
    for access, base in bases:
        memory.append({"operand": None, "access": access, "address": {"kind": "memory", "base": base},
                       "width_bits": 0, "element_bits": bits, "count_register": count, "direction_flag": direction})
    return "repeat-" + mode, bits


def _single_string(read, write, memory, op):
    """建模资产显式允许的无 REP 前缀单步字符串指令，仅作单元素读写并按 DF 步进指针。"""
    mode, bits, src = isa.REPEATED[op]
    dst, direction = isa.REPEAT["destination"], isa.REPEAT["direction"]
    read.update((src, dst, direction))
    write.add(dst)
    bases = [("write", dst)]
    if mode == "copy":
        write.add(src)
        bases.insert(0, ("read", src))
    for access, base in bases:
        memory.append({"operand": None, "access": access, "address": {"kind": "memory", "base": base},
                       "width_bits": bits, "element_bits": bits, "direction_flag": direction})
    return "string-" + mode, bits


def _check_spelling(ins, *, registers=False):
    op = ins["op"]
    args = [arg.get("raw") for arg in ins["operands"]]
    text = ins.get("text")
    if not args and isinstance(text, str):
        text = text.rstrip()
    if (not all(isinstance(arg, str) for arg in args) or ins.get("args") != args
            or text != op + (" " + ", ".join(args) if args else "")):
        raise ValueError(f"line {ins.get('line')}: operand evidence does not match {op}")
    if registers and any(arg["kind"] == "register"
                         and isa.GO_REGISTER_ALIASES.get(arg["raw"], arg["raw"].upper()) != arg["register"]
                         for arg in ins["operands"]):
        raise ValueError(f"line {ins.get('line')}: register evidence does not match {op}")


def check_direct_effects(ins, flow, *, formula_gap=False, flag_inputs=()):
    """从原始操作数重算直接指令效果。仅在预期的缺口上允许进一步推导。"""
    op, operands = ins["op"], ins["operands"]
    _check_spelling(ins)
    fresh = {"op": op, "operands": operands}
    effects(fresh, "amd64", flow)
    expected = ["unmodelled-instruction-formula:" + op] if formula_gap else []
    if (ins.get("flow") != flow or fresh["gaps"] != expected
            or set(fresh["reads"]).intersection(isa.FLAGS) != set(flag_inputs)
            or ("constant_result" in ins) != ("constant_result" in fresh)
            or any(ins.get(k) != v for k, v in fresh.items())
            or any(k in ins for k in ("encoding_evidence", "raw_prev_id", "extension",
                                       "lane_effect", "repeat", "traps", "preserved_flags", "undefined_flag_inputs",
                                       "stack_immediate", "result_requires_nonzero"))):
        raise ValueError(f"line {ins['line']}: unexpected effects, flag input or encoded bytes for {op}")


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
        elif (not pair and not operands and evidence is None
              and op in isa.REPEATED and isa.REPEATED[op][0] in isa.SINGLE_STEP_STRING_MODES):
            roles = []
            operation, width = _single_string(read, write, memory, op)
            write_width = width
        elif (op.startswith(("V", "K")) and vector_evidence(op, operands, evidence)
              and (effect := avx_effect(op, operands))):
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
            stack_delta = rule.stack_delta
            # 窄读写按寄存器分段传播，高字节别名与低位不能互换。
            narrow = width in (8, 16) and operation in ("copy", "test", "compare")
            if ((narrow or rule.writes == isa.X87_STATE or operation == "zero-upper")
                    and ("line" in ins or "args" in ins or "text" in ins)):
                _check_spelling(ins, registers=narrow)
            if operation == isa.FORMULA_UNKNOWN:
                # 读写结构和编码已证，计算公式留给缺口；不生成通道、常量或可绑定结果。
                gaps.append("unmodelled-instruction-formula:" + op)
            if stack_delta < 0 and operands and operands[0]["kind"] == "immediate":
                # PUSHQ 的 imm32 按符号扩展，源字面量仍留在操作数上供重放。
                ins["stack_immediate"] = isa.signed_imm32(operands[0]["value"])
            if rule.extension:
                ins["extension"] = rule.extension
            if isa.zeroes_register(op, operands):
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
    apply_operand_effects(operands, roles, arch, op, width, write_width, lane, read, write, memory, gaps)
    if stack_delta:
        # PUSHQ 先读取显式源，再写栈。两个地址均以更新前的 SP 为基准。
        memory.append({
            "operand": None, "access": "write" if stack_delta < 0 else "read",
            "address": {"kind": "memory", "base": "SP", "offset": min(stack_delta, 0)},
            "width_bits": width, "stack_delta": stack_delta,
        })
    if operation in isa.MEMORY_ORDERING:
        # CPG 保留屏障。报告可说明该指令本身的次序，不据此断言其他访存已得到保护。
        gaps.append("memory-ordering-barrier")
    if operation == "store-non-temporal":
        # 写入目标可定位，但当前内存关系不能证明非暂存写与后续访存的排序。
        memory[0].update(non_temporal=True, ordering="weakly-ordered", aligned_to_bytes=width // 8)
        gaps.append("non-temporal-store-requires-ordering")
    if arch == "amd64":
        ins.update(roles=roles, operation=operation, write_width_bits=write_width)
    if lane is not None:
        ins["lane_effect"] = lane
        if not gaps and write_width and isa.zeroes_vector(operation, operands, lane):
            ins["constant_result"] = 0
    ins.update(
        reads=sorted(read),
        writes=sorted(write),
        memory=memory,
        width_bits=width,
        gaps=gaps,
        undefined_flags=sorted(undefined),
    )
