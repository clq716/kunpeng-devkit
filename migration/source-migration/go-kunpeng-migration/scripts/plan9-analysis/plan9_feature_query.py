"""核对处理器查询的输入、运行前提、返回槽和符号结果。"""

import plan9_isa as isa
from plan9_frame import (
    _is_acyclic_leaf, direct_predecessors, eligible_frame, fp_slot_names, frame_bytes, matches_arg_size, plain_entry, resolved_exit,
)
from plan9_gc_safety import offset, simple_address
from plan9_flow import edge_excludes
from plan9_regions import applicable_frame
from plan9_vnni import encoding_successor, verified_encoding
from effects import check_direct_effects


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
    param_names = fp_slot_names(params, "arg")
    result_names = fp_slot_names(results, "ret")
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


def check_register_read_effects(fn, ins):
    """复核只读寄存器查询本身。选择值和运行条件由使用方另证。"""
    prefix = fn["id"] + "/"
    if (fn.get("goarch") != "amd64" or ins["op"] not in isa.CPU_REGISTER_READS and ins["op"] not in isa.COUNTER_READS
            or fn.get("possible_interior_entry") or fn.get("macro_incomplete") or ins.get("macro_id")
            or not ins["id"].startswith(prefix) or ins.get("source_file") != fn.get("source_file")):
        raise ValueError("unverified register read origin")
    if "encoding_evidence" not in ins:
        return check_direct_effects(ins, "", formula_gap=True)
    if not verified_encoding(fn, ins):
        raise ValueError("unverified register read encoding")
    parts = ins["encoding_evidence"]
    if (ins.get("column") != parts[0].get("column") or "raw_prev_id" in parts[0]
            or any(not p["id"].startswith(prefix) or p.get("macro_id")
                   or p.get("source_file") != ins.get("source_file")
                   or isa.literal_immediate(p["args"][0], grouped=True) != p["operands"][0]["value"]
                   for p in parts)):
        raise ValueError("inconsistent register read encoding source")
    # 拼接的伪指令结束基本块，且只能顺序到达原码后的下一块。
    blocks = fn["blocks"]
    block, = (i for i, b in enumerate(blocks[:-1]) if b["instructions"][-1] == ins)
    edge, = (e for e in fn["edges"] if e["from"] == blocks[block]["id"])
    if not encoding_successor(ins, edge, blocks[block + 1]):
        raise ValueError("unverified register read continuation")
    direct = ins.copy()
    del direct["encoding_evidence"]
    check_direct_effects(direct, "next", formula_gap=True)


