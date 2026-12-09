"""面向编码/向量循环的 AVX 与 EVEX 通道级（lane）数据流副作用建模。"""

import re

WIDTH = {"X": 128, "Y": 256, "Z": 512}
SUFFIX = {"B": 8, "W": 16, "D": 32, "Q": 64}
BITWISE = {"AND": "and", "ANDN": "and-not", "OR": "or", "XOR": "xor", "ADD": "add", "SUB": "sub"}


def register(arg):
    """提取操作数的寄存器名，非寄存器操作数返回空串。"""
    return arg.get("register", "")


def vector(arg):
    """返回向量寄存器位宽（128/256/512）；非向量操作数返回 0。"""
    reg = register(arg)
    return WIDTH.get(reg[:1], 0) if arg.get("register_class") == "vector" else 0


def mask(arg, *, writemask=False):
    """判断操作数是否为 AVX-512 掩码寄存器（`writemask=True` 排除不可做写掩码的 K0）。"""
    return re.fullmatch(r"K[1-7]" if writemask else r"K[0-7]", register(arg)) is not None


def immediate(arg):
    """提取立即数操作数的整数值，非立即数返回 None。"""
    return arg.get("value") if arg.get("kind") == "immediate" else None


def ordinary_memory(arg):
    """判断操作数是否为不含向量变址寄存器（非 gather/scatter）的普通内存寻址。"""
    return arg.get("kind") == "memory" and not re.fullmatch(r"[XYZ]\d+", arg.get("index", ""))


def lane_effect(operation, lane_bits, lanes, inputs, output, **extra):
    """构造统一的通道语义描述字典，供属性图与摘要分析消费。"""
    return dict(operation=operation, lane_bits=lane_bits, lanes=lanes, inputs=inputs, output=output, **extra)


