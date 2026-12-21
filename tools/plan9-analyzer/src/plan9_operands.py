"""按操作数角色推导显式寄存器与内存读写，供提取器和整函数匹配复核共用。"""

import re

import plan9_isa as isa


def unit(name, arch):
    """将别名和子寄存器名归并到同一逻辑寄存器单元。"""
    if arch == "amd64":
        return isa.unit(name)
    if re.fullmatch(r"[VFZ]\d+", name):
        return "Z" + name[1:]
    return name


def apply_operand_effects(operands, roles, arch, op, width, write_width, lane, read, write, memory, gaps):
    """按角色展开各操作数的寄存器读写、访存条目与未解析操作数缺口。

    `width` 是访存位宽，`write_width` 是目标寄存器整写的位宽，两者对带目标宽度后缀的
    零/符号扩展传送不同（如 MOVBQZX 读 8 位内存却整写 64 位寄存器）。
    """
    # 由汇编器生成的浮点常量池读取没有显式内存操作数。
    if lane and lane.get("constant_symbol"):
        memory.append({
            "operand": None, "access": "read", "width_bits": width,
            "address": {"kind": "memory", "symbol": {"pseudo": "SB", "name": lane["constant_symbol"]}},
        })
    for i, (arg, role) in enumerate(zip(operands, roles)):
        if role == "ignore":
            continue  # 带地址的 NOP 也不读取寻址寄存器。
        kind = arg["kind"]
        if arch == "amd64" and kind == "memory" and role != "unknown":
            arg = isa.effective_address(arg, lea=role == "address")
        if arch == "amd64" and (arg.get("symbol") or {}).get("pseudo") == "SP":
            read.add("SP")
        # 共享链接的 TLS 变址依赖实际基址。只有成对的初始化和加载能消除此缺口。
        if arch == "amd64" and arg.get("index") == isa.THREAD_LOCAL_LOAD["register"]:
            gaps.append("unresolved-operand:" + arg["raw"])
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
            access_width = width
            if role == "target" and arg.get("symbol", {}).get("pseudo") == "SB" and not arg.get("base"):
                if arch != "amd64" or op != isa.ABI0_CALL or arg.get("indirect") is not True:
                    continue
                # 读取指针槽，与被调代码可能执行的任意读写分别建模。
                access_width = isa.RETURN_BYTES * 8
            access = {
                "operand": i,
                "address": arg,
                "access": "read" if role == "target" else role,
                "width_bits": access_width,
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