def _pair_contract(fn, frame, ops, contract):
    """复核唯一的立即数选择值、同一次环境读取和原序返回的两个字。"""
    if (fn.get("goarch") != "amd64" or not fn.get("build_active") or not plain_entry(fn)
            or fn.get("possible_interior_entry")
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
        check_direct_effects(ins, "return" if ins is ret else "", formula_gap=ins is query)
        if (ins["id"] != fn["id"] + "/" + op["id"] or ins["op"] != op["opcode"]
                or op.get("undefined_flag_inputs")):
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
    _bind_register_read(ops[1], contract)
    for op in ops[2:4]:
        op["source_gaps"], op["gaps"] = op["gaps"], []


def _bind_register_read(query, contract, guard=None):
    """只重建本次读取的两个符号结果，不把宿主能力或环境状态当作常量。"""
    evidence = {
        "source": contract["source"], "requires": contract["requires"],
        "parts": [{"register": reg, "lsb": i * 32, "width": 32, "value": query["writes"][reg]}
                  for i, reg in enumerate(isa.CPU_QUERIES[query["opcode"]]["writes"])],
    }
    if guard:
        evidence["guard"] = guard
    query.update(kind="cpu-register-read", runtime_read=evidence, source_gaps=query["gaps"], gaps=[])


def _guard_path(fn, block):
    """只沿查询块到入口的唯一前驱链取证。核对分支目标与顺序边，不跨调用或循环。"""
    blocks = {b["id"]: b for b in fn["blocks"]}
    if fn.get("build_active") is not True or not plain_entry(fn):
        return
    incoming = direct_predecessors(fn, blocks)
    if not incoming:
        return
    path = []
    while block != fn["entry"]:
        if len(incoming[block]) != 1 or len(path) >= len(blocks):
            return
        edge, = incoming[block]
        block = edge["from"]
        path.append((blocks[block], edge))
    if not incoming[block]:
        return path


def _required_bit(block, edge, ops, guard):
    """直接测试须只包含目标位。取反后测试为零可以同时证明掩码中的每一位。"""
    probe, selector, leaf, register, bit = guard
    code = block["instructions"]
    if len(code) < 4 or edge["kind"] not in ("taken", "fallthrough"):
        return
    test, branch = code[-2:]
    if test["operation"] != "test" or test["width_bits"] != 32 or branch["reads"] != ["ZF"]:
        return
    check_direct_effects(test, "")
    check_direct_effects(branch, "taken", flag_inputs=("ZF",))
    immediate, dst = test["operands"]
    mask = isa.integer_immediate(immediate)
    if (_register(dst) != register or mask is None or not 0 < mask < 2**32 or not mask & (1 << bit)
            or (isa.literal_immediate(immediate["raw"], grouped=True) != mask
                and not (mask == 1 << bit and immediate["raw"].split() == ["$", "(", "1", "<<", str(bit), ")"]))):
        return
    index = len(code) - 3
    inverted = code[index]["operation"] == "not"
    if inverted:
        inv = code[index]
        check_direct_effects(inv, "")
        if inv["width_bits"] != 32 or _register(inv["operands"][0]) != register:
            return
        index -= 1
    elif mask != 1 << bit:
        return
    query = code[index]
    if index < 1 or query["op"] != probe:
        return
    check_direct_effects(query, "")
    load = code[index - 1]
    # 可跳过一个已复核的无关输入清零，但不得用窄写或旧图的寄存器名推断叶号。
    if "constant_result" in load:
        check_direct_effects(load, "")
        unused = set(isa.CPU_QUERIES[probe]["reads"]) - {selector}
        if (index < 2 or load["constant_result"] != 0 or load["write_width_bits"] not in (32, 64)
                or any(_register(a) not in unused for a in load["operands"])):
            return
        load = code[index - 2]
    check_direct_effects(load, "")
    if (_constant_op(load, "copy") != (selector, leaf)
            or ops[query["id"]]["reads"].get(selector) != [ops[load["id"]]["writes"][selector]]):
        return
    if not edge_excludes(ops[test["id"]], ops[branch["id"]], edge, {"ZF": int(not inverted)}):
        return
    return {"query": ops[query["id"]]["id"], "leaf": leaf, "test": ops[test["id"]]["id"],
            "branch": ops[branch["id"]]["id"], "edge": edge["kind"], "mask": mask,
            "register": register, "bit": bit, "inverted": inverted}


def refine_guarded_read(fn, by_id, ins):
    """在未知值传播前核验同函数运行前提。任何证据不足都保留原始缺口。"""
    try:
        check_register_read_effects(fn, ins)
        code = [i for b in fn["blocks"] for i in b["instructions"]]
        if any(i.get("macro_id") or (i is not ins and i["gaps"]) for i in code):
            return
        ops = {fn["id"] + "/" + ident: op for ident, op in by_id.items()}
        query = ops[ins["id"]]
        pos = code.index(ins)
        if not pos or query["kind"] != isa.FORMULA_UNKNOWN or query["gaps"] != ins["gaps"]:
            return
        setup = code[pos - 1]
        load = ops[setup["id"]]
        selector, = isa.CPU_QUERIES[ins["op"]]["reads"]
        contract = isa.CPU_REGISTER_READS[ins["op"]]
        if (load["block"] != query["block"] or load["write_width"] not in (32, 64)
                or query["reads"] != {selector: [load["writes"][selector]]}):
            return
        check_direct_effects(setup, "")
        if "constant_result" in setup:
            if (setup["constant_result"] != contract["value"]
                    or any(_register(a) != selector for a in setup["operands"])):
                return
        elif _constant_op(setup, "copy") != (selector, contract["value"]):
            return
        for block, edge in _guard_path(fn, query["block"]) or ():
            guard = _required_bit(block, edge, ops, isa.CPU_READ_GUARDS[ins["op"]])
            if guard:
                _bind_register_read(query, contract, guard)
                return
    except (KeyError, IndexError, StopIteration, TypeError, ValueError, AttributeError):
        return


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


def _check_store(ins, reg, result, bits=8):
    src, addr = ins["operands"]
    symbol = addr.get("symbol") or {}
    if (ins["operation"] != "copy" or _register(src) != reg or not simple_address(addr)
            or addr.keys() - {"kind", "symbol", "offset", "raw"} or type(offset(addr)) is not int or offset(addr) != 0
            or symbol.keys() - {"name", "pseudo", "offset"} or type(symbol.get("offset", 0)) is not int
            or symbol.get("offset", 0) != 0
            or symbol.get("name") != result or symbol.get("pseudo") != "FP"
            or ins["reads"] != [reg] or ins["writes"] or ins["write_width_bits"] != bits
            or ins["memory"] != [{"operand": 1, "address": addr, "access": "write", "width_bits": bits}]):
        raise ValueError(f"line {ins['line']}: expected a {bits}-bit result in {result}+0(FP)")


def _counter_leaf(fn, frame, ops, index):
    """仅核对一次采样、寄存器计算、单槽写回的直线函数。CPUID 可位于两端。"""
    frame = applicable_frame(fn, frame) or {}
    blocks = fn["blocks"]
    if (eligible_frame(fn) != 0 or fn["symbol"].get("linkage") != "package"
            or not matches_arg_size(fn, 8) or frame.get("complete") is not True or frame.get("params") != []
            or _guard_path(fn, blocks[-1]["id"]) is None
            or any(e["kind"] not in ("next", "return") for e in fn["edges"])):
        return
    slot, = frame["results"]
    result, = fp_slot_names([slot], "ret")
    if (type(slot["offset"]) is not int or slot["offset"] != 0 or type(slot["size"]) is not int
            or slot["size"] != 8 or slot["type"] not in ("int", "uint", "int64", "uint64")):
        return
    code = [i for b in blocks for i in b["instructions"]]
    ins, query = code[index], ops[index]
    check_register_read_effects(fn, ins)
    if (query["kind"] != isa.FORMULA_UNKNOWN or query["gaps"] != ins["gaps"]
            or code[-1]["op"] != "RET" or len(code) != len(ops)):
        return
    values = dict(query["writes"])
    stored = False
    for pos, (item, op) in enumerate(zip(code, ops)):
        if (item["id"] != fn["id"] + "/" + op["id"] or item["op"] != op["opcode"]
                or item.get("macro_id") or item.get("source_file") != ins.get("source_file")
                or op.get("undefined_flag_inputs")):
            return
        if item is ins:
            continue
        check_direct_effects(item, "return" if item is code[-1] else "")
        if op["gaps"] != (["depends-on-unknown-value"] if index < pos < len(code) - 1 else []):
            return
        if item is code[-1]:
            return stored
        if op["kind"] == "cpuid" and pos in (0, len(code) - 2):
            continue
        if (pos < index or stored or not op["reads"]
                or any(refs != [values[reg]] for reg, refs in op["reads"].items())):
            return
        if item["memory"]:
            reg = _register(item["operands"][0])
            _check_store(item, reg, result, 64)
            addr = item["operands"][1]["raw"].replace(" ", "")
            if addr not in (result + "+0(FP)", result + "(FP)") or op["store"] != values[reg]:
                return
            stored = True
        else:
            for operand in item["operands"]:
                if operand["kind"] == "immediate":
                    value = isa.integer_immediate(operand)
                    if value is None or isa.literal_immediate(operand["raw"], grouped=True) != value:
                        return
                elif _register(operand) == "SP":
                    return
            values.update((reg, value) for reg, value in op["writes"].items() if reg in isa.GPRS)


def refine_counter_read(fn, frame, ops):
    """保留运行条件。来源指向单次动态采样，绝不在不同指令间复用计数器值。"""
    index = int(bool(ops) and ops[0]["kind"] == "cpuid")
    if len(ops) < index + 3 or not (parts := isa.COUNTER_OUTPUTS.get(ops[index]["opcode"])):
        return
    try:
        if not _counter_leaf(fn, frame, ops, index):
            return
    except (KeyError, TypeError, ValueError, IndexError, AttributeError):
        return
    query = ops[index]
    query.update(kind="counter-read", runtime_read={
        "requires": query["opcode"] + "-enabled",
        "parts": [dict(p, value=query["writes"][p["register"]]) for p in parts],
    })
    for op in ops[index:-1]:
        op["source_gaps"], op["gaps"] = op["gaps"], []


def _feature(code, result):
    load, query, *shift, mask, store, ret = code
    for ins in code:
        check_direct_effects(ins, "return" if ins is ret else "")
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


# 汇编器不认识 `XGETBV` 时的写法，逐字节一致才算这条指令。
_XGETBV_BYTES = [0x0F, 0x01, 0xD0]
# 只在寄存器间计算或按标志跳转的操作，不读写内存时没有其他作用。
_PROBE_OPERATIONS = frozenset({"copy", "compare", "test", "and", "or", "xor", "not", "shl", "shr", "sar", "add", "sub", "bit-test", "setcc",
                               "zero-extend", "branch", "jump", "nop"})


def _probe_instruction(ins, result):
    """核对探测函数的一条指令，返回它是否写了结果槽。"""
    where = f"line {ins.get('line')}: "
    query, memory = isa.CPU_QUERIES.get(ins["op"]), ins.get("memory") or []
    if "encoding_evidence" in ins:
        raw = [arg.get("value") for item in ins["encoding_evidence"] for arg in item.get("operands") or []]
        if ins["op"] != "XGETBV" or raw != _XGETBV_BYTES or any(item.get("op") != "BYTE" for item in ins["encoding_evidence"]):
            raise ValueError(where + "raw bytes other than the exact XGETBV encoding")
    if (ins.get("gaps") or []) != (["unmodelled-instruction-formula:" + ins["op"]] if query and ins["operation"] == isa.FORMULA_UNKNOWN else []):
        raise ValueError(where + f"{ins['op']} has unknown effects")
    if query:
        if ins.get("operands") or memory or ins["reads"] != sorted(query["reads"]) or ins["writes"] != sorted(query["writes"]):
            raise ValueError(where + "expected a plain CPU query")
        return False
    if ins["op"] == "RET" and ins["operation"] == "return" and not ins.get("operands"):
        return False
    if ins["operation"] not in _PROBE_OPERATIONS:
        raise ValueError(where + f"{ins['op']} is not part of a CPU probe")
    if not memory:
        if any((arg.get("symbol") or {}).get("pseudo") for arg in ins.get("operands") or [] if ins["operation"] not in ("branch", "jump")):
            raise ValueError(where + "takes the address of a symbol")
        return False
    address = memory[0].get("address") or {}
    symbol = address.get("symbol") or {}
    if (len(memory) != 1 or memory[0].get("access") != "write" or memory[0].get("width_bits") != 8 or not simple_address(address)
            or symbol.get("pseudo") != "FP" or symbol.get("name") != result or offset(address) != 0):
        raise ValueError(where + "memory access other than writing the result")
    return True


def cpu_probe_evidence(fn, frame):
    """证明一个无参布尔函数只查询处理器能力：允许多个分支，不允许调用、循环、参数和结果槽之外的内存访问。

    不判断它查的是哪项能力。能不能省掉它，由调用方按结果的用途判断。
    """
    frame = applicable_frame(fn, frame) or {}
    evidence = {"file": fn["file"], "blocks": len(fn.get("blocks") or []), "frame": fn.get("frame"), "args_size": fn.get("args_size"),
                "results": frame.get("results") or [], "queries": []}
    try:
        symbol = fn["symbol"]
        if (not fn.get("build_active") or fn.get("macro_incomplete") or symbol.get("linkage") != "package" or symbol.get("pseudo") != "SB"
                or symbol.get("offset") or symbol.get("package") or symbol.get("static") or symbol.get("name") != fn["name"] or eligible_frame(fn) != 0):
            raise ValueError("expected one active, package-local, zero-frame ABI0 function")
        result = _result_name(fn, frame)
        acyclic, _ = _is_acyclic_leaf(fn)
        blocks = {block["id"] for block in fn["blocks"]}
        if not acyclic or any(edge["kind"] not in ("taken", "fallthrough", "jump", "next", "return") or edge.get("unresolved_reason")
                              or edge["kind"] != "return" and edge.get("to") not in blocks for edge in fn["edges"]):
            raise ValueError("calls, loops or unresolved control transfers")
        stores = [_probe_instruction(ins, result) for block in fn["blocks"] for ins in block["instructions"]]
        evidence["queries"] = [{"op": ins["op"], "line": ins["line"]} for block in fn["blocks"] for ins in block["instructions"] if ins["op"] in isa.CPU_QUERIES]
        if not evidence["queries"] or not any(stores):
            raise ValueError("no CPU query or no result")
    except (ValueError, TypeError, KeyError, AttributeError, IndexError) as exc:
        return evidence, [f"not a pure CPU probe: {exc}"]
    return evidence, []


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