def indexed(op, args):
    """建模 32/64 位同宽 VPGATHER/VPSCATTER 指令的读写角色、掩码清除与异常行为。"""
    if len(args) != 3 or op not in {"VPGATHERDD", "VPGATHERQQ", "VPSCATTERDD", "VPSCATTERQQ"}:
        return
    gather = op.startswith("VPGATHER")
    evex = mask(args[1], writemask=True)
    data_index = 2 if gather else 0
    address_index = (0 if evex else 1) if gather else 2
    mask_index = 1 if evex else 0
    size = vector(args[data_index])
    addr = args[address_index]
    value = register(args[data_index])
    index = addr.get("index", "")
    if (
        not size
        or addr.get("kind") != "memory"
        or not re.fullmatch(value[:1] + r"\d+", index)
        or addr.get("scale") not in (1, 2, 4, 8)
        or index == value
        and gather
        or not evex
        and (
            not gather
            or size == 512
            or vector(args[mask_index]) != size
            or register(args[mask_index]) in {index, value}
        )
    ):
        return
    lane_bits = SUFFIX[op[-1]]
    roles = ["read", "read", "read-write"] if gather else ["read", "read", "write"]
    roles[mask_index] = "read-write"
    return (
        roles,
        lane_bits,
        lane_effect(
            "gather" if gather else "scatter",
            lane_bits,
            size // lane_bits,
            [address_index if gather else data_index],
            data_index if gather else address_index,
            index_bits=lane_bits,
            signed_index=True,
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


def vector_operation(op, args):
    """剥离可选 EVEX 写掩码与 `.Z` 零掩码修饰符，结合描述符生成操作数角色与内存元数据。"""
    base, _, modifier = op.partition(".")
    if modifier not in ("", "Z") or not args:
        return
    output = len(args) - 1
    mask_index = output - 1 if output > 1 and mask(args[output - 1], writemask=True) else None
    if modifier and mask_index is None:
        return
    sources = [i for i in range(output) if i != mask_index]
    dest = args[output]
    inputs = [args[i] for i in sources]
    width = vector(dest) or next((v for a in inputs if (v := vector(a))), 0)
    if not width:
        return
    # 未建模编码返回 None，由上层保留保守数据流缺口。
    detail = vector_descriptor(base, inputs, sources, dest, width)
    if detail is None:
        return
    operation, lane_bits, lanes, meta = detail
    if mask_index is not None:
        if operation in {"extract", "ternary"} or modifier and ordinary_memory(dest):
            return
        inactive = "skip" if ordinary_memory(dest) else "zero" if modifier or mask(dest) else "merge"
        mask_bits = 64 if base == "VSHUFI64X2" else lane_bits
        meta["mask"] = {
            "operand": mask_index,
            "mode": "bit",
            "inactive": inactive,
            "lane_bits": mask_bits,
            "lanes": lane_bits * lanes // mask_bits,
        }
    roles = ["read"] * len(args)
    merge = meta.get("mask", {}).get("inactive") == "merge"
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
    if m := re.fullmatch(r"VMOVD(?:QU|QA)([0-9]+)?", op):
        if len(inputs) == 1 and (
            size and widths[0] == size or ordinary_memory(src) and size or ordinary_memory(dest) and widths[0]
        ):
            bits = int(m[1]) if m[1] else 8
            if bits in (8, 16, 32, 64):
                return "move", bits, width // bits, {}
    if op == "VMOVQ" and len(inputs) == 1:
        if (
            widths[0] == 128
            and (size == 128 or ordinary_memory(dest) or dest.get("register_class") == "general-purpose")
            or size == 128
            and (ordinary_memory(src) or src.get("register_class") == "general-purpose")
        ):
            return "low-move", 64, 1, {"zero_upper": bool(size)}
    if len(inputs) == 1 and size and widths[0] == 128 and op == "VPMOVZXBD":
        return "zero-extend", 32, size // 32, {"source_lane_bits": 8}
    if len(inputs) == 1 and size and (src.get("register_class") == "general-purpose" or ordinary_memory(src)):
        if op in ("VPBROADCASTD", "VPBROADCASTQ"):
            bits = SUFFIX[op[-1]]
            return "broadcast", bits, size // bits, {"access_bits": bits}
    if m := re.fullmatch(r"VP(ANDN?|OR|XOR|ADD|SUB)([BDWQL])?", op):
        if len(inputs) == 2 and size and widths[1] == size and (widths[0] == size or ordinary_memory(src)):
            bits = SUFFIX.get(m[2], 32)
            return BITWISE[m[1]], bits, size // bits, {}
    if m := re.fullmatch(r"VPS(LL|RL)(V?)([DQ]|DQ)", op):
        direction, variable, suffix = m.groups()
        if len(inputs) != 2 or not size or widths[1] != size:
            return
        bits = 8 if suffix == "DQ" else SUFFIX[suffix]
        count = immediate(src)
        if variable and suffix != "DQ" and widths[0] == size:
            return (
                f"shift-{'left' if direction == 'LL' else 'right'}",
                bits,
                size // bits,
                {"out_of_range": "zero"},
            )
        if not variable and type(count) is int and 0 <= count < 256:
            mode = "left" if direction == "LL" else "right"
            return (
                f"shift-{mode}",
                bits,
                size // bits,
                {
                    "immediate": count,
                    "out_of_range": "zero",
                    **({"group_bits": 128} if suffix == "DQ" else {}),
                },
            )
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
    if op == "VSHUFI64X2" and len(inputs) == 3 and size in (256, 512) and widths[1:] == [size, size]:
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
    if op in {"VEXTRACTI32X4", "VEXTRACTI64X2", "VEXTRACTI128", "VPEXTRQ"} and len(inputs) == 2:
        bits = 64 if op == "VPEXTRQ" else 128
        valid_source_width = {128} if bits == 64 else {256} if op == "VEXTRACTI128" else {256, 512}
        good_dest = (
            ordinary_memory(dest) or dest.get("register_class") == "general-purpose"
            if bits == 64
            else size == 128 or ordinary_memory(dest)
        )
        if good_dest and widths[1] in valid_source_width and type(imm) is int and 0 <= imm < 256:
            return "extract", bits, 1, {"lane_map": [[sources[1], imm & (widths[1] // bits - 1)]]}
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
