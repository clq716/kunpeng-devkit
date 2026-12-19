"""面向编码/向量循环的 AVX 与 EVEX 通道级（lane）数据流副作用建模。"""

import plan9_isa as isa
from plan9_isa import integer_immediate as immediate, mask
from plan9_vector import SUFFIX, lane_effect, ordinary_memory, register, vector, vector_operation

BITWISE = {"AND": "and", "ANDN": "and-not", "OR": "or", "XOR": "xor", "ADD": "add", "SUB": "sub"}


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
