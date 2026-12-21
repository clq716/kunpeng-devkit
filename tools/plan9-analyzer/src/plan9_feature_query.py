"""核对单块处理器查询的输入、返回槽和符号结果。"""

import plan9_isa as isa
from plan9_calls import eligible_frame, frame_bytes, matches_arg_size, plain_entry, resolved_exit
from plan9_gc_safety import offset, simple_address
from plan9_regions import applicable_frame


def _query_slots(slots, stem):
    """核对 asmdecl 名称。旧图只给出的 argN 可能是占位名，不能据此证明 FP 访问。"""
    names = []
    anonymous = 0
    for i, slot in enumerate(slots):
        display = slot.get("name")
        name = slot.get("fp_name", display)
        if not isinstance(name, str) or not name or name == "_":
            return
        if display == f"arg{i + 1}":
            if "fp_name" not in slot:
                return
            if name != display:
                if name != (stem + str(i) if i else stem):
                    return
                anonymous += 1
        elif "fp_name" in slot:
            return
        names.append(name)
    if anonymous in (0, len(slots)):
        return names


def asm_leaf_evidence(fn, frame, *, empty=False):
    """核对单块 ABI0 查询，指令次序限定为装入输入、查询、输出到结果槽、RET。"""
    blocks = fn.get("blocks") or []
    frame = applicable_frame(fn, frame) or {}
    params, results = (frame.get(key) or [] for key in ("params", "results"))
    evidence = {
        "file": fn["file"], "blocks": len(blocks), "reachable": fn.get("reachable_blocks"),
        "frame": fn.get("frame"), "args_size": fn.get("args_size"),
        "frame_complete": bool(frame.get("complete")), "text_flags": fn.get("text_flags") or [],
        "params": params, "results": results, "query": None, "instructions": [],
    }
    reasons = []
    if len(blocks) != 1:
        return evidence, [f"TEXT has {len(blocks)} basic blocks, exactly 1 required"]
    if evidence["reachable"] != [blocks[0]["id"]] or fn.get("macro_incomplete"):
        reasons.append("incomplete single-block TEXT")
    if empty:
        if (frame_bytes(fn) != 0 or fn.get("args_size") != 0 or fn.get("args_size_omitted")
                or set(evidence["text_flags"]) - {"NOSPLIT"}):
            reasons.append("empty query requires an explicit ABI0 $0-0 frame and no special flags")
    elif not (frame.get("complete") and results and frame_bytes(fn) == 0
            and fn.get("args_size") == results[-1]["offset"] + results[-1]["size"]
            and all(s["type"] == "uint32" and s["size"] == 4 for s in params + results)):
        reasons.append("TEXT requires a zero local frame and the exact declared uint32 ABI0 layout")
    param_names = _query_slots(params, "arg")
    result_names = _query_slots(results, "ret")
    if param_names is None or result_names is None:
        return evidence, reasons + ["missing or ambiguous FP slot name"]
    names = param_names + result_names
    if len(set(names)) != len(names):
        return evidence, reasons + ["ambiguous FP slot name"]
    instructions = blocks[0].get("instructions") or []
    if empty and (len(instructions) != 2 or instructions[0]["op"] not in isa.CPU_QUERIES):
        return evidence, ["expected one CPU query followed by RET, with no computation or memory access"]
    if not instructions or instructions[-1]["op"] != "RET":
        reasons.append("TEXT must end with RET")
    inputs, outputs = [], []
    for i, ins in enumerate(instructions):
        op, operation = ins["op"], ins["operation"]
        args, memory = ins.get("operands") or [], ins.get("memory") or []
        evidence["instructions"].append({k: ins.get(k) for k in (
            "line", "op", "operation", "operands", "reads", "writes", "width_bits", "gaps")})
        where = f"line {ins['line']}: "
        if "encoding_evidence" in ins:
            reasons.append(where + "encoded bytes are not eligible for CPU query exemption")
        query = isa.CPU_QUERIES.get(op)
        allowed_gap = (["unmodelled-instruction-formula:" + op]
                       if query and operation == isa.FORMULA_UNKNOWN else [])
        if (ins.get("gaps") or []) != allowed_gap or ins.get("undefined_flags"):
            reasons.append(where + f"unexpected gaps or undefined flags for {op}")
        if op == "RET":
            if (i != len(instructions) - 1 or operation != "return" or args or memory
                    or ins["reads"] or ins["writes"]):
                reasons.append(where + "expected a final bare RET")
        elif query:
            if (evidence["query"] or args or memory or ins["reads"] != sorted(query["reads"])
                    or ins["writes"] != sorted(query["writes"])):
                reasons.append(where + "expected one query with exact ISA inputs and outputs")
            evidence["query"] = {"op": op, "line": ins["line"], "reads": ins["reads"], "writes": ins["writes"]}
        elif (operation != "copy" or len(args) != 2 or ins.get("roles") != ["read", "write"]
              or ins.get("extension") or ins.get("width_bits") != 32 or ins.get("write_width_bits") != 32):
            reasons.append(where + f"{op} is not a typed copy of one 32-bit word")
        else:
            loading = evidence["query"] is None
            src, reg = args if loading else reversed(args)
            name = reg.get("register")
            if (reg.get("kind") != "register" or reg.get("register_class") != "general-purpose"
                    or ins["reads"] != ([] if loading else [name])
                    or ins["writes"] != ([name] if loading else [])):
                reasons.append(where + "expected a single query register")
                # 非 FP 寻址还可能额外读取基址寄存器，继续报告具体的地址错误。
            if loading and src.get("kind") == "immediate":
                if (memory or type(src.get("value")) is not int or not 0 <= src["value"] < 2**32
                        or src.get("symbol") or src.get("base") or src.get("index")):
                    reasons.append(where + "query input requires a known integer immediate")
                inputs.append((name, None))
                continue
            slots = params if loading else results
            symbol = src.get("symbol") or {}
            fp_names = param_names if loading else result_names
            if (symbol.get("name") not in fp_names or not simple_address(src) or symbol.get("pseudo") != "FP"
                    or slots[fp_names.index(symbol["name"])]["offset"] != offset(src)
                    or len(memory) != 1 or memory[0]["access"] != ("read" if loading else "write")
                    or memory[0]["width_bits"] != 32):
                reasons.append(where + "access outside declared FP slots for this direction")
                continue
            (inputs if loading else outputs).append((name, symbol["name"]))
    if empty:
        return evidence, reasons
    if not evidence["query"]:
        reasons.append("TEXT has no CPU capability query")
    else:
        spec = isa.CPU_QUERIES[evidence["query"]["op"]]
        if ([reg for reg, _ in inputs] != list(spec["reads"])
                or [slot for _, slot in inputs if slot is not None] != param_names):
            reasons.append("query inputs must load each parameter and each input register exactly once in order")
        if ([reg for reg, _ in outputs] != list(spec["writes"])
                or [slot for _, slot in outputs] != result_names):
            reasons.append("expected each result in its ABI slot once in order; clobbering the return value is forbidden")
    return evidence, reasons


