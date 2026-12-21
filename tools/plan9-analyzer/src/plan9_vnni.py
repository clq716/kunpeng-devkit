"""解码 AMD64 资产登记的 BYTE/WORD/LONG 指令。拼接边界由 CFG 核对，语义复用 ISA 表。"""

from plan9_isa import (MAX_RAW_BYTES, MODRM_REGISTERS, RAW_ENCODINGS, RAW_PADDING, RAW_STACK_LOADS, SIB_SCALES, VECTOR_LAYOUTS,
                       VEX_NO_INDEX_SIB, integer_immediate, literal_immediate, lookup, raw_address_bytes)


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
            literal = literal_immediate(raw if raw is not None else (ins.get("args") or [None])[0], grouped=True)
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


def _gpr_pair(modrm, rex):
    """依次返回寄存器模式的 reg 和 r/m，方向由编码形态决定。"""
    reg = (modrm >> 3 & 7) | (rex & 4) << 1
    rm = (modrm & 7) | (rex & 1) << 3
    return _reg(MODRM_REGISTERS[reg]), _reg(MODRM_REGISTERS[rm])


def _load_address(data, start, rex, stack, *, hint=False, dst_prefix="X", allow_sib=True, gpr=False):
    """仅接受明确基址及可选变址。拒绝无基址、相对 PC 与非规范的额外前缀。
    dst_prefix 声明 ModR/M reg 字段的目的寄存器类别，gpr 改用通用寄存器表命名该字段，
    allow_sib 关闭 SIB 寻址能力。"""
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
            index, scale = MODRM_REGISTERS[ix], SIB_SCALES[sib >> 6]
        elif sib != 0x24:
            return
    elif rex & 2:
        return
    if not mod and base == 5:
        return
    name = MODRM_REGISTERS[base | ((rex & 1) << 3)]
    if name == "SP" and (not stack or not gpr and (not mod or rex or index)):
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
    if gpr:
        return [src, _reg(MODRM_REGISTERS[dst])]
    return [src, _reg(f"{dst_prefix}{dst}")]


def _vex_operands(data, form):
    """统一读取规范化 C4 的 R/B、反码 vvvv 和 ModR/M。这里只接受寄存器或简单基址加 disp8。"""
    _, p, q, _, modrm = data[:5]
    reg = ((modrm >> 3) & 7) | ((~p >> 7 & 1) << 3)
    rm = (modrm & 7) | ((~p >> 5 & 1) << 3)
    width = "Y" if q & 4 else "X"
    output = _reg(width + str(reg))
    source = _reg(width + str(~q >> 3 & 15))
    if form in ("vex-nds", "vex-binary", "vex-byte-shuffle"):
        return [_reg(width + str(rm)), source, output]
    if form == "vex-packed" and modrm >> 6 == 3:
        if len(data) == 5:
            return [_reg(width + str(rm)), source, output]
        return
    if form in ("vex-select", "vex-select-y", "vex-shuffle", "vex-permute-qword", "vex-insert-qword", "vex-shift"):
        count = {"raw": f"${data[-1]}", "kind": "immediate", "value": data[-1]}
        if form in ("vex-select", "vex-select-y"):
            return [count, _reg(width + str(rm)), source, output]
        if form != "vex-insert-qword":
            # 立即数移位的 ModR/M.reg 是指令扩展，目的由 vvvv 指定。
            return [count, _reg(width + str(rm)), source if form == "vex-shift" else output]
    insert = form == "vex-insert-qword"
    if modrm >> 6 == 3:
        if len(data) != 5 + insert or form not in {"vex-low-rm", "vex-low-gpr", "vex-insert-qword"}:
            return
        first = dict(_reg(MODRM_REGISTERS[rm]), register_class="general-purpose")
    else:
        rex = (~p >> 5 & 1) | (~p >> 7 & 1) << 2
        address = _load_address(data[:-1] if insert else data, 4, rex, False,
                                allow_sib=form in VEX_NO_INDEX_SIB, dst_prefix=width)
        if not address or "index" in address[0]:
            return
        first, output = address
    if insert:
        return [count, first, source, output]
    if form in ("vex-packed", "vex-update-memory"):
        return [first, source, output]
    if form == "vex-vector-store":
        return [output, first]
    if form == "vex-low-gpr":
        # ModR/M.reg 是 X 源，r/m 是通用寄存器目的。原始搬运不推断物理 SP 改写。
        if first.get("register") in (None, "SP"):
            return
        return [output, first]
    return [first, output]


