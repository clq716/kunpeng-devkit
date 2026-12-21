"""为指令分析和整函数核对共用 AVX 向量宽度、操作数角色和通道布局。"""

import re

import plan9_isa as isa
from plan9_isa import integer_immediate as immediate, mask

SUFFIX = {"B": 8, "W": 16, "D": 32, "Q": 64}


def register(arg):
    """提取操作数的寄存器名，非寄存器操作数返回空串。"""
    return arg.get("register", "")


def vector(arg):
    """返回向量寄存器位宽（128/256/512）；非向量操作数返回 0。"""
    if arg.get("kind") == "register" and arg.get("register_class") == "vector":
        return isa.VECTOR_WIDTHS.get(register(arg), 0)
    return 0


def ordinary_memory(arg):
    """判断操作数是否为不含向量变址寄存器（非 gather/scatter）的普通内存寻址。"""
    return (arg.get("kind") == "memory" and not isa.byte_address_register(arg)
            and not re.fullmatch(r"[XYZ]\d+", arg.get("index", "")))


def lane_effect(operation, lane_bits, lanes, inputs, output, **extra):
    """构造统一的通道语义描述字典，供属性图与摘要分析消费。"""
    return dict(operation=operation, lane_bits=lane_bits, lanes=lanes, inputs=inputs, output=output, **extra)


BITWISE = {"AND": "and", "ANDN": "and-not", "OR": "or", "XOR": "xor", "ADD": "add", "SUB": "sub"}


UNSIGNED_COMPARE = frozenset(("VPCMPUB", "VPCMPUW", "VPCMPUD", "VPCMPUQ"))
MASK_MOVES = frozenset("KMOV" + suffix for suffix in SUFFIX)


def condition_mask(op, args):
    """建模 AVX-512 `K*` 掩码寄存器的传送、测试、位运算与移位语义。"""
    if not op.startswith("K") or op[-1:] not in SUFFIX:
        return
    width = SUFFIX[op[-1]]
    base = op[:-1]
    if op in MASK_MOVES and len(args) == 2 and any(mask(a) for a in args):
        if all(mask(a) or a.get("register_class") == "general-purpose" or ordinary_memory(a) for a in args):
            mem = [i for i, a in enumerate(args) if ordinary_memory(a)]
            extra = {"memory_operand": mem[0]} if mem else {}
            return ["read", "write"], width, lane_effect("mask-move", 1, width, [0], 1, **extra)
    if base in {"KTEST", "KORTEST", "KNOT"} and len(args) == 2 and all(mask(a) for a in args):
        if base == "KNOT":
            return ["read", "write"], width, lane_effect("mask-not", 1, width, [0], 1)
        return ["read", "read"], width, lane_effect(base.lower(), 1, width, [0, 1], None)
    if base == "KADD" and len(args) == 3 and all(mask(a) for a in args):
        return ["read", "read", "write"], width, lane_effect("mask-add", width, 1, [0, 1], 2)
    if base in {"KAND", "KOR", "KXOR", "KXNOR"} and len(args) == 3 and all(mask(a) for a in args):
        operation = "xnor" if base == "KXNOR" else BITWISE[base[1:]]
        return ["read", "read", "write"], width, lane_effect("mask-" + operation, 1, width, [0, 1], 2)
    if base in {"KSHIFTL", "KSHIFTR"} and len(args) == 3 and all(mask(a) for a in args[1:]):
        count = immediate(args[0])
        if type(count) is int and 0 <= count < 256:
            return (
                ["read", "read", "write"],
                width,
                lane_effect(
                    "mask-shift-left" if base == "KSHIFTL" else "mask-shift-right",
                    1,
                    width,
                    [1],
                    2,
                    immediate=count,
                ),
            )