def _single_return(fn):
    block, = fn["blocks"]
    code = block["instructions"]
    if (not resolved_exit(fn["edges"], block, "return") or code[-1]["op"] != "RET"
            or fn["entry"] != block["id"] or not block["reachable"] or fn["reachable_blocks"] != [block["id"]]):
        raise ValueError("expected one reachable block ending in a resolved return")
    return code


def _pair_contract(fn, frame, ops, contract):
    """复核唯一的立即数选择值、同一次环境读取和原序返回的两个字。"""
    if (fn.get("goarch") != "amd64" or not fn.get("build_active") or not plain_entry(fn)
            or fn.get("possible_interior_entry") or fn.get("caller_live_out")
            or fn["symbol"].get("linkage") != "package" or eligible_frame(fn) != 0):
        return False
    code = _single_return(fn)
    setup, query, low, high, ret = code
    evidence, reasons = asm_leaf_evidence(fn, frame)
    if reasons or evidence["params"] or len(evidence["results"]) != 2:
        return False
    load, read, first, second, _ = ops
    feature = isa.CPU_QUERIES[query["op"]]
    selector, = feature["reads"]
    if (_constant_op(setup, "copy") != (selector, contract["value"])
            or read["reads"] != {selector: [load["result"]]}
            or read["kind"] != isa.FORMULA_UNKNOWN or read["gaps"] != query["gaps"]):
        return False
    for ins, op in zip(code, ops):
        _check_effects(ins, "return" if ins is ret else "", query=ins is query)
        if (ins["id"] != fn["id"] + "/" + op["id"] or ins["op"] != op["opcode"]
                or op.get("used_by_caller") or op.get("undefined_flag_inputs")):
            return False
    for i, (reg, store, slot) in enumerate(zip(feature["writes"], (first, second), evidence["results"])):
        addr = (low, high)[i]["operands"][1]
        if (slot["offset"] != i * 4 or slot.get("unnamed") or slot.get("name") in ("", "_")
                or type(offset(addr)) is not int or offset(addr) != slot["offset"]
                or addr.keys() - {"kind", "symbol", "offset", "raw"}
                or addr["symbol"].keys() - {"name", "pseudo", "offset"}
                or addr["symbol"].get("offset", 0) not in (0, i * 4)
                or store.get("store") != read["writes"][reg]
                or store["reads"] != {reg: [read["writes"][reg]]}
                or store["gaps"] != ["depends-on-unknown-value"]):
            return False
    return not load["gaps"] and not ops[-1]["gaps"]