def _vector_classes(operands):
    for arg in operands:
        if arg.get("kind") == "register" and "register_class" not in arg:
            arg["register_class"] = "vector"


def _same_operands(actual, decoded):
    # JSON 的布尔和浮点数不得因 Python 的数值相等而冒充整数。
    return (actual == decoded and all(type(arg.get("offset", 0)) is int and type(arg.get("value", 0)) is int
                                      and type(arg.get("scale", 1)) is int for arg in actual))


def vector_evidence(op, operands, evidence):
    """动态向量布局与固定 ISA 一样，必须逐项重放本次原始证据，不能由直接助记符绕过。"""
    if evidence is None:
        return True
    if op not in VECTOR_LAYOUTS:
        return False
    decoded = decode_raw(evidence)
    return bool(decoded and decoded["op"] == op and _same_operands(operands, decoded["operands"]))


def _index_encodings():
    """将完整编码按首字节与长度分桶，保留每个掩码覆盖的全部前缀。"""
    index = {}
    for (op, form), (pattern, mask) in RAW_ENCODINGS.items():
        first = (pattern[0],) if mask[0] == 255 else [b for b in range(256) if b & mask[0] == pattern[0]]
        for byte in first:
            for n in range(len(pattern), len(pattern) + raw_address_bytes(form) + 1):
                index.setdefault((byte, n), []).append((op, form, pattern, mask))
    return index


_RAW_INDEX = _index_encodings()


def decode_raw(instructions):
    """精确匹配一条编码。无 REX 的 SSE 只能访问 X0..X7，移位的 /digit 不表示目的寄存器。"""
    data = _raw_bytes(instructions)
    if not data:
        return
    # C5 是 map=0F、W=0、X=B=1 的短前缀，补回 C4 后复用同一资产。
    if len(data) >= 2 and data[0] == 0xC5:
        data = bytes([0xC4, 0x61 | (data[1] & 0x80), data[1] & 0x7F]) + data[2:]
    for op, form, pattern, mask in _RAW_INDEX.get((data[0], len(data)), ()):
        load = form.startswith("xmm-load")
        if any(v & m != p for v, m, p in zip(data, mask, pattern)):
            continue
        if form in ("implicit", "padding"):
            operands = []
        elif form == "xmm-imm8":
            count = data[-1]
            operands = [{"raw": f"${count}", "kind": "immediate", "value": count}, _reg(f"X{data[-2] & 7}")]
        elif form.startswith("gpr-f3-reg") or form in ("xmm", "xmm-rex", "xmm-imm8-3a", "xmm-imm8-3a-rex"):
            rex = data[1] if form.endswith(("-rex", "-w")) else 0
            if rex == 0x40:  # 只识别实际扩展了寄存器的前缀。
                return
            has_count = form.startswith("xmm-imm8-3a")
            modrm = data[-2 if has_count else -1]
            src = (modrm & 7) | ((rex & 1) << 3)
            dst = (modrm >> 3 & 7) | ((rex & 4) << 1)
            if form.startswith("gpr-f3-reg"):
                operands = [_reg(MODRM_REGISTERS[src]), _reg(MODRM_REGISTERS[dst])]
            else:
                operands = [_reg(f"X{src}"), _reg(f"X{dst}")]
            if has_count:
                operands.insert(0, {"raw": f"${data[-1]}", "kind": "immediate", "value": data[-1]})
        elif load or form == "prefetch-disp32":
            rex = data[1] if form == "xmm-load-rex" else 0
            start = len(pattern) - 1 if load else 2
            operands = _load_address(data, start, rex, op in RAW_STACK_LOADS, hint=not load)
            if not operands:
                return
        elif form in ("gpr-sib-word-load", "gpr-sib-word-store"):
            # 两种形式的 ModR/M 均在第 4 字节。复用相同 SIB、方向与位移证据。
            store = form.endswith("-store")
            operands = _load_address(data, 3, data[1 if store else 0], True, gpr=True)
            if not operands or "index" not in operands[0] or operands[1]["register"] == "SP":
                return
            if store:
                operands.reverse()
        elif form == "gpr-rex-load":
            # 普通基址仍限 mod=00。无变址 SIB 仅有规范的 0x24，REX.B 选择 SP 或 R12。
            sib = data[2] & 7 == 4
            if not sib and data[2] >> 6:
                return
            allow_sib = op in RAW_STACK_LOADS
            operands = _load_address(data, 2, data[0], allow_sib, allow_sib=allow_sib, gpr=True)
            if not operands or "index" in operands[0] or sib and operands[1]["register"] == "SP":
                return
        elif form.startswith(("gpr-copy-reg", "gpr-extend-reg")):
            rex = data[0] if form.endswith(("-rex", "-w")) else 0
            if rex == 0x40:
                return
            reg, rm = _gpr_pair(data[-1], rex)
            operands = [reg, rm] if form.startswith("gpr-copy-reg") else [rm, reg]
            if operands[1]["register"] == "SP":
                return
        elif form.startswith(("double-shift", "gpr-imm32-multiply")):
            # 双移位和三操作数乘法的 ModR/M 寄存器方向相反。字节计数保留符号，乘数按原始低 32 位记录。
            rex = data[0] if form.endswith(("-rex", "-w")) else 0
            if rex == 0x40:
                return
            shift = form.startswith("double-shift")
            size = 1 if shift else 4
            modrm = data[-size - 1]
            value = int.from_bytes(data[-size:], "little", signed=shift)
            reg, rm = _gpr_pair(modrm, rex)
            src, dst = (reg, rm) if shift else (rm, reg)
            operands = [{"raw": f"${value}", "kind": "immediate", "value": value}, src, dst]
        elif form.startswith("vex-"):
            operands = _vex_operands(data, form)
            if not operands:
                return
        else:
            return
        # 直接助记符共用的寄存器与立即数范围也适用于原始字节，未证实时不能改写控制流。
        if op in VECTOR_LAYOUTS:
            from plan9_vector import vector_operation

            _vector_classes(operands)
            if not vector_operation(op, operands):
                return
        elif not lookup(op, operands):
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


