"""为直接调用确定正常返回时的帧基址和可保留寄存器。调用本身始终保留缺口。"""

from plan9_gc_safety import simple_address
from plan9_isa import GPRS, LEAF_ALLOWED, LEAF_CLOBBERS, LEAF_REQUIRED, VECTOR_UNITS


def frame_bytes(function):
    """固定 TEXT 帧大小，无法确定时与零帧区分。"""
    text = (function.get("frame") or "").strip()
    if not text.startswith("$"):
        return None
    size, sep, args = text[1:].partition("-")
    if sep and not args.strip().isdecimal():
        return None
    try:
        value = int(size.strip(), 0)
    except ValueError:
        return None
    return value if value >= 0 else None


def direct_symbol(ins):
    """仅接受零偏移、无基址和变址的具名 SB 目标。"""
    if len(ins["operands"]) != 1:
        return None
    operand = ins["operands"][0]
    symbol = operand.get("symbol") or {}
    if (simple_address(operand) and not operand.get("base") and not operand.get("offset")
            and symbol.get("pseudo") == "SB" and symbol.get("name") and not symbol.get("offset")):
        return symbol


def matches_target(function, target):
    """候选已按架构、目录、符号名和 ABI 分组，再检查定义的包、偏移和链接范围。"""
    declared = function["symbol"]
    package = declared.get("package", "").replace("∕", "/")
    return (not declared.get("offset") and declared.get("name") == target.get("name")
            and (not package or package == target.get("package", "").replace("∕", "/"))
            and declared.get("linkage") == target.get("linkage")
            and bool(declared.get("static")) == bool(target.get("static")))


def unknown_clobber(ins):
    """仅排序未决的指令仍有内存屏障，不因此覆盖寄存器。"""
    return bool(ins["gaps"]) and ins["gaps"] not in (
        ["non-temporal-store-requires-ordering"], ["memory-ordering-barrier"])


def mark_normal_returns(function, blocks, by_source, reached):
    """正常返回后的 SP 记作新的逻辑帧基址，不与调用前的物理地址等同。"""
    if function["goarch"] != "amd64":
        return
    direct = []
    frame_intact = True
    for block in reached:
        instructions = blocks[block]["instructions"]
        for ins in instructions:
            if ins["operation"] == "call":
                outgoing = by_source[block]
                if (ins is instructions[-1] and ins["flow"] == "call" and direct_symbol(ins)
                        and ins["gaps"] == ["call-effects-require-summary"]
                        and len(outgoing) == 2 and not any(e.get("unresolved_reason") for e in outgoing)
                        and outgoing[0]["kind"] == "call" and not outgoing[0].get("to")
                        and outgoing[0].get("target_kind", "symbol") == "symbol"
                        and outgoing[1]["kind"] == "next" and outgoing[1].get("to") in reached):
                    direct.append(ins)
                    continue
            if "SP" in ins["writes"] or unknown_clobber(ins):
                frame_intact = False
    for ins in direct:
        ins["call_effect"] = {"restores_frame_base": frame_intact}


def local_transfer(function, ins):
    """只在同包 ABI0 汇编之间使用局部摘要。跨 ABI 的包装代码可能重置 X15。"""
    if function["goarch"] != "amd64" or function["symbol"].get("abi", "") not in ("", "ABI0"):
        return False
    target = direct_symbol(ins)
    return bool(target and not target.get("package") and target.get("linkage") in ("bare", "package")
                and target.get("abi", "") in ("", "ABI0"))


def _eligible_frame(function):
    flags = set(function.get("text_flags") or ())
    size = frame_bytes(function)
    if (function["goarch"] != "amd64" or not LEAF_REQUIRED <= flags <= LEAF_ALLOWED
            or size is None or (size and "NOFRAME" in flags)
            or function["symbol"].get("abi", "") not in ("", "ABI0")):
        return None
    return size


def forwards_call(function, ins):
    """只有无帧、无附加指令、目标已解析的单次直接跳转，才原样传递调用上下文。"""
    if (len(function["blocks"]) != 1 or len(function["edges"]) != 1
            or _eligible_frame(function) != 0 or not local_transfer(function, ins)):
        return False
    edge = function["edges"][0]
    return (edge["kind"] == "jump" and not edge.get("to") and ins["operation"] == "jump"
            and not ins["gaps"] and len(function["blocks"][0]["instructions"]) == 1)


def leaf_registers(function):
    """汇总所有可达路径的改写并集。非叶、外跳和不透明形态都无法缩小改写范围。"""
    size = _eligible_frame(function)
    if size is None:
        return None
    reached = set(function["reachable_blocks"])
    returns, sources = set(), set()
    for edge in function["edges"]:
        if edge["from"] not in reached:
            continue
        sources.add(edge["from"])
        if edge.get("unresolved_reason"):
            return None
        if edge["kind"] == "return":
            returns.add(edge["from"])
        elif edge["kind"] not in ("next", "taken", "fallthrough", "jump") or edge.get("to") not in reached:
            return None
    if not returns or sources != reached:
        return None
    writes, reads = set(LEAF_CLOBBERS), set()
    # Go 汇编器扫描整个 TEXT 决定是否为零帧函数建立 BP，包括不可达调用。
    if not size and not any(
        i["gaps"] or i["operation"] in ("call", "opaque")
        for b in function["blocks"] if b["id"] not in reached for i in b["instructions"]
    ):
        writes.discard("BP")  # 下方仍会合并可达指令的显式改写。
    for block in function["blocks"]:
        if block["id"] not in reached:
            continue
        end = block["instructions"][-1]
        if block["id"] in returns and (end["operation"] != "return" or end["operands"]):
            return None
        for ins in block["instructions"]:
            if ins["gaps"] or "SP" in ins["writes"] or ins["operation"] == "call":
                return None
            writes.update(ins["writes"])
            reads.update(ins["reads"])
    return sorted(writes), reads


def return_definitions(function, outgoing):
    """在任一出口可见的定义必须保留，仅所有正常出口均定义的寄存器可供调用后使用。"""
    origins = {}
    for edge in function["edges"]:
        if edge["kind"] != "return" or edge["from"] not in outgoing:
            continue
        for reg, choices in outgoing[edge["from"]].items():
            if reg != "@memory":
                origins.setdefault(reg, set()).update(choices)
    possible = {r: sorted(s - {function["id"]}) for r, s in origins.items() if s - {function["id"]}}
    definite = {r: sites for r, sites in possible.items()
                if function["id"] not in origins[r] and r not in LEAF_CLOBBERS
                and (r in GPRS or r in VECTOR_UNITS)}
    return {"possible": possible, "definite": definite}
