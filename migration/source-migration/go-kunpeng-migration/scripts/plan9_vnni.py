"""解码 AMD64 资产登记的 BYTE/WORD/LONG 指令。拼接边界由 CFG 核对，语义复用 ISA 表。"""

from plan9_isa import MAX_RAW_BYTES, RAW_ENCODINGS, integer_immediate, literal_immediate, lookup


DIRECTIVE_BYTES = {"BYTE": 1, "WORD": 2, "LONG": 4}


def _raw_bytes(instructions):
    """只拼接完整的小端数据伪指令。有类型化证据时不得回退到文本猜值。"""
    if not isinstance(instructions, (list, tuple)) or not 1 <= len(instructions) <= MAX_RAW_BYTES:
        return
    data = bytearray()
    for ins in instructions:
        if not isinstance(ins, dict) or not isinstance(ins.get("op"), str) or "encoding_evidence" in ins:
            return
        size = DIRECTIVE_BYTES.get(ins["op"])
        args = ins.get("operands", ins.get("args"))
        if not size or not isinstance(args, (list, tuple)) or len(args) != 1:
            return
        if "operands" in ins:
            if not isinstance(args[0], dict):
                return
            n = integer_immediate(args[0])
            # 表达式使用 SDK 求值。原文若为单个字面量，必须与求值结果一致。
            if "args" in ins and (not isinstance(ins["args"], (list, tuple)) or len(ins["args"]) != 1
                                  or not isinstance(ins["args"][0], str)):
                return
            raw = args[0].get("raw")
            if "raw" in args[0] and (not isinstance(raw, str) or not raw.strip()
                                     or "args" in ins and ins["args"][0] != raw):
                return
            literal = literal_immediate(raw if raw is not None else (ins.get("args") or [None])[0])
            if literal is not None and literal != n:
                return
        else:
            n = literal_immediate(args[0])
        if n is None or not -(1 << (8 * size - 1)) <= n < (1 << (8 * size)):
            return
        data.extend((n % (1 << (size * 8))).to_bytes(size, "little"))
        if len(data) > MAX_RAW_BYTES:
            return
    return data


def _reg(name):
    return {"raw": name, "kind": "register", "register": name}


def decode_raw(instructions):
    """精确匹配一条编码。无 REX 的 SSE 只能访问 X0..X7，移位的 /digit 不表示目的寄存器。"""
    data = _raw_bytes(instructions)
    if not data:
        return
    for (op, form), (pattern, mask) in RAW_ENCODINGS.items():
        if len(data) != len(pattern) or any(v & m != p for v, m, p in zip(data, mask, pattern)):
            continue
        if form == "implicit":
            operands = []
        elif form == "xmm-imm8":
            count = data[-1]
            operands = [{"raw": f"${count}", "kind": "immediate", "value": count}, _reg(f"X{data[-2] & 7}")]
        elif form == "xmm":
            operands = [_reg(f"X{data[-1] & 7}"), _reg(f"X{data[-1] >> 3 & 7}")]
        elif form == "sp-disp8":
            # 此处只恢复机器 SP 相对地址。栈深、返回地址和 FP 槽另行核对。
            offset = int.from_bytes(data[-1:], "little", signed=True)
            src = {"raw": "(SP)", "kind": "memory", "base": "SP"}
            if offset:
                src.update(raw=f"{offset}(SP)", offset=offset)
            operands = [src, _reg(f"X{data[-3] >> 3 & 7}")]
        elif form == "vex-nds":
            _, p, q, _, modrm = data
            width = "Y" if q & 4 else "X"
            src2 = (modrm & 7) | ((~p >> 5 & 1) << 3)
            src1 = ~q >> 3 & 15
            dst = (modrm >> 3 & 7) | ((~p >> 7 & 1) << 3)
            operands = [_reg(width + str(n)) for n in (src2, src1, dst)]
        else:
            return
        # 直接助记符共用的寄存器与立即数范围也适用于原始字节，未证实时不能改写控制流。
        if not lookup(op, operands):
            return
        return {"op": op, "operands": operands, "args": [a["raw"] for a in operands]}


def raw_vnni(instructions):
    """保留原 VEX VNNI 查询接口及操作数字符串。"""
    decoded = decode_raw(instructions)
    if decoded and (decoded["op"], "vex-nds") in RAW_ENCODINGS:
        return {"op": decoded["op"], "args": decoded["args"]}