def encoding_context(fn):
    """函数级重放条件。填充字节与真正的指令流不能混用。"""
    return (not fn.get("macro_incomplete") and not any(
        e.get("unresolved_reason") not in (None, "no-in-function-successor")
        or e.get("target_kind") in {"indirect", "pc-relative"} for e in fn["edges"])
        and len({ins.get("op") in RAW_PADDING for block in fn.get("blocks", ())
                 for ins in block["instructions"] if "encoding_evidence" in ins}) <= 1)


def encoding_successor(ins, edge, successor):
    """原始字节结束基本块，后继必须是紧随其后的同一函数基本块。"""
    return (edge["kind"] == "next" and edge.get("to") == successor["id"]
            and edge.get("line") == ins["line"] and edge.get("target_line") == successor.get("start_line")
            and not any(edge.get(k) for k in ("opcode", "target", "target_kind", "unresolved", "unresolved_reason")))


def verified_encoding(fn, ins):
    return encoding_context(fn) and verified_instruction(ins)


def verified_instruction(ins):
    """已拼接的图不再保留全部原始块。字节链和指令必须能逐项复现。"""
    parts = ins["encoding_evidence"]
    decoded = decode_raw(parts)
    if (not decoded or not isinstance(parts, list) or decoded["op"] != ins.get("op")
            or ins.get("args") != decoded["args"] or not _same_operands(ins.get("operands"), decoded["operands"])
            or ins.get("text") != asm_text(decoded) or parts[0].get("id") != ins.get("id")
            or parts[0].get("line") != ins.get("line")):
        return False
    for p in parts:
        if (not isinstance(p.get("id"), str) or not p["id"] or not p.get("line")
                or not p.get("operands") or not p.get("args") or p.get("text") != asm_text(p)
                or p["operands"][0].get("raw") != p["args"][0]):
            return False
    return len({p["id"] for p in parts}) == len(parts) and consecutive(parts)
