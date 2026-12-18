"""按 ISA 已登记的常量选择值与位号，核验单块布尔特性查询的读写证据。"""

import plan9_isa as isa
from plan9_calls import _eligible_frame
from plan9_gc_safety import offset, simple_address
from plan9_regions import applicable_frame


def _result_name(fn, frame):
    results = frame.get("results") or []
    size = fn.get("args_size")
    omitted = fn.get("args_size_omitted", False)
    if not ((omitted is True and "args_size" not in fn)
            or (omitted is False and type(size) is int and size == 1)):
        raise ValueError("expected an omitted argument area or exactly one byte")
    _, sep, suffix = fn["frame"].partition("-")
    if sep and (omitted or isa.literal_immediate("$" + suffix) != size):
        raise ValueError("conflicting TEXT argument area")
    if frame.get("complete") is not True or frame.get("params") != [] or len(results) != 1:
        raise ValueError("expected a complete ABI0 frame with no arguments and one result")
    slot = results[0]
    name = slot.get("name")
    if (not name or name == "_" or slot.get("type") != "bool"
            or type(slot.get("offset")) is not int or slot["offset"] != 0
            or type(slot.get("size")) is not int or slot["size"] != 1):
        raise ValueError("expected one bool result at FP offset zero")
    # 无名结果才使用 Go 的 ret 槽名。不能从自动分配的 arg1 字符串倒推匿名。
    if slot.get("unnamed", False) is False:
        return name
    if slot["unnamed"] is not True or name != "arg1":
        raise ValueError("invalid anonymous result evidence")
    return "ret"


def _check_effects(ins, flow):
    # 与调用方共用已有的 plan9-cfg 导入路径。只从操作码和操作数重新展开，拒绝额外效果。
    from effects import effects

    op, operands = ins["op"], ins["operands"]
    args = [arg["raw"] for arg in operands]
    if ins["args"] != args or ins["text"] != op + (" " + ", ".join(args) if args else ""):
        raise ValueError(f"line {ins['line']}: operand evidence does not match {op}")
    fresh = {"op": op, "operands": operands}
    effects(fresh, "amd64", flow)
    if (ins.get("flow") != flow or fresh["gaps"] or set(fresh["reads"]).intersection(isa.FLAGS)
            or any(ins.get(k) != v for k, v in fresh.items())
            or any(k in ins for k in ("encoding_evidence", "raw_prev_id", "extension", "constant_result",
                                       "lane_effect", "repeat", "traps", "preserved_flags", "undefined_flag_inputs",
                                       "stack_immediate", "result_requires_nonzero", "call_effect"))):
        raise ValueError(f"line {ins['line']}: unexpected effects, flag input or encoded bytes for {op}")


def _register(arg):
    name = arg.get("register")
    if (arg.get("kind") != "register" or arg.get("register_class") != "general-purpose"
            or name not in isa.GPRS or arg.get("raw") != name
            or arg.keys() - {"kind", "register_class", "register", "raw"}):
        raise ValueError("expected a bare general-purpose register")
    return name


def _constant_op(ins, operation):
    immediate, dst = ins["operands"]
    value = isa.integer_immediate(immediate)
    if (ins["operation"] != operation or ins["width_bits"] not in (32, 64)
            or ins["write_width_bits"] != ins["width_bits"] or ins["memory"]
            or value is None or isa.literal_immediate(immediate.get("raw")) != value):
        raise ValueError(f"line {ins['line']}: expected a 32/64-bit {operation} with a literal immediate")
    return _register(dst), value


