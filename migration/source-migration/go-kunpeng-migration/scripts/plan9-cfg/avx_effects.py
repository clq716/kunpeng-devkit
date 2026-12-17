"""面向编码/向量循环的 AVX 与 EVEX 通道级（lane）数据流副作用建模。"""

import re

import plan9_isa as isa
from plan9_isa import integer_immediate as immediate, mask

SUFFIX = {"B": 8, "W": 16, "D": 32, "Q": 64}
BITWISE = {"AND": "and", "ANDN": "and-not", "OR": "or", "XOR": "xor", "ADD": "add", "SUB": "sub"}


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
    return arg.get("kind") == "memory" and not re.fullmatch(r"[XYZ]\d+", arg.get("index", ""))


def lane_effect(operation, lane_bits, lanes, inputs, output, **extra):
    """构造统一的通道语义描述字典，供属性图与摘要分析消费。"""
    return dict(operation=operation, lane_bits=lane_bits, lanes=lanes, inputs=inputs, output=output, **extra)


def indexed(op, args):
    """按 VSIB 索引位宽和数据位宽分别推算实际访问的通道，检查物理寄存器重叠。"""
    family, layout = isa.VECTOR_LAYOUTS.get(op, (None, None))
    if len(args) != 3 or family not in ("gather", "scatter"):
        return
    index_bits, lane_bits = layout
    gather = family == "gather"
    evex = mask(args[1], writemask=True)
    data_index = 2 if gather else 0
    address_index = (0 if evex else 1) if gather else 2
    mask_index = 1 if evex else 0
    size = vector(args[data_index])
    addr = args[address_index]
    value = register(args[data_index])
    index = addr.get("index", "")
    lanes = size // lane_bits
    if (not size or addr.get("kind") != "memory"
            or addr.get("base") and addr["base"] not in isa.GPRS
            or type(addr.get("scale")) is not int or addr["scale"] not in (1, 2, 4, 8)
            or isa.VECTOR_WIDTHS.get(index) != max(128, lanes * index_bits)
            or gather and isa.unit(index) == isa.unit(value)):
        return
    if not evex:
        # AVX2 的掩码是同宽向量，三个操作数必须占用互不相同的低 16 个寄存器。
        m = register(args[mask_index])
        if (not gather or vector(args[mask_index]) != size
                or not {m, value, index} <= isa.VEX_REGISTERS
                or isa.unit(m) in {isa.unit(index), isa.unit(value)}):
            return
    roles = ["read", "read", "read-write"] if gather else ["read", "read", "write"]
    roles[mask_index] = "read-write"
    return (
        roles,
        lane_bits,
        lane_effect(
            "gather" if gather else "scatter",
            lane_bits,
            lanes,
            [address_index if gather else data_index],
            data_index if gather else address_index,
            index_bits=index_bits,
            signed_index=True,
            encoding="evex" if evex else "vex",
            memory_operand=address_index,
            mask={
                "operand": mask_index,
                "mode": "bit" if evex else "sign-bit",
                "inactive": "merge" if gather else "skip",
                "updated": "clear-completed",
                "after_success": "clear",
            },
            partial_completion_on_fault=True,
            ordering="no-lane-order" if gather else "ascending-overlap-otherwise-unordered",
        ),
    )


def condition_mask(op, args):
    """建模 AVX-512 `K*` 掩码寄存器的传送、测试、位运算与移位语义。"""
    if not op.startswith("K") or op[-1:] not in SUFFIX:
        return
    width = SUFFIX[op[-1]]
    base = op[:-1]
    if base == "KMOV" and len(args) == 2 and any(mask(a) for a in args):
        if all(mask(a) or a.get("register_class") == "general-purpose" for a in args):
            return ["read", "write"], width, lane_effect("mask-move", 1, width, [0], 1)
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
    if not rule:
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
    if modifier and mask_index is None:
        return
    if base in isa.VECTOR_FORMS["vex_only"] and (mask_index is not None or any(
            vector(a) and register(a) not in isa.VEX_REGISTERS for a in args)):
        return
    sources = [i for i in range(output) if i != mask_index]
    dest = args[output]
    inputs = [args[i] for i in sources]
    if mask_index is not None and base in isa.REGISTER_WRITEMASKS:
        return masked_registers(base, inputs, dest, bool(modifier))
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
    if base in ("VPCMPUB", "VPCMPUW", "VPCMPUD", "VPCMPUQ") and mask(dest):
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
            return "move", layout, width // layout, meta
    if op == "VMOVQ" and len(inputs) == 1:
        if (
            widths[0] == 128
            and (size == 128 or ordinary_memory(dest) or dest.get("register_class") == "general-purpose")
            or size == 128
            and (ordinary_memory(src) or src.get("register_class") == "general-purpose")
        ):
            return "low-move", 64, 1, {"zero_upper": bool(size)}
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
        return "broadcast", bits, lanes, {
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
        elif type(count) is int and 0 <= count < 256:
            meta = {"immediate": count, "out_of_range": "zero"}
            if op in isa.VECTOR_FORMS["group_bytes"]:
                meta["group_bits"] = 128
            return family, layout, size // layout, meta
    elif family in isa.VECTOR_OPERATIONS and len(inputs) == 2 and size and widths[1] == size:
        if widths[0] == size or ordinary_memory(src):
            return family, layout, size // layout, {}
    if len(inputs) == 2 and op == "VPCMPGTD":
        vector_width = widths[1]
        if (
            vector_width
            and (widths[0] == vector_width or ordinary_memory(src))
            and (size == vector_width or mask(dest))
        ):
            return "compare", 32, vector_width // 32, {"predicate": "signed-greater"}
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
    if op == "VPERMQ" and len(inputs) == 2 and size and widths[1] == size:
        lanes = size // 64
        if type(imm) is int and 0 <= imm < 256 and size in (256, 512):
            return (
                "permute",
                64,
                lanes,
                {
                    "lane_map": [
                        [sources[1], 4 * (lane // 4) + ((imm >> (2 * (lane % 4))) & 3)]
                        for lane in range(lanes)
                    ],
                },
            )
        if widths[0] == size and size in (256, 512):
            return "permute", 64, lanes, {"data_operand": sources[0], "index_operand": sources[1]}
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
    family, bits = isa.VECTOR_LAYOUTS.get(op, (None, None))
    if family == "extract" and len(inputs) == 2:
        good_dest = size == bits or ordinary_memory(dest)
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


def avx_effect(op, args):
    """AVX/EVEX 指令语义建模总入口：依次匹配 VPTEST、索引访存、掩码运算与通用向量指令。"""
    if op == "VPTEST" and len(args) == 2:
        width = vector(args[1])
        if width in (128, 256) and (vector(args[0]) == width or ordinary_memory(args[0])):
            return ["read", "read"], width, lane_effect("test", width, 1, [0, 1], None)
    return (
        indexed(op, args)
        or condition_mask(op, args)
        or (vector_operation(op, args) if op.startswith("V") else None)
    )