def masked_registers(op, inputs, dest, zero):
    """只给已核实的寄存器形态添加 EVEX 写掩码，沿用无掩码指令的输入与通道。"""
    operands = [*inputs, dest]
    if any(a.get("kind") != "immediate" and not vector(a) for a in operands):
        return
    rule = isa.lookup(op, operands)
    if not rule or (rule.imm_min == -128 and immediate(operands[0]) < 0):
        return
    info = isa.lanes(rule, operands)
    # 掩码插在目的之前。即使使用 .Z，累加器和双表排列的索引仍须读取旧目的。
    old, output = len(inputs), len(inputs) + 1
    info["inputs"] = [output if i == old else i for i in info["inputs"]]
    for key in ("output", "index_operand", "accumulator_operand"):
        if info.get(key) == old:
            info[key] = output
    info["mask"] = dict(operand=old, mode="bit", inactive="zero" if zero else "merge",
                        lane_bits=info["lane_bits"], lanes=info["lanes"])
    roles = [*rule.roles[:-1], "read", rule.roles[-1]]
    if not zero:
        roles[-1] = "read-write"
        info["reads_old_destination"] = True
    return roles, rule.width_bits, info


def vector_operation(op, args):
    """剥离可选 EVEX 写掩码与 `.Z` 零掩码修饰符，结合描述符生成操作数角色与内存元数据。"""
    base, separator, modifier = op.partition(".")
    if not args or (separator and modifier != "Z"):
        return
    output = len(args) - 1
    mask_index = output - 1 if output > 1 and mask(args[output - 1], writemask=True) else None
    family, bits = isa.VECTOR_LAYOUTS.get(base, (None, None))
    if mask_index is not None:
        if (family == "low-move" or family == "permute" and ordinary_memory(args[1])
                or (family == "permute" or base in isa.VECTOR_FORMS["shared_counts"])
                and (immediate(args[0]) or 0) < 0):
            return
    if modifier and mask_index is None:
        return
    if base in isa.VECTOR_FORMS["vex_only"] and (mask_index is not None or any(
            vector(a) and register(a) not in isa.VEX_REGISTERS for a in args)):
        return
    sources = [i for i in range(output) if i != mask_index]
    dest = args[output]
    inputs = [args[i] for i in sources]
    if family == "masked-load":
        # 地址是数据源，向量掩码只选择通道。目的与掩码同名时，仍读取写入前的掩码。
        width = vector(dest)
        if (len(inputs) != 2 or not width or vector(inputs[1]) != width
                or any(arg.keys() - {"raw", "kind", "register", "register_class"} for arg in (inputs[1], dest))
                or not ordinary_memory(inputs[0]) or not isa.scalar_operand(inputs[0])):
            return
        count = width // bits
        return ["read", "read", "write"], bits, lane_effect(
            family, bits, count, [0], output, encoding="vex", memory_operand=0, memory_lane_bits=bits,
            mask=dict(operand=1, mode="sign-bit", inactive="zero", lane_bits=bits, lanes=count),
            **({"zero_upper": True} if width == 128 else {}),
        )
    if mask_index is not None and base in isa.REGISTER_WRITEMASKS:
        return masked_registers(base, inputs, dest, bool(modifier))
    if mask_index is not None and mask(dest):
        # EVEX 比较写入 K 时，未选通的结果位固定清零。显式 .Z 只适用于可合并写入的形式。
        operands = [*inputs, dest]
        rule = isa.lookup(base, operands)
        if rule and rule.operation == "packed-compare" and rule.predicate:
            if modifier:
                return
            info = isa.lanes(rule, operands)
            if info:
                info["output"] = output
                info["mask"] = dict(operand=mask_index, mode="bit", inactive="zero",
                                    lane_bits=info["lane_bits"], lanes=info["lanes"])
                if info.get("memory_operand") is not None:
                    info["memory_lane_bits"] = info["source_lane_bits"]
                return ["read"] * output + ["write"], info.get("access_bits", rule.width_bits), info
    width = vector(dest) or next((v for a in inputs if (v := vector(a))), 0)
    if not width:
        return
    # VPBLENDM 的 K 位选择两个来源，未选通的通道来自第二个显式输入。
    if base in ("VPBLENDMD", "VPBLENDMQ"):
        if modifier or mask_index is None or not vector(dest) or len(inputs) != 2 or any(
                vector(a) != width for a in inputs):
            return
        bits = SUFFIX[base[-1]]
        return ["read", "read", "read", "write"], width, lane_effect(
            "mask-select", bits, width // bits, sources, output, active_operand=0, inactive_operand=1,
            mask=dict(operand=mask_index, mode="bit", inactive="source", lane_bits=bits, lanes=width // bits),
        )
    if base in ("VPTESTMD", "VPTESTMQ") and mask(dest):
        if mask_index is not None or len(inputs) != 2 or any(vector(a) != width for a in inputs):
            return
        bits = SUFFIX[base[-1]]
        return ["read", "read", "write"], width, lane_effect(
            "mask-test-nonzero", 1, width // bits, sources, output, source_lane_bits=bits, zero_upper=True,
        )
    if base in UNSIGNED_COMPARE and mask(dest):
        if mask_index is not None or len(inputs) != 3 or any(vector(a) != width for a in inputs[1:]):
            return
        predicate = immediate(inputs[0])
        if type(predicate) is not int or not 0 <= predicate < 8:
            return
        bits = SUFFIX[base[-1]]
        return ["read", "read", "read", "write"], width, lane_effect(
            "compare", 1, width // bits, [1, 2], output, source_lane_bits=bits, zero_upper=True,
            predicate=predicate, signed=False,
        )
    # 未建模编码返回 None，由上层保留保守数据流缺口。
    detail = vector_descriptor(base, inputs, sources, dest, width)
    if detail is None:
        return
    operation, lane_bits, lanes, meta = detail
    if mask_index is not None:
        # 两路广播重复访问同一对源元素，不能套用输出掩码逐项推算读地址。
        if (operation in {"extract", "ternary"} or (operation == "broadcast" and "group_bits" in meta)
                or base in isa.VECTOR_FORMS["group_bytes"] or (modifier and ordinary_memory(dest))
                or "count_bits" in meta and ordinary_memory(inputs[0])):
            return
        inactive = "skip" if ordinary_memory(dest) else "zero" if modifier or mask(dest) else "merge"
        mask_bits = 64 if base in ("VSHUFI64X2", "VSHUFF64X2") else lane_bits
        meta["mask"] = {
            "operand": mask_index,
            "mode": "bit",
            "inactive": inactive,
            "lane_bits": mask_bits,
            "lanes": lane_bits * lanes // mask_bits,
        }
        if operation in ("expand", "compress"):
            # 位图选择展开的目标或压缩的来源。另一端从第 0 项连续访问，长度由有效位数决定。
            packed = sources[0] if operation == "expand" else output
            meta["mask"].update(packed_operand=packed, packed_lanes="popcount", packed_index="active-rank")
    roles = ["read"] * len(args)
    merge = meta.get("mask", {}).get("inactive") == "merge"
    if merge:
        meta["reads_old_destination"] = True
    roles[output] = "read-write" if merge or operation == "ternary" else "write"
    transfer = next((arg for arg in inputs + [dest] if ordinary_memory(arg)), None)
    if transfer is not None:
        meta["memory_operand"] = args.index(transfer)
        if mask_index is not None:
            meta["memory_lane_bits"] = (
                meta.get("source_lane_bits", lane_bits) if transfer != dest else lane_bits
            )
        if base.startswith("VMOVDQA"):
            meta["aligned_to_bytes"] = width // 8
    memory_width = meta.get("access_bits", lane_bits * lanes)
    return roles, memory_width, lane_effect(operation, lane_bits, lanes, sources, output, **meta)


def vector_descriptor(op, inputs, source_indices, dest, width):
    """识别传送、扩展、广播、按位算术、移位、比较与三元逻辑指令的通道布局，其余委托重排建模。"""
    size = vector(dest)
    widths = [vector(a) for a in inputs]
    src = inputs[0] if inputs else {}
    family, layout = isa.VECTOR_LAYOUTS.get(op, (None, None))
    if family in ("move", "aligned-move") and len(inputs) == 1:
        if size and widths[0] == size or ordinary_memory(src) and size or ordinary_memory(dest) and widths[0]:
            meta = {}
            if family == "aligned-move" and (ordinary_memory(src) or ordinary_memory(dest)):
                meta["aligned_to_bytes"] = width // 8
            return isa.VECTOR_LANE_ALIASES.get(family, family), layout, width // layout, meta
    if family == "low-move" and len(inputs) == 1:
        if (
            widths[0] == 128
            and (size == 128 or ordinary_memory(dest) or dest.get("register_class") == "general-purpose")
            or size == 128
            and (ordinary_memory(src) or src.get("register_class") == "general-purpose")
        ):
            return "low-move", layout, 1, {"zero_upper": bool(size)}
    if len(inputs) == 1 and size and family == "zero-extend":
        src_bits, bits = layout
        lanes = size // bits
        access = lanes * src_bits
        if widths[0] == max(128, access) or ordinary_memory(src):
            return family, bits, lanes, {"source_lane_bits": src_bits, "access_bits": access}
    if len(inputs) == 1 and widths[0] and family == "truncate":
        src_bits, bits = layout
        lanes = widths[0] // src_bits
        written = lanes * bits
        if size == max(128, written) or ordinary_memory(dest):
            return family, bits, lanes, {
                "source_lane_bits": src_bits, "access_bits": widths[0] if size else written, "zero_upper": bool(size),
            }
    if len(inputs) == 1 and family == "broadcast-group" and size > layout[0] and ordinary_memory(src):
        group_bits, bits = layout
        lanes = size // bits
        return isa.VECTOR_LANE_ALIASES[family], bits, lanes, {
            "group_bits": group_bits, "access_bits": group_bits,
            "lane_map": [[source_indices[0], i % (group_bits // bits)] for i in range(lanes)],
        }
    if len(inputs) == 1 and family in ("expand", "compress"):
        unpacked, packed = (dest, src) if family == "expand" else (src, dest)
        if vector(unpacked) and (vector(packed) == width or ordinary_memory(packed)):
            return family, layout, width // layout, {}
    if len(inputs) == 1 and size and (src.get("register_class") == "general-purpose" or ordinary_memory(src)):
        if op in ("VPBROADCASTD", "VPBROADCASTQ"):
            bits = SUFFIX[op[-1]]
            return "broadcast", bits, size // bits, {"access_bits": bits}
    if family in ("shift-left", "shift-right"):
        if len(inputs) != 2 or not size or widths[1] != size:
            return
        count = immediate(src)
        if op in isa.VECTOR_FORMS["variable_counts"]:
            if widths[0] == size:
                return family, layout, size // layout, {"out_of_range": "zero"}
        elif op in isa.VECTOR_FORMS["shared_counts"] and (widths[0] == 128 or ordinary_memory(src)):
            # XMM/m128 的低 64 位给出所有通道共享的无符号计数，越界清零。
            meta = {"count_operand": source_indices[0], "count_bits": 64, "count_mode": "shared",
                    "out_of_range": "zero"}
            if ordinary_memory(src):
                meta["access_bits"] = 128
            return family, layout, size // layout, meta
        elif type(count) is int and -128 <= count < 256:
            if count < 0 and (op not in isa.VECTOR_FORMS["shared_counts"]
                              or size > 256 or not isa.low_vectors([inputs[1], dest])):
                return
            meta = {"immediate": count & 255, "out_of_range": "zero"}
            if op in isa.VECTOR_FORMS["group_bytes"]:
                meta["group_bits"] = 128
            return family, layout, size // layout, meta
    elif family in isa.VECTOR_OPERATIONS and len(inputs) == 2 and size and widths[1] == size:
        if widths[0] == size or ordinary_memory(src):
            return family, layout, size // layout, {}
    if len(inputs) == 3 and op in {"VPCMPB", "VPCMPD", "VPCMPQ"} and mask(dest):
        predicate = immediate(src)
        if type(predicate) is int and 0 <= predicate < 8 and widths[1] and widths[1] == widths[2]:
            bits = SUFFIX[op[-1]]
            return "compare", bits, widths[1] // bits, {"predicate": predicate, "signed": True}
    if len(inputs) == 3 and op in {"VPTERNLOGD", "VPTERNLOGQ"}:
        table = immediate(src)
        if size and widths[1] == size == widths[2] and type(table) is int and 0 <= table < 256:
            bits = SUFFIX[op[-1]]
            return "ternary", bits, size // bits, {"truth_table": table, "reads_old_destination": True}
    return lane_routing(op, inputs, source_indices, dest, width)


def lane_routing(op, inputs, sources, dest, width):
    """建模 VPERMQ / VSHUFI64X2 / VEXTRACT* / VPBLEND* / VPSHUFB 的跨通道重排映射。"""
    size = vector(dest)
    src = inputs[0] if inputs else {}
    imm = immediate(src)
    widths = [vector(a) for a in inputs]
    family, bits = isa.VECTOR_LAYOUTS.get(op, (None, None))
    if family == "permute" and len(inputs) == 2 and size in (256, 512):
        lanes = size // bits
        memory = ordinary_memory(inputs[1]) and isa.scalar_operand(inputs[1])
        if type(imm) is int and (widths[1] == size or memory):
            if not -128 <= imm < 256 or imm < 0 and (size != 256 or not isa.low_vectors([inputs[1], dest])):
                return
            meta = {"lane_map": [
                [sources[1], 4 * (lane // 4) + ((imm >> (2 * (lane % 4))) & 3)]
                for lane in range(lanes)
            ]}
            if memory:
                meta["access_bits"] = size
            return "permute", bits, lanes, meta
        if widths == [size, size]:
            return "permute", bits, lanes, {"data_operand": sources[0], "index_operand": sources[1]}
    if op in ("VSHUFI64X2", "VSHUFF64X2") and len(inputs) == 3 and size in (256, 512) and widths[1:] == [size, size]:
        if type(imm) is int and 0 <= imm < 256:
            groups = size // 128
            bits = groups.bit_length() - 1
            return (
                "shuffle",
                128,
                groups,
                {
                    "lane_map": [
                        [sources[2 if lane < groups // 2 else 1], (imm >> (bits * lane)) & (groups - 1)]
                        for lane in range(groups)
                    ],
                },
            )
    if family == "extract" and len(inputs) == 2:
        good_dest = size == bits or ordinary_memory(dest) and isa.scalar_operand(dest)
        if good_dest and widths[1] > bits and type(imm) is int and 0 <= imm < 256:
            return family, bits, 1, {"lane_map": [[sources[1], imm & (widths[1] // bits - 1)]]}
    if (
        op in {"VPBLENDD", "VPBLENDW"}
        and len(inputs) == 3
        and size in (128, 256)
        and widths[1:] == [size, size]
    ):
        if type(imm) is int and 0 <= imm < 256:
            bits = 32 if op == "VPBLENDD" else 16
            lanes = width // bits
            return (
                "blend",
                bits,
                lanes,
                {
                    "lane_map": [
                        [sources[1 if imm & (1 << (lane % 8)) else 2], lane] for lane in range(lanes)
                    ],
                },
            )
    if op == "VPSHUFB" and len(inputs) == 2 and size and widths == [size, size]:
        return (
            "byte-shuffle",
            8,
            size // 8,
            {
                "data_operand": sources[1],
                "index_operand": sources[0],
                "group_bits": 128,
                "index_top_bit_zeroes": True,
            },
        )