def refine_register_read(fn, frame, ops):
    """仅对这一叶子的报告给出正常执行时的符号结果。保留原始 CPG 和运行条件。"""
    if len(ops) != 5 or not (contract := isa.CPU_REGISTER_READS.get(ops[1]["opcode"])):
        return
    try:
        if not _pair_contract(fn, frame, ops, contract):
            return
    except (KeyError, TypeError, ValueError, IndexError, AttributeError):
        return
    query = ops[1]
    query.update(kind="cpu-register-read", runtime_read={
        "source": contract["source"], "requires": contract["requires"],
        "parts": [{"register": reg, "lsb": i * 32, "width": 32, "value": query["writes"][reg]}
                  for i, reg in enumerate(isa.CPU_QUERIES[query["opcode"]]["writes"])],
    })
    for op in ops[1:4]:
        op["source_gaps"], op["gaps"] = op["gaps"], []


def _result_name(fn, frame):
    results = frame.get("results") or []
    if not matches_arg_size(fn, 1):
        raise ValueError("expected an omitted argument area or exactly one byte")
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
        if slot.get("fp_name", name) != name or (name == "arg1" and "fp_name" not in slot):
            raise ValueError("ambiguous bool result name")
        return name
    if slot["unnamed"] is not True or name != "arg1" or slot.get("fp_name", "ret") != "ret":
        raise ValueError("invalid anonymous result evidence")
    return "ret"


def _check_effects(ins, flow, *, query=False):
    # 与调用方共用已有的 plan9-cfg 导入路径。只从操作码和操作数重新展开，拒绝额外效果。
    from effects import effects

    op, operands = ins["op"], ins["operands"]
    args = [arg["raw"] for arg in operands]
    if ins["args"] != args or ins["text"] != op + (" " + ", ".join(args) if args else ""):
        raise ValueError(f"line {ins['line']}: operand evidence does not match {op}")
    fresh = {"op": op, "operands": operands}
    effects(fresh, "amd64", flow)
    expected = ["unmodelled-instruction-formula:" + op] if query else []
    if (ins.get("flow") != flow or fresh["gaps"] != expected or set(fresh["reads"]).intersection(isa.FLAGS)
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
                or symbol.get("name") != fn["name"] or fn["name"][:1].isupper() or eligible_frame(fn) != 0):
            raise ValueError("expected one active, private, zero-frame AMD64 ABI0 leaf")
        code = _single_return(fn)
        if len(code) not in (5, 6):
            raise ValueError("expected one constant load, query, optional shift, mask, result store and RET")
        evidence["instructions"] = [{k: ins.get(k) for k in (
            "line", "op", "operation", "operands", "reads", "writes", "width_bits", "gaps")} for ins in code]
        evidence["feature"] = _feature(code, _result_name(fn, frame))
        evidence["query"] = {k: code[1][k] for k in ("op", "line", "reads", "writes")}
    except (ValueError, TypeError, KeyError, AttributeError, IndexError) as exc:
        return evidence, [f"unproven CPU feature query: {exc}"]
    return evidence, []