def _check_store(ins, reg, result):
    src, addr = ins["operands"]
    symbol = addr.get("symbol") or {}
    if (ins["operation"] != "copy" or _register(src) != reg or not simple_address(addr)
            or addr.keys() - {"kind", "symbol", "offset", "raw"} or type(offset(addr)) is not int or offset(addr) != 0
            or symbol.keys() - {"name", "pseudo", "offset"} or type(symbol.get("offset", 0)) is not int
            or symbol.get("offset", 0) != 0
            or symbol.get("name") != result or symbol.get("pseudo") != "FP"
            or ins["reads"] != [reg] or ins["writes"] or ins["write_width_bits"] != 8
            or ins["memory"] != [{"operand": 1, "address": addr, "access": "write", "width_bits": 8}]):
        raise ValueError(f"line {ins['line']}: expected the extracted byte in {result}+0(FP)")


def _feature(code, result):
    load, query, *shift, mask, store, ret = code
    for ins in code:
        _check_effects(ins, "return" if ins is ret else "")
    selector, value = _constant_op(load, "copy")
    fields = isa.CPU_FEATURE_FIELDS.get((query["op"], selector, value))
    if not fields or query["operands"] or query["memory"]:
        raise ValueError("CPU query or constant selector is not registered")
    reg, one = _constant_op(mask, "and")
    # 第 0 位直接取低位。其余位必须精确右移，不能依赖硬件对移位数取模。
    source, bit = _constant_op(shift[0], "shr") if shift else (reg, 0)
    name = fields.get((reg, bit))
    if one != 1 or source != reg or not name:
        raise ValueError("expected a registered output bit and AND 1 on the same register")
    _check_store(store, reg, result)
    if ret["op"] != "RET" or ret["operation"] != "return" or ret["operands"]:
        raise ValueError("expected a final bare RET")
    return {"name": name, "op": query["op"], "selector": selector, "value": value, "register": reg, "bit": bit}


def feature_query_evidence(fn, frame):
    """只证明查询叶本身。分派用途、构建和交付仍由调用方独立核对。"""
    blocks = fn.get("blocks") or []
    frame = applicable_frame(fn, frame) or {}
    evidence = {
        "file": fn["file"], "blocks": len(blocks), "reachable": fn.get("reachable_blocks"),
        "frame": fn.get("frame"), "args_size": fn.get("args_size"),
        "args_size_omitted": fn.get("args_size_omitted", False),
        "frame_complete": bool(frame.get("complete")), "text_flags": fn.get("text_flags") or [],
        "params": frame.get("params") or [], "results": frame.get("results") or [],
        "query": None, "feature": None, "instructions": [],
    }
    try:
        symbol = fn["symbol"]
        if (len(blocks) != 1 or not fn.get("build_active") or fn.get("macro_incomplete")
                or symbol.get("linkage") != "package" or symbol.get("pseudo") != "SB"
                or symbol.get("offset") or symbol.get("package") or symbol.get("static")
                or symbol.get("name") != fn["name"] or fn["name"][:1].isupper() or _eligible_frame(fn) != 0):
            raise ValueError("expected one active, private, zero-frame AMD64 ABI0 leaf")
        block = blocks[0]
        code = block["instructions"]
        edge, = fn["edges"]
        if (not code or fn["entry"] != block["id"] or not block["reachable"] or evidence["reachable"] != [block["id"]]
                or edge["from"] != block["id"] or edge["kind"] != "return" or edge["opcode"] != "RET"
                or edge.get("to") or edge.get("unresolved_reason") or edge["line"] != code[-1]["line"]):
            raise ValueError("expected one reachable block ending in a resolved return")
        if len(code) not in (5, 6):
            raise ValueError("expected one constant load, query, optional shift, mask, result store and RET")
        evidence["instructions"] = [{k: ins.get(k) for k in (
            "line", "op", "operation", "operands", "reads", "writes", "width_bits", "gaps")} for ins in code]
        evidence["feature"] = _feature(code, _result_name(fn, frame))
        evidence["query"] = {k: code[1][k] for k in ("op", "line", "reads", "writes")}
    except (ValueError, TypeError, KeyError, AttributeError, IndexError) as exc:
        return evidence, [f"unproven CPU feature query: {exc}"]
    return evidence, []
