"""解码 Go Plan 9 汇编中以 BYTE/LONG 硬编码的寄存器形态 AVX-VNNI VPDPBUSD 指令。"""

from plan9_isa import integer_immediate, literal_immediate


def raw_vnni(instructions):
    """精确解码 5 字节 VEX.128/256.66.0F38.W0 50 /r 寄存器形式指令，返回 VPDPBUSD 结构或 None。

    输入为连续的 BYTE/LONG 伪指令序列（小端字节序）；是否允许合并需由上层 CFG 确认中间无跳转入口。
    """
    if not isinstance(instructions, (list, tuple)) or not 1 <= len(instructions) <= 5:
        return
    data = bytearray()
    for ins in instructions:
        if not isinstance(ins, dict) or not isinstance(ins.get("op"), str):
            return
        size = {"BYTE": 1, "LONG": 4}.get(ins["op"])
        operands = ins.get("operands") or ins.get("args")
        if not size or not isinstance(operands, (list, tuple)) or len(operands) != 1:
            return
        # 前端已按 Go 语法求值。遇到地址、符号或解析缺口时不得再从原文猜数值。
        if ins.get("operands"):
            if not isinstance(operands[0], dict):
                return
            n = integer_immediate(operands[0])
        else:
            n = literal_immediate(operands[0])
        if n is None or not -(1 << (8 * size - 1)) <= n < (1 << (8 * size)):
            return
        data.extend((n % (1 << (size * 8))).to_bytes(size, "little"))
        if len(data) > 5:
            return
    if (
        len(data) != 5
        or data[0] != 0xC4
        or data[1] & 0x1F != 2
        or data[2] & 0x83 != 1
        or data[3] != 0x50
        or data[4] >> 6 != 3
    ):
        return
    _, p, q, _, modrm = data
    width = "Y" if q & 4 else "X"
    src2 = (modrm & 7) | ((~p >> 5 & 1) << 3)
    src1 = ~q >> 3 & 15
    dst = (modrm >> 3 & 7) | ((~p >> 7 & 1) << 3)
    return {"op": "VPDPBUSD", "args": [width + str(n) for n in (src2, src1, dst)]}
