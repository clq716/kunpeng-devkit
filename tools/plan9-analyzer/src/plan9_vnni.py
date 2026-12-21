"""解码 AMD64 资产登记的 BYTE/WORD/LONG 指令。拼接边界由 CFG 核对，语义复用 ISA 表。"""

from plan9_isa import (MAX_RAW_BYTES, MODRM_REGISTERS, RAW_ENCODINGS, RAW_STACK_LOADS,
                       integer_immediate, literal_immediate, lookup, raw_address_bytes)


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


def _load_address(data, start, rex, stack, *, hint=False, dst_prefix="X", allow_sib=True):
    """仅接受明确基址及可选变址。拒绝无基址、相对 PC 与非规范的额外前缀。
    dst_prefix 声明 ModR/M reg 字段的目的寄存器类别，allow_sib 关闭 SIB 寻址能力。"""
    modrm = data[start]
    mod, rm = modrm >> 6, modrm & 7
    if hint:
        if mod != 2 or rm == 4 or rex:
            return
        disp_bytes = 4
    else:
        if mod > 1 or rex == 0x40:
            return
        disp_bytes = mod
    if len(data) != start + 1 + (rm == 4) + disp_bytes:
        return
    base, index, scale = rm, None, None
    if rm == 4:
        if not allow_sib:
            return
        sib = data[start + 1]
        base = sib & 7
        ix = ((sib >> 3) & 7) | ((rex & 2) << 2)
        if ix != 4:
            index, scale = MODRM_REGISTERS[ix], 1 << (sib >> 6)
        elif sib != 0x24:
            return
    elif rex & 2:
        return
    if not mod and base == 5:
        return
    name = MODRM_REGISTERS[base | ((rex & 1) << 3)]
    if name == "SP" and (not stack or rex or not mod or index):
        return
    disp = int.from_bytes(data[-disp_bytes:], "little", signed=True) if disp_bytes else 0
    raw = (str(disp) if disp else "") + f"({name})"
    src = {"kind": "memory", "base": name}
    if disp:
        src["offset"] = disp
    if index:
        raw += f"({index}*{scale})"
        src.update(index=index, scale=scale)
    src["raw"] = raw
    if hint:
        return [src]
    dst = ((modrm >> 3) & 7) | ((rex & 4) << 1)
    return [src, _reg(f"{dst_prefix}{dst}")]


def decode_raw(instructions):
    """精确匹配一条编码。无 REX 的 SSE 只能访问 X0..X7，移位的 /digit 不表示目的寄存器。"""
    data = _raw_bytes(instructions)
    if not data:
        return
    for (op, form), (pattern, mask) in RAW_ENCODINGS.items():
        load = form.startswith("xmm-load")
        if not 0 <= len(data) - len(pattern) <= raw_address_bytes(form):
            continue
        if any(v & m != p for v, m, p in zip(data, mask, pattern)):
            continue
        if form == "implicit":
            operands = []
        elif form == "xmm-imm8":
            count = data[-1]
            operands = [{"raw": f"${count}", "kind": "immediate", "value": count}, _reg(f"X{data[-2] & 7}")]
        elif form in ("xmm", "xmm-rex", "xmm-imm8-3a", "xmm-imm8-3a-rex"):
            rex = data[1] if form.endswith("-rex") else 0
            if rex == 0x40:  # 只识别实际扩展了寄存器的前缀。
                return
            has_count = form.startswith("xmm-imm8-3a")
            modrm = data[-2 if has_count else -1]
            src = (modrm & 7) | ((rex & 1) << 3)
            dst = (modrm >> 3 & 7) | ((rex & 4) << 1)
            operands = [_reg(f"X{src}"), _reg(f"X{dst}")]
            if has_count:
                operands.insert(0, {"raw": f"${data[-1]}", "kind": "immediate", "value": data[-1]})
        elif load or form == "prefetch-disp32":
            rex = data[1] if form == "xmm-load-rex" else 0
            start = len(pattern) - 1 if load else 2
            operands = _load_address(data, start, rex, op in RAW_STACK_LOADS, hint=not load)
            if not operands:
                return
        elif form == "vex-load":
            # 只放开目的 YMM 与基址的扩展位；无 SIB 时 VEX.X 不参与寻址，直接忽略。
            # vvvv、W、pp、L 与 0F 38 指令表已由模式固定。
            rex = (~data[1] >> 5 & 1) | (~data[1] >> 7 & 1) << 2
            operands = _load_address(data, 4, rex, op in RAW_STACK_LOADS, allow_sib=False, dst_prefix="Y")
            if not operands:
                return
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


def consecutive(parts):
    """提取器仅为连续的伪指令提供前驱。标签和对齐填充都会中断这条链。"""
    return all(part.get("raw_prev_id") == prev["id"] for prev, part in zip(parts, parts[1:]))


def asm_text(ins):
    return ins["op"] + (" " + ", ".join(ins["args"]) if ins["args"] else "")


def verified_encoding(fn, ins):
    """已拼接的图不再保留全部原始块。字节链和指令必须能逐项复现。"""
    parts = ins["encoding_evidence"]
    decoded = decode_raw(parts)
    if (not decoded or not isinstance(parts, list) or any(ins.get(key) != value for key, value in decoded.items())
            or ins.get("text") != asm_text(decoded) or parts[0].get("id") != ins.get("id")
            or parts[0].get("line") != ins.get("line") or fn.get("macro_incomplete")
            or any(e.get("unresolved_reason") not in (None, "no-in-function-successor")
                   or e.get("target_kind") in {"indirect", "pc-relative"} for e in fn["edges"])):
        return False
    for p in parts:
        if (not isinstance(p.get("id"), str) or not p["id"] or not p.get("line")
                or not p.get("operands") or not p.get("args") or p.get("text") != asm_text(p)
                or p["operands"][0].get("raw") != p["args"][0]):
            return False
    return len({p["id"] for p in parts}) == len(parts) and consecutive(parts)
